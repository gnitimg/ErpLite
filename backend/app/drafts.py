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
    CustomerCredit,
    EntryDraft,
    ExternalProcessingBatch,
    InventoryItem,
    OrderReturn,
    Payment,
    PaymentAllocation,
    ProductionAllocation,
    ProductionMaterialReservation,
    ProductionRun,
    PurchaseCommitment,
    Receivable,
    SalesOrder,
    SalesOrderItem,
    StockTransaction,
    StockTransactionItem,
)
from .planning import acquire_planner_lock, recalculate_production_plan
from .services import (
    create_transaction,
    effective_line_demand,
    rebalance_product_reservations,
    release_order_reservations,
)

UNDO_WINDOW_SECONDS = 300

SUPPORTED_ENTRY_TYPES = {
    "SALES_ORDER_CONFIRM",
    "STOCK_INBOUND",
    "STOCK_OUTBOUND",
    "STOCK_DOCUMENT",
    "STOCKTAKE",
    "ORDER_SHIP",
    "ORDER_RETURN",
    "EXTERNAL_SEND",
    "EXTERNAL_RETURN",
    "PURCHASE_ARRIVAL",
    "PRODUCTION_COMPLETE",
    "PAYMENT",
    "PAYMENT_ALLOCATE",
}


def _request_actor(request: Request | None) -> tuple[int, str]:
    state = getattr(request, "state", None) if request is not None else None
    user_id = int(getattr(state, "current_user_id", 0) or 0)
    username = str(getattr(state, "current_username", "") or "")[:120]
    return user_id, username


def _is_inside_draft_submit(request: Request | None) -> bool:
    state = getattr(request, "state", None) if request is not None else None
    return bool(getattr(state, "_inside_draft_submit", False))


def draft_dict(row: EntryDraft, *, now: datetime | None = None) -> dict[str, Any]:
    current = now or datetime.now()
    remaining = 0
    can_undo = False
    if row.status == "SUBMITTED" and row.submitted_at is not None:
        elapsed = (current - row.submitted_at).total_seconds()
        remaining = max(int(UNDO_WINDOW_SECONDS - elapsed), 0)
        can_undo = elapsed <= UNDO_WINDOW_SECONDS
    try:
        payload = json.loads(row.payload_json or "{}")
    except (TypeError, ValueError):
        payload = {}
    return {
        "id": row.id,
        "entry_type": row.entry_type,
        "status": row.status,
        "title": row.title,
        "payload": payload,
        "target_entity_type": row.target_entity_type,
        "target_entity_id": row.target_entity_id,
        "created_by_user_id": row.created_by_user_id,
        "created_by_username": row.created_by_username,
        "submitted_by_user_id": row.submitted_by_user_id,
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "can_undo": can_undo,
        "undo_remaining_seconds": remaining,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def record_submitted_draft(
    db: Session,
    *,
    request: Request | None,
    entry_type: str,
    title: str,
    payload: dict[str, Any],
    target_entity_type: str,
    target_entity_id: int | None,
    undo_snapshot: dict[str, Any],
) -> EntryDraft | None:
    if request is None or _is_inside_draft_submit(request):
        return None
    user_id, username = _request_actor(request)
    if user_id <= 0:
        return None
    now = datetime.now()
    row = EntryDraft(
        entry_type=entry_type,
        status="SUBMITTED",
        title=title[:255],
        payload_json=json.dumps(payload, ensure_ascii=False, default=str),
        target_entity_type=target_entity_type,
        target_entity_id=target_entity_id,
        undo_snapshot_json=json.dumps(undo_snapshot, ensure_ascii=False, default=str),
        created_by_user_id=user_id,
        created_by_username=username,
        submitted_by_user_id=user_id,
        submitted_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _json_loads(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _reverse_raw_transaction(
    db: Session,
    tx_id: int,
    reason: str,
    *,
    apply_inventory: bool = True,
) -> StockTransaction:
    original = db.scalar(
        select(StockTransaction)
        .where(StockTransaction.id == tx_id)
        .with_for_update()
        .options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item))
    )
    if not original:
        raise HTTPException(404, "关联库存流水不存在")
    if original.status == "REVERSED":
        raise HTTPException(409, f"流水 {original.transaction_no} 已被冲销")
    changes = [(line.item, -float(line.quantity_change), float(line.unit_cost or 0)) for line in original.lines]
    reversal_tx = create_transaction(
        db,
        "REVERSAL",
        changes,
        reason,
        related_order_id=original.related_order_id,
        related_production_run_id=original.related_production_run_id,
        occurred_at=datetime.now(),
        apply_inventory=apply_inventory,
    )
    reversal_tx.reversal_of_transaction_id = original.id
    original.reversed_by_transaction_id = reversal_tx.id
    original.status = "REVERSED"
    if not apply_inventory:
        for line, rev_line in zip(original.lines, reversal_tx.lines):
            rev_line.inventory_bucket = line.inventory_bucket
            rev_line.affects_primary_stock = line.affects_primary_stock
    return reversal_tx


def revert_order_to_draft(
    db: Session,
    order_id: int,
    *,
    user_id: int,
    enforce_window: bool = True,
) -> SalesOrder:
    acquire_planner_lock(db)
    from .main import load_order_for_update

    order = load_order_for_update(db, order_id)
    if order.status == "DRAFT":
        raise HTTPException(409, "订单已处于草稿状态")
    if order.status not in {"CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP"}:
        raise HTTPException(409, "只有未出库的已确认订单可以撤回至草稿")
    if any(
        int(line.shipped_quantity or 0) > 0 or int(line.replacement_shipped_quantity or 0) > 0
        for line in order.items
    ):
        raise HTTPException(409, "订单已发生出库，不能撤回至草稿")
    if db.scalar(select(OrderReturn.id).where(OrderReturn.order_id == order.id).limit(1)):
        raise HTTPException(409, "订单已有退货记录，不能撤回至草稿")
    if db.scalar(select(Receivable.id).where(Receivable.order_id == order.id).limit(1)):
        raise HTTPException(409, "订单已有应收记录，不能撤回至草稿")
    if db.scalar(
        select(StockTransaction.id)
        .where(StockTransaction.related_order_id == order.id, StockTransaction.status == "POSTED")
        .limit(1)
    ):
        raise HTTPException(409, "订单已关联有效库存流水，不能撤回至草稿")

    if enforce_window:
        if order.submitted_by_user_id != user_id:
            raise HTTPException(403, "只有本人确认的订单才能在 5 分钟内撤回至草稿")
        if order.submitted_at is None or (datetime.now() - order.submitted_at).total_seconds() > UNDO_WINDOW_SECONDS:
            raise HTTPException(409, "已超过 5 分钟撤回时限，不能撤回至草稿")

    line_ids = [line.id for line in order.items]
    if line_ids:
        active_or_finished_run = db.scalar(
            select(ProductionRun.id)
            .join(ProductionAllocation, ProductionAllocation.production_run_id == ProductionRun.id)
            .where(
                ProductionAllocation.order_item_id.in_(line_ids),
                ProductionRun.status.in_(("RUNNING", "COMPLETED", "TERMINATED")),
            )
            .limit(1)
        )
        if active_or_finished_run:
            raise HTTPException(409, "订单关联的生产批次已开工或完工，不能撤回至草稿")
        allocations = db.scalars(
            select(ProductionAllocation).where(ProductionAllocation.order_item_id.in_(line_ids))
        ).all()
        for alloc in allocations:
            db.delete(alloc)

    affected_products = release_order_reservations(db, order)
    order.status = "DRAFT"
    order.submitted_by_user_id = None
    order.submitted_at = None
    order.estimated_completion_at = None
    order.eta_reliable = False
    order.eta_note = ""
    for line in order.items:
        line.pipeline_quantity = 0
        line.production_required_quantity = 0
        line.estimated_completion_at = None
        line.eta_reliable = False
        line.eta_note = ""
    db.flush()
    if affected_products:
        rebalance_product_reservations(db, affected_products)
    recalculate_production_plan(db)
    return order


def submit_draft(db: Session, draft: EntryDraft, request: Request) -> dict[str, Any]:
    from . import main as m
    from .schemas import (
        ExternalProcessingReturnPayload,
        ExternalProcessingSendPayload,
        OrderReturnPayload,
        OrderShipmentPayload,
        PaymentAllocationPayload,
        PaymentPayload,
        ProductionCompletionPayload,
        PurchaseCommitmentStatusPayload,
        StockDocumentPayload,
        StockPayload,
        StocktakePayload,
    )

    user_id, username = _request_actor(request)
    if draft.created_by_user_id != user_id:
        raise HTTPException(403, "只能提交本人创建的草稿")
    if draft.status != "DRAFT":
        raise HTTPException(409, "该草稿已提交")

    payload = _json_loads(draft.payload_json)
    state = getattr(request, "state", None)
    if state is not None:
        state._inside_draft_submit = True
    try:
        try:
            etype = draft.entry_type
            if etype == "SALES_ORDER_CONFIRM":
                order_id = int(payload["order_id"])
                res = m.confirm_order(order_id, db=db, request=request)
                draft.target_entity_type = "SalesOrder"
                draft.target_entity_id = order_id
                draft.undo_snapshot_json = json.dumps({"order_id": order_id})
            elif etype == "STOCK_INBOUND":
                res = m.inbound(StockPayload(**payload), db=db, request=request)
                draft.target_entity_type = "StockTransaction"
                draft.target_entity_id = int(res["id"])
                draft.undo_snapshot_json = json.dumps({"transaction_id": int(res["id"])})
            elif etype == "STOCK_OUTBOUND":
                res = m.outbound(StockPayload(**payload), db=db, request=request)
                draft.target_entity_type = "StockTransaction"
                draft.target_entity_id = int(res["id"])
                draft.undo_snapshot_json = json.dumps({"transaction_id": int(res["id"])})
            elif etype == "STOCK_DOCUMENT":
                res = m.create_stock_document(StockDocumentPayload(**payload), db=db, request=request)
                draft.target_entity_type = "StockTransaction"
                draft.target_entity_id = int(res["id"])
                draft.undo_snapshot_json = json.dumps({"transaction_id": int(res["id"])})
            elif etype == "STOCKTAKE":
                res = m.stocktake(StocktakePayload(**payload), db=db, request=request)
                tx_ids = [int(t["id"]) for t in res.get("transactions", [])]
                draft.target_entity_type = "StockTransaction"
                draft.target_entity_id = tx_ids[0] if tx_ids else None
                draft.undo_snapshot_json = json.dumps({"transaction_ids": tx_ids})
            elif etype == "ORDER_SHIP":
                ship_payload = dict(payload)
                order_id = int(ship_payload.pop("order_id"))
                ship_all = bool(ship_payload.pop("ship_all", False))
                if ship_all:
                    res = m.ship_order_all(order_id, db=db, request=request)
                else:
                    res = m.ship_order_lines(order_id, OrderShipmentPayload(**ship_payload), db=db, request=request)
                draft.target_entity_type = "StockTransaction"
                draft.target_entity_id = int(res["transaction_id"])
                draft.undo_snapshot_json = json.dumps({"transaction_id": int(res["transaction_id"]), "order_id": order_id})
            elif etype == "ORDER_RETURN":
                ret_payload = dict(payload)
                order_id = int(ret_payload.pop("order_id"))
                prev_order = db.get(SalesOrder, order_id)
                prev_status = prev_order.status if prev_order else "FULFILLED"
                res = m.create_order_return(order_id, OrderReturnPayload(**ret_payload), db=db, request=request)
                draft.target_entity_type = "OrderReturn"
                draft.target_entity_id = int(res["items"][0]["id"]) if res.get("items") else None
                draft.undo_snapshot_json = json.dumps({
                    "order_id": order_id,
                    "return_ids": [int(item["id"]) for item in res.get("items", [])],
                    "transaction_id": res.get("transaction_id"),
                    "previous_order_status": prev_status,
                })
            elif etype == "EXTERNAL_SEND":
                res = m.send_external_processing(ExternalProcessingSendPayload(**payload), db=db, request=request)
                draft.target_entity_type = "ExternalProcessingBatch"
                draft.target_entity_id = int(res["id"])
                draft.undo_snapshot_json = json.dumps({"batch_id": int(res["id"])})
            elif etype == "EXTERNAL_RETURN":
                ret_payload = dict(payload)
                batch_id = int(ret_payload.pop("batch_id"))
                prev_batch = db.get(ExternalProcessingBatch, batch_id)
                prev_status = prev_batch.status if prev_batch else "SENT"
                prev_returned_at = prev_batch.returned_at.isoformat() if prev_batch and prev_batch.returned_at else None
                res = m.return_external_processing(
                    batch_id, ExternalProcessingReturnPayload(**ret_payload), db=db, request=request
                )
                draft.target_entity_type = "ExternalProcessingBatch"
                draft.target_entity_id = batch_id
                draft.undo_snapshot_json = json.dumps({
                    "batch_id": batch_id,
                    "good_qty": int(ret_payload.get("quantity", 0) or 0),
                    "scrap_qty": int(ret_payload.get("scrap_quantity", 0) or 0),
                    "transaction_id": res.get("transaction_id"),
                    "prev_status": prev_status,
                    "prev_returned_at": prev_returned_at,
                })
            elif etype == "PURCHASE_ARRIVAL":
                arr_payload = dict(payload)
                commitment_id = int(arr_payload.pop("commitment_id"))
                arr_payload.setdefault("status", "ARRIVED")
                res = m.update_purchase_commitment_status(
                    commitment_id, PurchaseCommitmentStatusPayload(**arr_payload), db=db, request=request
                )
                commitment = db.get(PurchaseCommitment, commitment_id)
                draft.target_entity_type = "PurchaseCommitment"
                draft.target_entity_id = commitment_id
                draft.undo_snapshot_json = json.dumps({
                    "commitment_id": commitment_id,
                    "related_transaction_id": commitment.related_transaction_id if commitment else None,
                })
            elif etype == "PRODUCTION_COMPLETE":
                comp_payload = dict(payload)
                run_id = int(comp_payload.pop("run_id"))
                prev_run = db.scalar(
                    select(ProductionRun).where(ProductionRun.id == run_id).options(selectinload(ProductionRun.allocations))
                )
                prev_status = prev_run.status if prev_run else "PLANNED"
                prev_allocs = [
                    {
                        "order_item_id": a.order_item_id,
                        "quantity": a.quantity,
                        "sequence": a.sequence,
                        "estimated_completion_at": a.estimated_completion_at.isoformat() if a.estimated_completion_at else None,
                    }
                    for a in (prev_run.allocations if prev_run else [])
                ]
                existing_tx_ids = set(
                    db.scalars(select(StockTransaction.id).where(StockTransaction.related_production_run_id == run_id)).all()
                )
                res = m.complete_production_run(run_id, ProductionCompletionPayload(**comp_payload), db=db, request=request)
                new_tx_ids = [
                    int(tx_id)
                    for tx_id in db.scalars(
                        select(StockTransaction.id)
                        .where(StockTransaction.related_production_run_id == run_id)
                        .order_by(StockTransaction.id.desc())
                    ).all()
                    if tx_id not in existing_tx_ids
                ]
                draft.target_entity_type = "ProductionRun"
                draft.target_entity_id = run_id
                draft.undo_snapshot_json = json.dumps({
                    "run_id": run_id,
                    "created_transaction_ids": new_tx_ids,
                    "prev_status": prev_status,
                    "prev_allocations": prev_allocs,
                })
            elif etype == "PAYMENT":
                res = m.create_payment(PaymentPayload(**payload), db=db, request=request)
                draft.target_entity_type = "Payment"
                draft.target_entity_id = int(res["id"])
                draft.undo_snapshot_json = json.dumps({"payment_id": int(res["id"])})
            elif etype == "PAYMENT_ALLOCATE":
                alloc_payload = dict(payload)
                payment_id = int(alloc_payload.pop("payment_id"))
                res = m.allocate_payment(payment_id, PaymentAllocationPayload(**alloc_payload), db=db, request=request)
                draft.target_entity_type = "Payment"
                draft.target_entity_id = payment_id
                draft.undo_snapshot_json = json.dumps({
                    "payment_id": payment_id,
                    "receivable_id": int(alloc_payload["receivable_id"]),
                    "amount": round(float(alloc_payload["amount"]), 2),
                })
            else:
                raise HTTPException(400, f"不支持的草稿类型: {etype}")
        except (ValidationError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(422, f"草稿参数校验失败: {exc}") from exc
    finally:
        if state is not None:
            state._inside_draft_submit = False

    draft.status = "SUBMITTED"
    draft.submitted_by_user_id = user_id
    draft.created_by_username = draft.created_by_username or username
    draft.submitted_at = datetime.now()
    db.commit()
    db.refresh(draft)
    return {"draft": draft_dict(draft), "result": res}


def undo_draft(db: Session, draft: EntryDraft, request: Request) -> dict[str, Any]:
    from . import main as m

    user_id, _ = _request_actor(request)
    if draft.status != "SUBMITTED":
        raise HTTPException(409, "只有已提交的记录可以撤回至草稿")
    if draft.submitted_by_user_id != user_id:
        raise HTTPException(403, "只有本人提交的记录才能撤回")
    if draft.submitted_at is None or (datetime.now() - draft.submitted_at).total_seconds() > UNDO_WINDOW_SECONDS:
        raise HTTPException(409, "已超过 5 分钟撤回时限，不能撤回；如需恢复请管理员通过数据备份回退")

    snap = _json_loads(draft.undo_snapshot_json)
    etype = draft.entry_type

    if etype == "SALES_ORDER_CONFIRM":
        order_id = int(snap.get("order_id") or draft.target_entity_id or 0)
        revert_order_to_draft(db, order_id, user_id=user_id, enforce_window=False)
    elif etype in {"STOCK_INBOUND", "STOCK_OUTBOUND", "STOCK_DOCUMENT", "ORDER_SHIP"}:
        tx_id = int(snap.get("transaction_id") or draft.target_entity_id or 0)
        m.reverse_stock_transaction(tx_id, db=db, request=request)
    elif etype == "STOCKTAKE":
        for tx_id in snap.get("transaction_ids") or []:
            m.reverse_stock_transaction(int(tx_id), db=db, request=request)
    elif etype == "ORDER_RETURN":
        _undo_order_return(db, snap)
    elif etype == "EXTERNAL_SEND":
        _undo_external_send(db, int(snap.get("batch_id") or draft.target_entity_id or 0))
    elif etype == "EXTERNAL_RETURN":
        _undo_external_return(db, snap)
    elif etype == "PURCHASE_ARRIVAL":
        _undo_purchase_arrival(db, snap, request)
    elif etype == "PRODUCTION_COMPLETE":
        _undo_production_complete(db, snap)
    elif etype == "PAYMENT":
        _undo_payment(db, int(snap.get("payment_id") or draft.target_entity_id or 0))
    elif etype == "PAYMENT_ALLOCATE":
        _undo_payment_allocate(db, snap)
    else:
        raise HTTPException(400, f"不支持撤回的类型: {etype}")

    draft.status = "DRAFT"
    draft.target_entity_type = ""
    draft.target_entity_id = None
    draft.undo_snapshot_json = None
    draft.submitted_by_user_id = None
    draft.submitted_at = None
    db.commit()
    db.refresh(draft)
    return {"ok": True, "draft": draft_dict(draft)}


def _undo_order_return(db: Session, snap: dict[str, Any]) -> None:
    from .main import _receivable_status_from_net, load_order_for_update

    acquire_planner_lock(db)
    order_id = int(snap["order_id"])
    return_ids = [int(rid) for rid in snap.get("return_ids", [])]
    order = load_order_for_update(db, order_id)
    returns = db.scalars(select(OrderReturn).where(OrderReturn.id.in_(return_ids))).all() if return_ids else []
    if not returns:
        raise HTTPException(404, "退货记录不存在或已被处理")

    credits = db.scalars(select(CustomerCredit).where(CustomerCredit.order_return_id.in_(return_ids))).all()
    for credit in credits:
        if credit.kind == "REFUND_DUE" and float(credit.settled_amount or 0) > 1e-9:
            raise HTTPException(409, f"退款贷项 {credit.credit_no} 已登记退款，不能撤回")

    line_by_id = {line.id: line for line in order.items}
    for ret in returns:
        line = line_by_id.get(ret.order_item_id)
        if not line:
            continue
        if ret.resolution == "REPLACE" and int(line.replacement_pending_quantity or 0) < int(ret.quantity):
            raise HTTPException(409, "换货补发已经出库，不能撤回该退货登记")

    tx_id = snap.get("transaction_id")
    if tx_id:
        orig_tx = db.scalar(
            select(StockTransaction)
            .where(StockTransaction.id == int(tx_id))
            .with_for_update()
            .options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item))
        )
        if orig_tx and orig_tx.status != "REVERSED":
            for line in orig_tx.lines:
                if float(line.item.stock_qty or 0) + 1e-9 < float(line.quantity_change or 0):
                    raise HTTPException(409, f"{line.item.sku} 退货入库库存已被后续消耗，不能撤回")
            _reverse_raw_transaction(db, orig_tx.id, f"撤回退货入库 {orig_tx.transaction_no}")

    affected_receivable_ids = {int(c.receivable_id) for c in credits if c.receivable_id is not None}
    for credit in credits:
        db.delete(credit)
    db.flush()

    for rec_id in sorted(affected_receivable_ids):
        rec = db.get(Receivable, rec_id)
        if rec and rec.status != "CANCELLED":
            offset = round(
                sum(
                    float(c.amount or 0)
                    for c in db.scalars(
                        select(CustomerCredit).where(
                            CustomerCredit.receivable_id == rec.id,
                            CustomerCredit.kind == "OFFSET_RECEIVABLE",
                        )
                    ).all()
                ),
                2,
            )
            rec.status = _receivable_status_from_net(rec, offset)

    affected_products: set[int] = set()
    for ret in returns:
        line = line_by_id.get(ret.order_item_id)
        if line:
            line.returned_quantity = max(int(line.returned_quantity or 0) - int(ret.quantity), 0)
            if ret.resolution == "REPLACE":
                line.replacement_pending_quantity = max(
                    int(line.replacement_pending_quantity or 0) - int(ret.quantity), 0
                )
            affected_products.add(line.product_id)
        db.delete(ret)

    if all(effective_line_demand(line) == 0 and int(line.shipped_quantity or 0) > 0 for line in order.items):
        order.status = "FULFILLED"
    elif snap.get("previous_order_status") and order.status != snap["previous_order_status"]:
        order.status = snap["previous_order_status"]

    db.flush()
    if affected_products:
        rebalance_product_reservations(db, affected_products)
    recalculate_production_plan(db)


def _undo_external_send(db: Session, batch_id: int) -> None:
    from .main import lock_active_item

    acquire_planner_lock(db)
    batch = db.scalar(
        select(ExternalProcessingBatch)
        .where(ExternalProcessingBatch.id == batch_id)
        .with_for_update()
    )
    if not batch:
        raise HTTPException(404, "外协批次不存在")
    if int(batch.returned_quantity or 0) > 0 or int(batch.scrap_quantity or 0) > 0:
        raise HTTPException(409, "该外协批次已有回厂或损耗记录，不能直接撤回")
    product = lock_active_item(db, batch.product_id, "PRODUCT")
    if int(product.processing_qty or 0) < int(batch.quantity):
        raise HTTPException(409, "产品外协在途数量不足，不能撤回")

    _reverse_raw_transaction(
        db,
        batch.outbound_transaction_id,
        f"撤回外协送出 {batch.batch_no}",
        apply_inventory=False,
    )
    product.processing_qty = int(product.processing_qty or 0) - int(batch.quantity)
    product.semi_finished_qty = int(product.semi_finished_qty or 0) + int(batch.quantity)
    db.delete(batch)
    db.flush()
    recalculate_production_plan(db)


def _undo_external_return(db: Session, snap: dict[str, Any]) -> None:
    from .main import lock_active_item

    acquire_planner_lock(db)
    batch_id = int(snap["batch_id"])
    good_qty = int(snap.get("good_qty", 0) or 0)
    scrap_qty = int(snap.get("scrap_qty", 0) or 0)
    batch = db.scalar(
        select(ExternalProcessingBatch)
        .where(ExternalProcessingBatch.id == batch_id)
        .with_for_update()
    )
    if not batch:
        raise HTTPException(404, "外协批次不存在")
    product = lock_active_item(db, batch.product_id, "PRODUCT")
    if int(batch.returned_quantity or 0) < good_qty or int(batch.scrap_quantity or 0) < scrap_qty:
        raise HTTPException(409, "外协批次状态已变更，不能撤回")

    tx_id = snap.get("transaction_id")
    if good_qty > 0 and tx_id:
        if int(product.stock_qty or 0) < good_qty:
            raise HTTPException(409, f"{product.sku} 外协回厂成品已被后续消耗，不能撤回")
        _reverse_raw_transaction(db, int(tx_id), f"撤回外协回厂 {batch.batch_no}")

    product.processing_qty = int(product.processing_qty or 0) + good_qty + scrap_qty
    batch.returned_quantity = int(batch.returned_quantity or 0) - good_qty
    batch.scrap_quantity = int(batch.scrap_quantity or 0) - scrap_qty
    batch.status = snap.get("prev_status") or (
        "SENT" if (batch.returned_quantity + batch.scrap_quantity) == 0 else "PARTIALLY_RETURNED"
    )
    prev_ret_at = snap.get("prev_returned_at")
    batch.returned_at = datetime.fromisoformat(prev_ret_at) if prev_ret_at else None
    db.flush()
    rebalance_product_reservations(db, {batch.product_id})
    recalculate_production_plan(db)


def _undo_purchase_arrival(db: Session, snap: dict[str, Any], request: Request) -> None:
    from . import main as m

    acquire_planner_lock(db)
    commitment_id = int(snap["commitment_id"])
    commitment = db.get(PurchaseCommitment, commitment_id)
    if not commitment:
        raise HTTPException(404, "采购到货记录不存在")
    tx_id = snap.get("related_transaction_id") or commitment.related_transaction_id
    if tx_id:
        tx = db.get(StockTransaction, int(tx_id))
        if tx and tx.status != "REVERSED":
            m.reverse_stock_transaction(int(tx_id), db=db, request=request)
            commitment = db.get(PurchaseCommitment, commitment_id)
    commitment.related_transaction_id = None
    commitment.status = "PLANNED"
    db.flush()
    recalculate_production_plan(db)


def _undo_production_complete(db: Session, snap: dict[str, Any]) -> None:
    from .main import lock_active_item

    acquire_planner_lock(db)
    run_id = int(snap["run_id"])
    run = db.scalar(
        select(ProductionRun)
        .where(ProductionRun.id == run_id)
        .with_for_update()
        .options(selectinload(ProductionRun.allocations), selectinload(ProductionRun.material_reservations))
    )
    if not run or run.status != "COMPLETED":
        raise HTTPException(409, "生产批次状态已变化，不能撤回完工登记")

    product = lock_active_item(db, run.product_id, "PRODUCT")
    produced = int(run.produced_quantity or 0)
    external_required = bool(product.requires_external_processing)
    if external_required:
        if int(product.semi_finished_qty or 0) < produced:
            raise HTTPException(409, "生产产出的半成品已被后续外协送出，不能撤回完工登记")
    else:
        if int(product.stock_qty or 0) < produced:
            raise HTTPException(409, "生产产出的成品已被后续出库/预留消耗，不能撤回完工登记")

    for tx_id in snap.get("created_transaction_ids", []):
        tx = db.scalar(
            select(StockTransaction)
            .where(StockTransaction.id == int(tx_id))
            .with_for_update()
            .options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item))
        )
        if not tx or tx.status == "REVERSED":
            continue
        if tx.transaction_type == "SEMI_FINISHED_IN":
            _reverse_raw_transaction(db, tx.id, f"撤回生产完工 {run.run_no}", apply_inventory=False)
            product.semi_finished_qty = int(product.semi_finished_qty or 0) - produced
        else:
            _reverse_raw_transaction(db, tx.id, f"撤回生产完工 {run.run_no}", apply_inventory=True)

    prev_status = snap.get("prev_status") or "PLANNED"
    run.status = prev_status
    run.produced_quantity = 0
    run.scrap_quantity = 0
    run.actual_end_at = None
    if prev_status == "PLANNED":
        run.actual_start_at = None
        for resv in run.material_reservations:
            if resv.status == "CONSUMED":
                resv.status = "ACTIVE"

    for alloc in list(run.allocations):
        db.delete(alloc)
    db.flush()
    for prev_a in snap.get("prev_allocations", []):
        if db.get(SalesOrderItem, int(prev_a["order_item_id"])):
            eta_raw = prev_a.get("estimated_completion_at")
            db.add(ProductionAllocation(
                production_run_id=run.id,
                order_item_id=int(prev_a["order_item_id"]),
                quantity=int(prev_a["quantity"]),
                sequence=int(prev_a["sequence"]),
                estimated_completion_at=datetime.fromisoformat(eta_raw) if eta_raw else None,
            ))

    db.flush()
    if not external_required:
        rebalance_product_reservations(db, {run.product_id})
    recalculate_production_plan(db)


def _undo_payment(db: Session, payment_id: int) -> None:
    payment = db.scalar(select(Payment).where(Payment.id == payment_id).with_for_update())
    if not payment:
        raise HTTPException(404, "收款记录不存在")
    if float(payment.allocated_amount or 0) > 1e-9 or db.scalar(
        select(PaymentAllocation.id).where(PaymentAllocation.payment_id == payment.id).limit(1)
    ):
        raise HTTPException(409, "该收款已核销应收，请先撤回核销后再撤回收款")
    db.delete(payment)


def _undo_payment_allocate(db: Session, snap: dict[str, Any]) -> None:
    from .main import _receivable_status_from_net

    payment_id = int(snap["payment_id"])
    receivable_id = int(snap["receivable_id"])
    amount = round(float(snap["amount"]), 2)

    payment = db.scalar(select(Payment).where(Payment.id == payment_id).with_for_update())
    receivable = db.scalar(select(Receivable).where(Receivable.id == receivable_id).with_for_update())
    if not payment or not receivable:
        raise HTTPException(404, "收款或应收记录不存在")

    alloc = db.scalar(
        select(PaymentAllocation).where(
            PaymentAllocation.payment_id == payment_id,
            PaymentAllocation.receivable_id == receivable_id,
        )
    )
    if not alloc or float(alloc.amount or 0) + 1e-9 < amount:
        raise HTTPException(409, "核销分配记录已发生变化，不能撤回")

    new_alloc_amt = round(float(alloc.amount) - amount, 2)
    if new_alloc_amt <= 1e-9:
        db.delete(alloc)
    else:
        alloc.amount = new_alloc_amt

    payment.allocated_amount = max(round(float(payment.allocated_amount or 0) - amount, 2), 0.0)
    receivable.settled_amount = max(round(float(receivable.settled_amount or 0) - amount, 2), 0.0)
    offset = round(
        sum(
            float(c.amount or 0)
            for c in db.scalars(
                select(CustomerCredit).where(
                    CustomerCredit.receivable_id == receivable.id,
                    CustomerCredit.kind == "OFFSET_RECEIVABLE",
                )
            ).all()
        ),
        2,
    )
    receivable.status = _receivable_status_from_net(receivable, offset)
