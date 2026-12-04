"""两层提交（草稿 -> 提交）与 5 分钟内本人撤回至草稿引擎。"""
from __future__ import annotations

from datetime import datetime
import json
from typing import Any

from fastapi import HTTPException, Request
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import (
    CustomerCredit, EntryDraft, ExternalProcessingBatch, OrderReturn, Payment,
    PaymentAllocation, ProductionAllocation, ProductionRun, PurchaseCommitment,
    Receivable, SalesOrder, SalesOrderItem, StockTransaction, StockTransactionItem,
)
from .planning import acquire_planner_lock, recalculate_production_plan
from .services import create_transaction, effective_line_demand, rebalance_product_reservations, release_order_reservations

UNDO_WINDOW_SECONDS = 300
SUPPORTED_ENTRY_TYPES = {
    "SALES_ORDER_CONFIRM", "STOCK_INBOUND", "STOCK_OUTBOUND", "STOCK_DOCUMENT", "STOCKTAKE",
    "ORDER_SHIP", "ORDER_RETURN", "EXTERNAL_SEND", "EXTERNAL_RETURN", "PURCHASE_ARRIVAL",
    "PRODUCTION_COMPLETE", "PAYMENT", "PAYMENT_ALLOCATE",
}


def _request_actor(request: Request | None) -> tuple[int, str]:
    st = getattr(request, "state", None) if request is not None else None
    return int(getattr(st, "current_user_id", 0) or 0), str(getattr(st, "current_username", "") or "")[:120]


def _json_loads(raw: str | None) -> dict[str, Any]:
    try:
        val = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def draft_dict(row: EntryDraft, *, now: datetime | None = None) -> dict[str, Any]:
    cur = now or datetime.now()
    rem, can_undo = 0, False
    if row.status == "SUBMITTED" and row.submitted_at is not None:
        elapsed = (cur - row.submitted_at).total_seconds()
        rem, can_undo = max(int(UNDO_WINDOW_SECONDS - elapsed), 0), elapsed <= UNDO_WINDOW_SECONDS
    return {
        "id": row.id, "entry_type": row.entry_type, "status": row.status, "title": row.title,
        "payload": _json_loads(row.payload_json), "target_entity_type": row.target_entity_type,
        "target_entity_id": row.target_entity_id, "created_by_user_id": row.created_by_user_id,
        "created_by_username": row.created_by_username, "submitted_by_user_id": row.submitted_by_user_id,
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "can_undo": can_undo, "undo_remaining_seconds": rem,
        "created_at": row.created_at.isoformat(), "updated_at": row.updated_at.isoformat(),
    }


def record_submitted_draft(
    db: Session, *, request: Request | None, entry_type: str, title: str,
    payload: dict[str, Any], target_entity_type: str, target_entity_id: int | None, undo_snapshot: dict[str, Any],
) -> EntryDraft | None:
    st = getattr(request, "state", None) if request is not None else None
    if request is None or bool(getattr(st, "_inside_draft_submit", False)):
        return None
    uid, uname = _request_actor(request)
    if uid <= 0:
        return None
    now = datetime.now()
    row = EntryDraft(
        entry_type=entry_type, status="SUBMITTED", title=title[:255],
        payload_json=json.dumps(payload, ensure_ascii=False, default=str),
        target_entity_type=target_entity_type, target_entity_id=target_entity_id,
        undo_snapshot_json=json.dumps(undo_snapshot, ensure_ascii=False, default=str),
        created_by_user_id=uid, created_by_username=uname, submitted_by_user_id=uid, submitted_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _reverse_raw_transaction(db: Session, tx_id: int, reason: str, *, apply_inventory: bool = True) -> StockTransaction:
    orig = db.scalar(select(StockTransaction).where(StockTransaction.id == tx_id).with_for_update().options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item)))
    if not orig:
        raise HTTPException(404, "关联库存流水不存在")
    if orig.status == "REVERSED":
        raise HTTPException(409, f"流水 {orig.transaction_no} 已被冲销")
    rev = create_transaction(
        db, "REVERSAL", [(l.item, -float(l.quantity_change), float(l.unit_cost or 0)) for l in orig.lines],
        reason, related_order_id=orig.related_order_id, related_production_run_id=orig.related_production_run_id,
        occurred_at=datetime.now(), apply_inventory=apply_inventory,
    )
    rev.reversal_of_transaction_id, orig.reversed_by_transaction_id, orig.status = orig.id, rev.id, "REVERSED"
    if not apply_inventory:
        for l, rl in zip(orig.lines, rev.lines):
            rl.inventory_bucket, rl.affects_primary_stock = l.inventory_bucket, l.affects_primary_stock
    return rev


def revert_order_to_draft(db: Session, order_id: int, *, user_id: int, enforce_window: bool = True) -> SalesOrder:
    acquire_planner_lock(db)
    from .main import load_order_for_update
    order = load_order_for_update(db, order_id)
    if order.status == "DRAFT":
        raise HTTPException(409, "订单已处于草稿状态")
    if order.status not in {"CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP"}:
        raise HTTPException(409, "只有未出库的已确认订单可以撤回至草稿")
    if any(int(l.shipped_quantity or 0) > 0 or int(l.replacement_shipped_quantity or 0) > 0 for l in order.items):
        raise HTTPException(409, "订单已发生出库，不能撤回至草稿")
    for model, col, msg in ((OrderReturn, OrderReturn.order_id, "订单已有退货记录，不能撤回至草稿"), (Receivable, Receivable.order_id, "订单已有应收记录，不能撤回至草稿")):
        if db.scalar(select(model.id).where(col == order.id).limit(1)):
            raise HTTPException(409, msg)
    if db.scalar(select(StockTransaction.id).where(StockTransaction.related_order_id == order.id, StockTransaction.status == "POSTED").limit(1)):
        raise HTTPException(409, "订单已关联有效库存流水，不能撤回至草稿")
    if enforce_window:
        if order.submitted_by_user_id != user_id:
            raise HTTPException(403, "只有本人确认的订单才能在 5 分钟内撤回至草稿")
        if order.submitted_at is None or (datetime.now() - order.submitted_at).total_seconds() > UNDO_WINDOW_SECONDS:
            raise HTTPException(409, "已超过 5 分钟撤回时限，不能撤回至草稿")

    line_ids = [l.id for l in order.items]
    if line_ids:
        if db.scalar(select(ProductionRun.id).join(ProductionAllocation, ProductionAllocation.production_run_id == ProductionRun.id).where(ProductionAllocation.order_item_id.in_(line_ids), ProductionRun.status.in_(("RUNNING", "COMPLETED", "TERMINATED"))).limit(1)):
            raise HTTPException(409, "订单关联的生产批次已开工或完工，不能撤回至草稿")
        for alloc in db.scalars(select(ProductionAllocation).where(ProductionAllocation.order_item_id.in_(line_ids))).all():
            db.delete(alloc)

    affected = {l.product_id for l in order.items}
    release_order_reservations(db, order)
    order.status, order.submitted_by_user_id, order.submitted_at = "DRAFT", None, None
    order.estimated_completion_at, order.eta_reliable, order.eta_note = None, False, ""
    for l in order.items:
        l.pipeline_quantity = l.production_required_quantity = 0
        l.estimated_completion_at, l.eta_reliable, l.eta_note = None, False, ""
    db.flush()
    if affected:
        rebalance_product_reservations(db, affected)
    recalculate_production_plan(db)
    return order


def submit_draft(db: Session, draft: EntryDraft, request: Request) -> dict[str, Any]:
    from . import main as m
    from .schemas import (
        ExternalProcessingReturnPayload, ExternalProcessingSendPayload, OrderReturnPayload,
        OrderShipmentPayload, PaymentAllocationPayload, PaymentPayload, ProductionCompletionPayload,
        PurchaseCommitmentStatusPayload, StockDocumentPayload, StockPayload, StocktakePayload,
    )
    uid, uname = _request_actor(request)
    if draft.created_by_user_id != uid:
        raise HTTPException(403, "只能提交本人创建的草稿")
    if draft.status != "DRAFT":
        raise HTTPException(409, "该草稿已提交")
    p, st = _json_loads(draft.payload_json), getattr(request, "state", None)
    if st is not None:
        st._inside_draft_submit = True
    try:
        try:
            et = draft.entry_type
            if et == "SALES_ORDER_CONFIRM":
                oid = int(p["order_id"])
                res, ttype, tid, snap = m.confirm_order(oid, db=db, request=request), "SalesOrder", oid, {"order_id": oid}
            elif et in {"STOCK_INBOUND", "STOCK_OUTBOUND", "STOCK_DOCUMENT"}:
                fn, cls = {"STOCK_INBOUND": (m.inbound, StockPayload), "STOCK_OUTBOUND": (m.outbound, StockPayload), "STOCK_DOCUMENT": (m.create_stock_document, StockDocumentPayload)}[et]
                res = fn(cls(**p), db=db, request=request)
                tid, ttype, snap = int(res["id"]), "StockTransaction", {"transaction_id": int(res["id"])}
            elif et == "STOCKTAKE":
                res = m.stocktake(StocktakePayload(**p), db=db, request=request)
                tx_ids = [int(t["id"]) for t in res.get("transactions", [])]
                ttype, tid, snap = "StockTransaction", (tx_ids[0] if tx_ids else None), {"transaction_ids": tx_ids}
            elif et == "ORDER_SHIP":
                sp = dict(p); oid = int(sp.pop("order_id")); ship_all = bool(sp.pop("ship_all", False))
                res = m.ship_order_all(oid, db=db, request=request) if ship_all else m.ship_order_lines(oid, OrderShipmentPayload(**sp), db=db, request=request)
                tid, ttype, snap = int(res["transaction_id"]), "StockTransaction", {"transaction_id": int(res["transaction_id"]), "order_id": oid}
            elif et == "ORDER_RETURN":
                rp = dict(p); oid = int(rp.pop("order_id"))
                prev_o = db.get(SalesOrder, oid)
                prev_order_status = prev_o.status if prev_o else "FULFILLED"
                res = m.create_order_return(oid, OrderReturnPayload(**rp), db=db, request=request)
                rids = [int(i["id"]) for i in res.get("items", [])]
                ttype, tid = "OrderReturn", (rids[0] if rids else None)
                snap = {"order_id": oid, "return_ids": rids, "transaction_id": res.get("transaction_id"), "previous_order_status": prev_order_status}
            elif et == "EXTERNAL_SEND":
                res = m.send_external_processing(ExternalProcessingSendPayload(**p), db=db, request=request)
                tid, ttype, snap = int(res["id"]), "ExternalProcessingBatch", {"batch_id": int(res["id"])}
            elif et == "EXTERNAL_RETURN":
                rp = dict(p); bid = int(rp.pop("batch_id"))
                pb = db.get(ExternalProcessingBatch, bid)
                prev_status = pb.status if pb else "SENT"
                prev_ra = pb.returned_at.isoformat() if pb and pb.returned_at else None
                res = m.return_external_processing(bid, ExternalProcessingReturnPayload(**rp), db=db, request=request)
                ttype, tid = "ExternalProcessingBatch", bid
                snap = {"batch_id": bid, "good_qty": int(rp.get("quantity", 0) or 0), "scrap_qty": int(rp.get("scrap_quantity", 0) or 0), "transaction_id": res.get("transaction_id"), "prev_status": prev_status, "prev_returned_at": prev_ra}
            elif et == "PURCHASE_ARRIVAL":
                ap = dict(p); cid = int(ap.pop("commitment_id")); ap.setdefault("status", "ARRIVED")
                res = m.update_purchase_commitment_status(cid, PurchaseCommitmentStatusPayload(**ap), db=db, request=request)
                c = db.get(PurchaseCommitment, cid)
                ttype, tid, snap = "PurchaseCommitment", cid, {"commitment_id": cid, "related_transaction_id": c.related_transaction_id if c else None}
            elif et == "PRODUCTION_COMPLETE":
                cp = dict(p); rid = int(cp.pop("run_id"))
                pr = db.scalar(select(ProductionRun).where(ProductionRun.id == rid).options(selectinload(ProductionRun.allocations)))
                prev_status = pr.status if pr else "PLANNED"
                prev_allocs = [{"order_item_id": a.order_item_id, "quantity": a.quantity, "sequence": a.sequence, "estimated_completion_at": a.estimated_completion_at.isoformat() if a.estimated_completion_at else None} for a in (pr.allocations if pr else [])]
                old_txs = set(db.scalars(select(StockTransaction.id).where(StockTransaction.related_production_run_id == rid)).all())
                res = m.complete_production_run(rid, ProductionCompletionPayload(**cp), db=db, request=request)
                new_txs = [int(i) for i in db.scalars(select(StockTransaction.id).where(StockTransaction.related_production_run_id == rid).order_by(StockTransaction.id.desc())).all() if i not in old_txs]
                ttype, tid = "ProductionRun", rid
                snap = {"run_id": rid, "created_transaction_ids": new_txs, "prev_status": prev_status, "prev_allocations": prev_allocs}
            elif et == "PAYMENT":
                res = m.create_payment(PaymentPayload(**p), db=db, request=request)
                tid, ttype, snap = int(res["id"]), "Payment", {"payment_id": int(res["id"])}
            elif et == "PAYMENT_ALLOCATE":
                ap = dict(p); pid = int(ap.pop("payment_id"))
                res = m.allocate_payment(pid, PaymentAllocationPayload(**ap), db=db, request=request)
                ttype, tid, snap = "Payment", pid, {"payment_id": pid, "receivable_id": int(ap["receivable_id"]), "amount": round(float(ap["amount"]), 2)}
            else:
                raise HTTPException(400, f"不支持的草稿类型: {et}")
        except (ValidationError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(422, f"草稿参数校验失败: {exc}") from exc
    finally:
        if st is not None:
            st._inside_draft_submit = False

    draft.target_entity_type, draft.target_entity_id, draft.undo_snapshot_json = ttype, tid, json.dumps(snap)
    draft.status, draft.submitted_by_user_id, draft.created_by_username, draft.submitted_at = "SUBMITTED", uid, draft.created_by_username or uname, datetime.now()
    db.commit()
    db.refresh(draft)
    return {"draft": draft_dict(draft), "result": res}


def undo_draft(db: Session, draft: EntryDraft, request: Request) -> dict[str, Any]:
    from . import main as m
    uid, _ = _request_actor(request)
    if draft.status != "SUBMITTED":
        raise HTTPException(409, "只有已提交的记录可以撤回至草稿")
    if draft.submitted_by_user_id != uid:
        raise HTTPException(403, "只有本人提交的记录才能撤回")
    if draft.submitted_at is None or (datetime.now() - draft.submitted_at).total_seconds() > UNDO_WINDOW_SECONDS:
        raise HTTPException(409, "已超过 5 分钟撤回时限，不能撤回；如需恢复请管理员通过数据备份回退")
    snap, et = _json_loads(draft.undo_snapshot_json), draft.entry_type
    if et == "SALES_ORDER_CONFIRM":
        revert_order_to_draft(db, int(snap.get("order_id") or draft.target_entity_id or 0), user_id=uid, enforce_window=False)
    elif et in {"STOCK_INBOUND", "STOCK_OUTBOUND", "STOCK_DOCUMENT", "ORDER_SHIP"}:
        m.reverse_stock_transaction(int(snap.get("transaction_id") or draft.target_entity_id or 0), db=db, request=request)
    elif et == "STOCKTAKE":
        for tid in snap.get("transaction_ids") or []:
            m.reverse_stock_transaction(int(tid), db=db, request=request)
    elif et == "ORDER_RETURN":
        _undo_order_return(db, snap)
    elif et == "EXTERNAL_SEND":
        _undo_external_send(db, int(snap.get("batch_id") or draft.target_entity_id or 0))
    elif et == "EXTERNAL_RETURN":
        _undo_external_return(db, snap)
    elif et == "PURCHASE_ARRIVAL":
        _undo_purchase_arrival(db, snap, request)
    elif et == "PRODUCTION_COMPLETE":
        _undo_production_complete(db, snap)
    elif et == "PAYMENT":
        _undo_payment(db, int(snap.get("payment_id") or draft.target_entity_id or 0))
    elif et == "PAYMENT_ALLOCATE":
        _undo_payment_allocate(db, snap)
    else:
        raise HTTPException(400, f"不支持撤回的类型: {et}")
    draft.status, draft.target_entity_type, draft.target_entity_id, draft.undo_snapshot_json, draft.submitted_by_user_id, draft.submitted_at = "DRAFT", "", None, None, None, None
    db.commit()
    db.refresh(draft)
    return {"ok": True, "draft": draft_dict(draft)}


def _offset_sum(db: Session, rec_id: int) -> float:
    return round(sum(float(c.amount or 0) for c in db.scalars(select(CustomerCredit).where(CustomerCredit.receivable_id == rec_id, CustomerCredit.kind == "OFFSET_RECEIVABLE")).all()), 2)


def _undo_order_return(db: Session, snap: dict[str, Any]) -> None:
    from .main import _receivable_status_from_net, load_order_for_update
    acquire_planner_lock(db)
    order = load_order_for_update(db, int(snap["order_id"]))
    rids = [int(r) for r in snap.get("return_ids", [])]
    returns = db.scalars(select(OrderReturn).where(OrderReturn.id.in_(rids))).all() if rids else []
    if not returns:
        raise HTTPException(404, "退货记录不存在或已被处理")
    credits = db.scalars(select(CustomerCredit).where(CustomerCredit.order_return_id.in_(rids))).all()
    for c in credits:
        if c.kind == "REFUND_DUE" and float(c.settled_amount or 0) > 1e-9:
            raise HTTPException(409, f"退款贷项 {c.credit_no} 已登记退款，不能撤回")
    lmap = {l.id: l for l in order.items}
    for ret in returns:
        l = lmap.get(ret.order_item_id)
        if l and ret.resolution == "REPLACE" and int(l.replacement_pending_quantity or 0) < int(ret.quantity):
            raise HTTPException(409, "换货补发已经出库，不能撤回该退货登记")
    tx_id = snap.get("transaction_id")
    if tx_id:
        tx = db.scalar(select(StockTransaction).where(StockTransaction.id == int(tx_id)).with_for_update().options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item)))
        if tx and tx.status != "REVERSED":
            for l in tx.lines:
                if float(l.item.stock_qty or 0) + 1e-9 < float(l.quantity_change or 0):
                    raise HTTPException(409, f"{l.item.sku} 退货入库库存已被后续消耗，不能撤回")
            _reverse_raw_transaction(db, tx.id, f"撤回退货入库 {tx.transaction_no}")
    rec_ids = {int(c.receivable_id) for c in credits if c.receivable_id is not None}
    for c in credits:
        db.delete(c)
    db.flush()
    for rid in sorted(rec_ids):
        rec = db.get(Receivable, rid)
        if rec and rec.status != "CANCELLED":
            rec.status = _receivable_status_from_net(rec, _offset_sum(db, rec.id))
    affected: set[int] = set()
    for ret in returns:
        l = lmap.get(ret.order_item_id)
        if l:
            l.returned_quantity = max(int(l.returned_quantity or 0) - int(ret.quantity), 0)
            if ret.resolution == "REPLACE":
                l.replacement_pending_quantity = max(int(l.replacement_pending_quantity or 0) - int(ret.quantity), 0)
            affected.add(l.product_id)
        db.delete(ret)
    if all(effective_line_demand(l) == 0 and int(l.shipped_quantity or 0) > 0 for l in order.items):
        order.status = "FULFILLED"
    elif any(int(l.shipped_quantity or 0) > 0 or int(l.replacement_pending_quantity or 0) > 0 for l in order.items):
        order.status = "PARTIALLY_SHIPPED"
    elif snap.get("previous_order_status") and snap["previous_order_status"] != "FULFILLED":
        order.status = snap["previous_order_status"]
    db.flush()
    if affected:
        rebalance_product_reservations(db, affected)
    recalculate_production_plan(db)


def _undo_external_send(db: Session, batch_id: int) -> None:
    from .main import lock_active_item
    acquire_planner_lock(db)
    batch = db.scalar(select(ExternalProcessingBatch).where(ExternalProcessingBatch.id == batch_id).with_for_update())
    if not batch:
        raise HTTPException(404, "外协批次不存在")
    if int(batch.returned_quantity or 0) > 0 or int(batch.scrap_quantity or 0) > 0:
        raise HTTPException(409, "该外协批次已有回厂或损耗记录，不能直接撤回")
    product = lock_active_item(db, batch.product_id, "PRODUCT")
    if int(product.processing_qty or 0) < int(batch.quantity):
        raise HTTPException(409, "产品外协在途数量不足，不能撤回")
    _reverse_raw_transaction(db, batch.outbound_transaction_id, f"撤回外协送出 {batch.batch_no}", apply_inventory=False)
    product.processing_qty = int(product.processing_qty or 0) - int(batch.quantity)
    product.semi_finished_qty = int(product.semi_finished_qty or 0) + int(batch.quantity)
    db.delete(batch); db.flush(); recalculate_production_plan(db)


def _undo_external_return(db: Session, snap: dict[str, Any]) -> None:
    from .main import lock_active_item
    acquire_planner_lock(db)
    batch = db.scalar(select(ExternalProcessingBatch).where(ExternalProcessingBatch.id == int(snap["batch_id"])).with_for_update())
    if not batch:
        raise HTTPException(404, "外协批次不存在")
    gq, sq = int(snap.get("good_qty", 0) or 0), int(snap.get("scrap_qty", 0) or 0)
    product = lock_active_item(db, batch.product_id, "PRODUCT")
    if int(batch.returned_quantity or 0) < gq or int(batch.scrap_quantity or 0) < sq:
        raise HTTPException(409, "外协批次状态已变更，不能撤回")
    tx_id = snap.get("transaction_id")
    if gq > 0 and tx_id:
        if int(product.stock_qty or 0) < gq:
            raise HTTPException(409, f"{product.sku} 外协回厂成品已被后续消耗，不能撤回")
        _reverse_raw_transaction(db, int(tx_id), f"撤回外协回厂 {batch.batch_no}")
    product.processing_qty = int(product.processing_qty or 0) + gq + sq
    batch.returned_quantity, batch.scrap_quantity = int(batch.returned_quantity or 0) - gq, int(batch.scrap_quantity or 0) - sq
    done = int(batch.returned_quantity or 0) + int(batch.scrap_quantity or 0)
    batch.status = "SENT" if done == 0 else "PARTIALLY_RETURNED"
    prev_ra = snap.get("prev_returned_at")
    batch.returned_at = None if done == 0 else (datetime.fromisoformat(prev_ra) if prev_ra else batch.returned_at)
    db.flush(); rebalance_product_reservations(db, {batch.product_id}); recalculate_production_plan(db)


def _undo_purchase_arrival(db: Session, snap: dict[str, Any], request: Request) -> None:
    from . import main as m
    acquire_planner_lock(db)
    cid = int(snap["commitment_id"])
    c = db.get(PurchaseCommitment, cid)
    if not c:
        raise HTTPException(404, "采购到货记录不存在")
    tx_id = snap.get("related_transaction_id") or c.related_transaction_id
    if tx_id:
        tx = db.get(StockTransaction, int(tx_id))
        if tx and tx.status != "REVERSED":
            m.reverse_stock_transaction(int(tx_id), db=db, request=request)
            c = db.get(PurchaseCommitment, cid)
    c.related_transaction_id, c.status = None, "PLANNED"
    db.flush(); recalculate_production_plan(db)


def _undo_production_complete(db: Session, snap: dict[str, Any]) -> None:
    from .main import _active_schedule_condition, lock_active_item
    acquire_planner_lock(db)
    run = db.scalar(select(ProductionRun).where(ProductionRun.id == int(snap["run_id"])).with_for_update().options(selectinload(ProductionRun.allocations), selectinload(ProductionRun.material_reservations)))
    if not run or run.status != "COMPLETED":
        raise HTTPException(409, "生产批次状态已变化，不能撤回完工登记")
    product = lock_active_item(db, run.product_id, "PRODUCT")
    produced, ext = int(run.produced_quantity or 0), bool(product.requires_external_processing)
    if ext and int(product.semi_finished_qty or 0) < produced:
        raise HTTPException(409, "生产产出的半成品已被后续外协送出，不能撤回完工登记")
    if not ext and int(product.stock_qty or 0) < produced:
        raise HTTPException(409, "生产产出的成品已被后续出库/预留消耗，不能撤回完工登记")
    for tid in snap.get("created_transaction_ids", []):
        tx = db.scalar(select(StockTransaction).where(StockTransaction.id == int(tid)).with_for_update().options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item)))
        if not tx or tx.status == "REVERSED":
            continue
        if tx.transaction_type == "SEMI_FINISHED_IN":
            _reverse_raw_transaction(db, tx.id, f"撤回生产完工 {run.run_no}", apply_inventory=False)
            product.semi_finished_qty = int(product.semi_finished_qty or 0) - produced
        else:
            _reverse_raw_transaction(db, tx.id, f"撤回生产完工 {run.run_no}", apply_inventory=True)
    prev_status = snap.get("prev_status") or "PLANNED"
    if prev_status == "PLANNED" and run.schedule_locked:
        if db.scalar(select(ProductionRun.id).where(ProductionRun.id != run.id, _active_schedule_condition(), ProductionRun.planned_start_at < run.planned_end_at, ProductionRun.planned_end_at > run.planned_start_at, (ProductionRun.line_slot == run.line_slot) | ((ProductionRun.product_id == run.product_id) & (ProductionRun.mold_slot == run.mold_slot))).limit(1)):
            raise HTTPException(409, "原生产时段或模具已被其他已确认批次占用，不能撤回完工")
    run.status, run.produced_quantity, run.scrap_quantity, run.actual_end_at = prev_status, 0, 0, None
    if prev_status == "PLANNED":
        run.actual_start_at = None
        for r in run.material_reservations:
            if r.status == "CONSUMED":
                r.status = "ACTIVE"
    for a in list(run.allocations):
        db.delete(a)
    db.flush()
    for pa in snap.get("prev_allocations", []):
        if db.get(SalesOrderItem, int(pa["order_item_id"])):
            er = pa.get("estimated_completion_at")
            db.add(ProductionAllocation(production_run_id=run.id, order_item_id=int(pa["order_item_id"]), quantity=int(pa["quantity"]), sequence=int(pa["sequence"]), estimated_completion_at=datetime.fromisoformat(er) if er else None))
    db.flush()
    if not ext:
        rebalance_product_reservations(db, {run.product_id})
    recalculate_production_plan(db)


def _undo_payment(db: Session, payment_id: int) -> None:
    p = db.scalar(select(Payment).where(Payment.id == payment_id).with_for_update())
    if not p:
        raise HTTPException(404, "收款记录不存在")
    if float(p.allocated_amount or 0) > 1e-9 or db.scalar(select(PaymentAllocation.id).where(PaymentAllocation.payment_id == p.id).limit(1)):
        raise HTTPException(409, "该收款已核销应收，请先撤回核销后再撤回收款")
    db.delete(p)


def _undo_payment_allocate(db: Session, snap: dict[str, Any]) -> None:
    from .main import _receivable_status_from_net
    pid, rid, amt = int(snap["payment_id"]), int(snap["receivable_id"]), round(float(snap["amount"]), 2)
    pay = db.scalar(select(Payment).where(Payment.id == pid).with_for_update())
    rec = db.scalar(select(Receivable).where(Receivable.id == rid).with_for_update())
    if not pay or not rec:
        raise HTTPException(404, "收款或应收记录不存在")
    if rec.order_id is not None and db.scalar(select(CustomerCredit.id).where(CustomerCredit.order_id == rec.order_id, CustomerCredit.kind == "REFUND_DUE").limit(1)):
        raise HTTPException(409, "关联订单已产生应退现金贷项，不能撤回该收款核销")
    alloc = db.scalar(select(PaymentAllocation).where(PaymentAllocation.payment_id == pid, PaymentAllocation.receivable_id == rid))
    if not alloc or float(alloc.amount or 0) + 1e-9 < amt:
        raise HTTPException(409, "核销分配记录已发生变化，不能撤回")
    new_amt = round(float(alloc.amount) - amt, 2)
    db.delete(alloc) if new_amt <= 1e-9 else setattr(alloc, "amount", new_amt)
    pay.allocated_amount = max(round(float(pay.allocated_amount or 0) - amt, 2), 0.0)
    rec.settled_amount = max(round(float(rec.settled_amount or 0) - amt, 2), 0.0)
    rec.status = _receivable_status_from_net(rec, _offset_sum(db, rec.id))
