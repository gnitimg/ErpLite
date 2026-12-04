from datetime import date, datetime
import hashlib
import os
import secrets

from fastapi import HTTPException, Request
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session, selectinload

from .models import (
    CustomerCredit, DocumentNumberRule, ExternalProcessingBatch, InventoryItem, OperationLog,
    OrderReturn, OrderShipmentAllocation, Payment, ProductBomItem, ProductionAllocation,
    ProductionRun, Receivable, SalesOrder, SalesOrderItem, StockReservation, StockTransaction,
    StockTransactionItem, User,
)


def client_ip(request: Request) -> str:
    trust = os.getenv("ERP_TRUST_PROXY", "").strip().lower() in {"1", "true", "yes"} or os.getenv("VERCEL", "").strip() == "1"
    if trust:
        rip = request.headers.get("x-real-ip")
        if rip and rip.strip():
            return rip.strip()
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            parts = [p.strip() for p in fwd.split(",") if p.strip()]
            if parts:
                return parts[-1]
    return request.client.host if request.client else "unknown"


def operation_log_dict(l: OperationLog) -> dict:
    return {"id": l.id, "username": l.username, "action": l.action, "target": l.target, "method": l.method, "path": l.path, "ip_address": l.ip_address, "status": l.status, "detail": l.detail, "business_summary": l.business_summary or "", "created_at": l.created_at.isoformat()}


def _pbkdf2_iterations() -> int:
    raw = os.getenv("ERP_PBKDF2_ITERATIONS", "").strip()
    return max(1, min(int(raw), 1_000_000)) if raw.isdigit() else 100000


def hash_password(password: str) -> str:
    salt, iters = secrets.token_hex(16), _pbkdf2_iterations()
    hv = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iters).hex()
    return f"{salt}${hv}" if iters == 100000 else f"{salt}${iters}${hv}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    parts = stored.split("$")
    if len(parts) == 2:
        salt, exp, iters = parts[0], parts[1], 100000
    elif len(parts) == 3 and parts[1].isdigit():
        salt, iters, exp = parts[0], int(parts[1]), parts[2]
    else:
        return False
    return secrets.compare_digest(hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iters).hex(), exp)


def password_strength_ok(password: str) -> bool:
    return len(password) >= 8 and any(c.isalpha() for c in password) and any(c.isdigit() for c in password)


def ensure_default_admin(db: Session) -> None:
    uname = os.getenv("ERP_BOOTSTRAP_ADMIN_USER", "admin").strip() or "admin"
    pw = os.getenv("ERP_BOOTSTRAP_ADMIN_PASSWORD", "12345678")
    if db.scalar(select(User).where(User.username == uname)):
        return
    db.add(User(username=uname, password_hash=hash_password(pw), display_name="管理员", role="ADMIN", must_change_password=not password_strength_ok(pw)))
    db.commit()


DOCUMENT_NUMBER_FIELDS = {
    "SO": SalesOrder.order_no, "ST": StockTransaction.transaction_no, "PR": ProductionRun.run_no,
    "EP": ExternalProcessingBatch.batch_no, "RT": OrderReturn.return_no, "AR": Receivable.receivable_no,
    "PAY": Payment.payment_no, "CR": CustomerCredit.credit_no,
}


def _next_available_from_set(db: Session, document_type: str, prefix: str, start_number: int, digits: int, count: int = 1) -> tuple[int, list[str]]:
    col = DOCUMENT_NUMBER_FIELDS.get(document_type.strip().upper())
    num, d = max(0, int(start_number)), int(digits)
    if col is None:
        nums = list(range(num, num + count))
        return nums[-1] + 1, [f"{prefix}{n:0{d}d}" for n in nums]
    if count == 1:
        cand = f"{prefix}{num:0{d}d}"
        if db.scalar(select(col).where(col == cand).limit(1)) is None:
            return num + 1, [cand]
    used = set(db.scalars(select(col).where(col.like(f"{prefix}%")) if prefix else select(col)).all())
    res: list[str] = []
    while len(res) < count:
        if num > 9_999_999_999:
            raise HTTPException(409, "当前前缀和位数已没有可用的单据编号")
        cand = f"{prefix}{num:0{d}d}"
        if cand not in used:
            res.append(cand); used.add(cand)
        num += 1
    return num, res


def next_available_document_number(db: Session, document_type: str, prefix: str, start_number: int, digits: int) -> tuple[int, str]:
    nn, items = _next_available_from_set(db, document_type, prefix, start_number, digits, count=1)
    return nn - 1, items[0]


def serial_batch(prefix: str, db: Session | None, count: int) -> list[str]:
    if count <= 0:
        return []
    key = prefix.strip().upper()
    if db is None:
        base = datetime.now().strftime("%Y%m%d%H%M%S%f")
        return [f"{key}{base}{i}" for i in range(count)]
    rq = select(DocumentNumberRule).where(DocumentNumberRule.document_type == key)
    if db.bind and db.bind.dialect.name != "sqlite":
        rq = rq.with_for_update()
    rule = db.scalar(rq)
    if rule is None:
        rule = DocumentNumberRule(document_type=key, prefix=key, next_number=1, digits=6)
        db.add(rule); db.flush()
    nn, res = _next_available_from_set(db, key, rule.prefix, int(rule.next_number), int(rule.digits), count=count)
    rule.next_number = nn; db.flush()
    return res


def serial(prefix: str, db: Session | None = None) -> str:
    return serial_batch(prefix, db, 1)[0]


def ensure_sku_available(db: Session, sku: str, exclude_id: int | None = None) -> None:
    q = select(InventoryItem).where(InventoryItem.sku == sku.strip().upper())
    if exclude_id:
        q = q.where(InventoryItem.id != exclude_id)
    if db.scalar(q):
        raise HTTPException(409, "物料编码已存在")


def item_dict(item: InventoryItem, include_bom: bool = False) -> dict:
    d = {
        "id": item.id, "sku": item.sku, "name": item.name, "kind": item.kind, "unit": item.unit, "spec": item.spec,
        "cost_price": item.cost_price, "sale_price": item.sale_price, "min_stock": item.min_stock,
        "daily_capacity": item.daily_capacity, "mold_count": max(int(item.mold_count or 0), 1) if item.kind == "PRODUCT" else 0,
        "stock_qty": item.stock_qty, "semi_finished_qty": int(item.semi_finished_qty or 0),
        "processing_qty": int(item.processing_qty or 0), "requires_external_processing": bool(item.requires_external_processing),
        "external_process_name": item.external_process_name or "", "default_external_lead_days": int(item.default_external_lead_days or 0),
        "sample_stock_qty": item.sample_stock_qty, "supply_mode": item.supply_mode if item.kind == "PART" else "STOCK",
        "active": item.active, "low_stock": item.stock_qty < item.min_stock,
        "created_at": item.created_at.isoformat(), "updated_at": item.updated_at.isoformat(),
    }
    if include_bom:
        d["components"] = [{"id": l.id, "part_id": l.part_id, "part_sku": l.part.sku, "part_name": l.part.name, "unit": l.part.unit, "quantity": l.quantity, "available_stock": l.part.stock_qty} for l in item.bom_components]
    return d


def order_dict(order: SalesOrder) -> dict:
    return {
        "id": order.id, "order_no": order.order_no, "customer_name": order.customer_name,
        "customer_phone": order.customer_phone, "customer_address": order.customer_address, "status": order.status,
        "order_date": order.order_date.isoformat(), "required_date": (order.required_date or order.order_date).isoformat(),
        "total_amount": order.total_amount,
        "estimated_completion_at": order.estimated_completion_at.isoformat() if order.estimated_completion_at else None,
        "eta_calculated_at": order.eta_calculated_at.isoformat() if order.eta_calculated_at else None,
        "eta_reliable": order.eta_reliable, "eta_note": order.eta_note, "notes": order.notes, "created_at": order.created_at.isoformat(),
        "items": [{
            "id": l.id, "product_id": l.product_id, "product_sku": l.product.sku, "product_name": l.product.name,
            "quantity": l.quantity, "shipped_quantity": int(l.shipped_quantity or 0), "returned_quantity": int(l.returned_quantity or 0),
            "replacement_pending_quantity": int(l.replacement_pending_quantity or 0), "replacement_shipped_quantity": int(l.replacement_shipped_quantity or 0),
            "returnable_quantity": max(int(l.shipped_quantity or 0) + int(l.replacement_shipped_quantity or 0) - int(l.returned_quantity or 0), 0),
            "remaining_quantity": max(int(l.quantity) - int(l.shipped_quantity or 0) + int(l.replacement_pending_quantity or 0), 0),
            "reserved_quantity": l.reserved_quantity or 0, "pipeline_quantity": int(l.pipeline_quantity or 0),
            "reference_price": l.reference_price, "unit_price": l.unit_price, "line_total": l.line_total,
            "production_required_quantity": l.production_required_quantity or 0,
            "estimated_completion_at": l.estimated_completion_at.isoformat() if l.estimated_completion_at else None,
            "eta_reliable": l.eta_reliable, "eta_note": l.eta_note,
            "discount_rate": round((l.unit_price / l.reference_price * 100) if l.reference_price else 100, 2),
            "discount_amount": round(max(l.reference_price - l.unit_price, 0) * l.quantity, 2),
        } for l in order.items],
    }


def transaction_dict(tx: StockTransaction) -> dict:
    rep: dict[int, int] = {}
    if "shipment_allocations" in tx.__dict__:
        for a in tx.shipment_allocations:
            if a.fulfillment_type == "REPLACEMENT" and a.order_item_id and a.order_item:
                rep[a.order_item.product_id] = rep.get(a.order_item.product_id, 0) + int(a.quantity)
    return {
        "id": tx.id, "transaction_no": tx.transaction_no, "transaction_type": tx.transaction_type,
        "occurred_at": tx.occurred_at.isoformat(), "related_order_id": tx.related_order_id,
        "related_order_no": tx.order_no_snapshot or (tx.related_order.order_no if tx.related_order else None),
        "related_production_run_id": tx.related_production_run_id,
        "related_production_run_no": tx.related_production_run.run_no if tx.related_production_run else None,
        "counterparty_name": tx.counterparty_name_snapshot or (tx.related_order.customer_name if tx.related_order else None),
        "counterparty_phone": tx.counterparty_phone_snapshot or (tx.related_order.customer_phone if tx.related_order else None),
        "counterparty_address": tx.counterparty_address_snapshot or (tx.related_order.customer_address if tx.related_order else None),
        "operator": tx.operator_snapshot, "notes": tx.notes, "status": tx.status or "POSTED",
        "reversal_of_transaction_id": tx.reversal_of_transaction_id, "reversed_by_transaction_id": tx.reversed_by_transaction_id,
        "lines": [{
            "id": l.id, "item_id": l.item_id, "sku": l.sku_snapshot or l.item.sku, "name": l.name_snapshot or l.item.name,
            "spec": l.spec_snapshot if l.spec_snapshot is not None else l.item.spec, "kind": l.item.kind,
            "unit": l.unit_snapshot or l.item.unit, "inventory_scope": "SAMPLE" if tx.transaction_type == "SAMPLE_ADJUST" else l.item.kind,
            "quantity_change": l.quantity_change, "unit_cost": l.unit_cost, "unit_price": l.unit_price_snapshot,
            "line_total": l.line_total_snapshot, "replacement_quantity": rep.get(l.item_id, 0),
            "inventory_bucket": l.inventory_bucket or "FINISHED", "affects_primary_stock": bool(l.affects_primary_stock),
        } for l in tx.lines],
    }


def create_transaction(
    db: Session, tx_type: str, changes: list[tuple[InventoryItem, float, float]], notes: str = "",
    related_order_id: int | None = None, related_production_run_id: int | None = None,
    occurred_at: datetime | None = None, operator: str | None = None,
    price_snapshots: dict[int, tuple[float, float]] | None = None,
    counterparty_name: str | None = None, counterparty_phone: str | None = None,
    counterparty_address: str | None = None, apply_inventory: bool = True,
) -> StockTransaction:
    if not changes:
        raise HTTPException(400, "库存流水至少需要一项物料变化")
    cmap: dict[int, list] = {}
    for item, delta, uc in changes:
        if abs(float(delta)) <= 1e-9:
            continue
        e = cmap.setdefault(item.id, [item, 0.0, float(uc)])
        e[1] += float(delta)
        if delta > 0 and uc > 0:
            e[2] = float(uc)
    cmap = {k: v for k, v in cmap.items() if abs(v[1]) > 1e-9}
    if not cmap:
        raise HTTPException(400, "库存变化不能全部为零")
    db.flush()
    locked = {i.id: i for i in db.scalars(select(InventoryItem).where(InventoryItem.id.in_(sorted(cmap))).order_by(InventoryItem.id).with_for_update().execution_options(populate_existing=True)).all()} if (db.bind and db.bind.dialect.name != "sqlite") else {k: v[0] for k, v in cmap.items()}
    if len(locked) != len(cmap):
        raise HTTPException(409, "库存物料已被停用或删除，请刷新后重试")
    norm = [(locked[k], round(v[1], 6), v[2]) for k, v in sorted(cmap.items()) if abs(round(v[1], 6)) > 1e-9]
    if not norm:
        raise HTTPException(400, "库存变化不能全部为零")
    for it, d, _ in norm:
        if apply_inventory and not it.active:
            raise HTTPException(409, f"{it.sku} 已停用，不能进行库存操作")
        if apply_inventory and it.stock_qty + d < -1e-9:
            raise HTTPException(409, f"{it.name} 库存不足，当前 {it.stock_qty:g} {it.unit}")
    ro = db.get(SalesOrder, related_order_id) if related_order_id else None
    tx = StockTransaction(
        transaction_no=serial("ST", db), transaction_type=tx_type, notes=notes.strip(),
        related_order_id=related_order_id, related_production_run_id=related_production_run_id,
        occurred_at=occurred_at or datetime.now(), order_no_snapshot=ro.order_no if ro else None,
        counterparty_name_snapshot=counterparty_name.strip() if counterparty_name is not None else (ro.customer_name if ro else None),
        counterparty_phone_snapshot=counterparty_phone.strip() if counterparty_phone is not None else (ro.customer_phone if ro else None),
        counterparty_address_snapshot=counterparty_address.strip() if counterparty_address is not None else (ro.customer_address if ro else None),
        operator_snapshot=operator,
    )
    db.add(tx); db.flush()
    for it, d, uc in norm:
        if apply_inventory:
            os_, ov = float(it.stock_qty), float(it.stock_qty) * float(it.cost_price)
            ns = os_ + float(d)
            it.stock_qty = round(ns, 6)
            if (d > 0 and uc >= 0) or (d < 0 and uc > 0):
                nv = ov + float(d) * float(uc) if d > 0 else max(ov + float(d) * float(uc), 0)
                if ns > 1e-9:
                    it.cost_price = round(nv / ns, 2)
        pr, lt = (price_snapshots or {}).get(it.id, (None, None))
        db.add(StockTransactionItem(transaction_id=tx.id, item_id=it.id, quantity_change=d, unit_cost=uc, sku_snapshot=it.sku, name_snapshot=it.name, spec_snapshot=it.spec, unit_snapshot=it.unit, unit_price_snapshot=pr, line_total_snapshot=lt, inventory_bucket=_infer_inventory_bucket(tx_type, it.kind), affects_primary_stock=apply_inventory))
    db.flush()
    return tx


def production_run_issue_unit_costs(db: Session, run_id: int) -> dict[int, float]:
    tots: dict[int, tuple[float, float]] = {}
    for iid, qc, uc in db.execute(select(StockTransactionItem.item_id, StockTransactionItem.quantity_change, StockTransactionItem.unit_cost).join(StockTransaction, StockTransaction.id == StockTransactionItem.transaction_id).where(StockTransaction.related_production_run_id == run_id, StockTransaction.transaction_type == "PRODUCTION_OUT", StockTransaction.status != "REVERSED")).all():
        q = abs(float(qc or 0)); v, w = tots.get(iid, (0.0, 0.0))
        tots[iid] = (v + q * float(uc or 0), w + q)
    return {iid: v / w if w > 1e-9 else 0.0 for iid, (v, w) in tots.items()}


def production_run_net_material_cost(db: Session, run_id: int) -> float:
    tot = 0.0
    for tt, qc, uc in db.execute(select(StockTransaction.transaction_type, StockTransactionItem.quantity_change, StockTransactionItem.unit_cost).join(StockTransactionItem, StockTransactionItem.transaction_id == StockTransaction.id).where(StockTransaction.related_production_run_id == run_id, StockTransaction.transaction_type.in_(("PRODUCTION_OUT", "PRODUCTION_RETURN")), StockTransaction.status != "REVERSED")).all():
        val = abs(float(qc or 0)) * float(uc or 0)
        tot += val if tt == "PRODUCTION_OUT" else -val
    return round(tot, 2)


def _latest_tx_unit_cost(db: Session, product_id: int, tx_type: str, fallback: float) -> float:
    r = db.execute(select(StockTransactionItem.unit_cost).join(StockTransaction, StockTransaction.id == StockTransactionItem.transaction_id).where(StockTransactionItem.item_id == product_id, StockTransaction.transaction_type == tx_type, StockTransaction.status != "REVERSED").order_by(StockTransaction.id.desc()).limit(1)).first()
    return float(r[0]) if r and r[0] is not None else float(fallback)


def latest_semi_finished_unit_cost(db: Session, product_id: int, fallback: float) -> float:
    return _latest_tx_unit_cost(db, product_id, "SEMI_FINISHED_IN", fallback)


def latest_sale_out_unit_cost(db: Session, product_id: int, fallback: float) -> float:
    return _latest_tx_unit_cost(db, product_id, "SALE_OUT", fallback)


def load_order(db: Session, order_id: int) -> SalesOrder:
    order = db.scalar(select(SalesOrder).where(SalesOrder.id == order_id).options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)))
    if not order:
        raise HTTPException(404, "客单不存在")
    return order


RESERVATION_STATUSES = ("CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP", "PARTIALLY_SHIPPED")


def effective_line_demand(line: SalesOrderItem) -> int:
    return max(int(line.quantity) - int(line.shipped_quantity or 0), 0) + int(line.replacement_pending_quantity or 0)


_TX_BUCKETS = {
    "SAMPLE_ADJUST": "SAMPLE", "SEMI_FINISHED_IN": "SEMI_FINISHED", "PROCESS_OUT": "PROCESSING",
    "PRODUCTION_OUT": "RAW", "PRODUCTION_RETURN": "RAW", "PURCHASE_IN": "RAW",
    "ASSEMBLY_IN": "FINISHED", "SALE_OUT": "FINISHED", "SALE_RETURN_IN": "FINISHED", "PROCESS_RETURN_IN": "FINISHED",
}


def _infer_inventory_bucket(tx_type: str, item_kind: str) -> str:
    return _TX_BUCKETS.get(tx_type, "FINISHED" if item_kind == "PRODUCT" else "RAW")


def rebalance_product_reservations(db: Session, product_ids: set[int] | None = None) -> None:
    if product_ids is None:
        product_ids = set(db.scalars(select(SalesOrderItem.product_id).join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id).where(SalesOrder.status.in_(RESERVATION_STATUSES)).distinct()).all())
    if product_ids and db.bind and db.bind.dialect.name != "sqlite":
        db.scalars(select(InventoryItem).where(InventoryItem.id.in_(sorted(product_ids))).order_by(InventoryItem.id).with_for_update()).all()
    q = select(SalesOrderItem).join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id).options(selectinload(SalesOrderItem.product)).where(SalesOrder.status.in_(RESERVATION_STATUSES)).order_by(SalesOrder.required_date, SalesOrder.order_date, SalesOrder.id, SalesOrderItem.id)
    if product_ids:
        q = q.where(SalesOrderItem.product_id.in_(product_ids))
    if db.bind and db.bind.dialect.name != "sqlite":
        q = q.with_for_update()
    lines = db.scalars(q).all()
    lids = [l.id for l in lines]
    rmap = {r.order_item_id: r for r in db.scalars(select(StockReservation).where(StockReservation.order_item_id.in_(lids))).all()} if lids else {}
    rem, new_res, now = {}, [], datetime.now()
    for l in lines:
        avail = rem.setdefault(l.product_id, float(l.product.stock_qty))
        rq = int(min(effective_line_demand(l), max(avail, 0)))
        l.reserved_quantity = rq
        st = "ACTIVE" if rq > 1e-9 else "RELEASED"
        r = rmap.get(l.id)
        if r is None:
            new_res.append({"order_item_id": l.id, "product_id": l.product_id, "quantity": rq, "status": st, "created_at": now, "updated_at": now})
        else:
            r.quantity, r.status = rq, st
        rem[l.product_id] = avail - rq
    if new_res:
        db.execute(insert(StockReservation), new_res)
    aff_orders = {l.order_id for l in lines}
    if aff_orders:
        for ao in db.scalars(select(SalesOrder).where(SalesOrder.id.in_(aff_orders), SalesOrder.status.in_(RESERVATION_STATUSES)).options(selectinload(SalesOrder.items))).all():
            ols = ao.items
            if all(int(l.shipped_quantity or 0) >= int(l.quantity) and int(l.replacement_pending_quantity or 0) <= 0 for l in ols):
                ao.status = "FULFILLED"
            elif any(int(l.shipped_quantity or 0) > 0 for l in ols):
                ao.status = "PARTIALLY_SHIPPED"
            elif all(int(l.reserved_quantity or 0) >= effective_line_demand(l) for l in ols):
                ao.status = "READY_TO_SHIP"
            else:
                ao.status = "WAITING_MATERIALS"
    db.flush()


def reserved_product_quantities(db: Session, product_ids: set[int] | list[int], exclude_order_id: int | None = None) -> dict[int, float]:
    ids = list(set(product_ids))
    if not ids:
        return {}
    q = select(StockReservation.product_id, func.coalesce(func.sum(StockReservation.quantity), 0)).join(SalesOrderItem, SalesOrderItem.id == StockReservation.order_item_id).join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id).where(StockReservation.product_id.in_(ids), StockReservation.status == "ACTIVE", SalesOrder.status.in_(RESERVATION_STATUSES)).group_by(StockReservation.product_id)
    if exclude_order_id is not None:
        q = q.where(SalesOrderItem.order_id != exclude_order_id)
    return {pid: float(qty or 0) for pid, qty in db.execute(q).all()}


def reserved_product_quantity(db: Session, product_id: int, exclude_order_id: int | None = None) -> float:
    return reserved_product_quantities(db, [product_id], exclude_order_id).get(product_id, 0.0)


def order_workflows_batch(db: Session, orders: list[SalesOrder]) -> dict[int, dict]:
    if not orders:
        return {}
    pids = {l.product_id for o in orders for l in o.items}
    lids = [l.id for o in orders for l in o.items]
    rbo: dict[int, dict[int, float]] = {}
    tot_r: dict[int, float] = {}
    prio: dict[int, list[int]] = {}
    if pids:
        for pid, oid, qty in db.execute(select(StockReservation.product_id, SalesOrderItem.order_id, func.coalesce(func.sum(StockReservation.quantity), 0)).join(SalesOrderItem, SalesOrderItem.id == StockReservation.order_item_id).join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id).where(StockReservation.product_id.in_(pids), StockReservation.status == "ACTIVE", SalesOrder.status.in_(RESERVATION_STATUSES)).group_by(StockReservation.product_id, SalesOrderItem.order_id)).all():
            q = float(qty or 0)
            rbo.setdefault(pid, {})[oid] = q
            tot_r[pid] = tot_r.get(pid, 0.0) + q
        seen: set[tuple[int, int]] = set()
        for pid, oid in db.execute(select(SalesOrderItem.product_id, SalesOrder.id).join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id).where(SalesOrderItem.product_id.in_(pids), SalesOrder.status.in_(RESERVATION_STATUSES)).order_by(SalesOrder.required_date, SalesOrder.order_date, SalesOrder.id)).all():
            if (pid, oid) not in seen:
                seen.add((pid, oid)); prio.setdefault(pid, []).append(oid)
    prank = {pid: {oid: idx + 1 for idx, oid in enumerate(oids)} for pid, oids in prio.items()}
    run_by_item = {iid: float(q or 0) for iid, q in db.execute(select(ProductionAllocation.order_item_id, func.coalesce(func.sum(ProductionAllocation.quantity), 0)).join(ProductionRun, ProductionRun.id == ProductionAllocation.production_run_id).where(ProductionAllocation.order_item_id.in_(lids), ProductionRun.status == "RUNNING").group_by(ProductionAllocation.order_item_id)).all()} if lids else {}
    res: dict[int, dict] = {}
    for order in orders:
        plines, mmap, mbom = [], {}, []
        for l in order.items:
            rem_q = effective_line_demand(l)
            rsrv, pid = min(int(l.reserved_quantity or 0), rem_q), l.product_id
            oth_r = max(tot_r.get(pid, 0.0) - rbo.get(pid, {}).get(order.id, 0.0), 0.0)
            free = max(float(l.product.stock_qty) - oth_r - rsrv, 0)
            pipe = min(int(l.pipeline_quantity or 0), max(rem_q - rsrv, 0))
            preq = max(rem_q - rsrv - pipe, 0)
            ptot, prk = len(prio.get(pid, ())), prank.get(pid, {}).get(order.id, 1)
            plines.append({
                "order_item_id": l.id, "product_id": pid, "sku": l.product.sku, "name": l.product.name, "unit": l.product.unit,
                "ordered_quantity": l.quantity, "shipped_quantity": int(l.shipped_quantity or 0), "remaining_quantity": rem_q,
                "reserved_quantity": rsrv, "current_stock": int(l.product.stock_qty or 0), "reserved_by_other_orders": int(oth_r),
                "pipeline_quantity": pipe, "free_stock": round(free, 6), "production_required": round(preq, 6),
                "bom_configured": bool(l.product.bom_components), "priority_rank": prk, "priority_total": ptot,
                "waiting_for_earlier_orders": prk > 1 and oth_r > 0 and rsrv < rem_q,
                "estimated_completion_at": l.estimated_completion_at.isoformat() if l.estimated_completion_at else None,
                "eta_reliable": l.eta_reliable, "eta_note": l.eta_note,
            })
            if preq <= 1e-9:
                continue
            if not l.product.bom_components:
                mbom.append({"product_id": pid, "sku": l.product.sku, "name": l.product.name}); continue
            eff_m = max(float(preq) - run_by_item.get(l.id, 0.0), 0.0)
            if eff_m <= 1e-9:
                continue
            for c in l.product.bom_components:
                m = mmap.setdefault(c.part_id, {"part_id": c.part_id, "sku": c.part.sku, "name": c.part.name, "unit": c.part.unit, "supply_mode": c.part.supply_mode or "STOCK", "required_quantity": 0.0, "available_stock": float(c.part.stock_qty)})
                m["required_quantity"] += float(c.quantity) * eff_m
        mlines = []
        for m in mmap.values():
            m["required_quantity"] = round(m["required_quantity"], 6)
            m["shortage_quantity"] = round(max(m["required_quantity"] - m["available_stock"], 0), 6)
            mlines.append(m)
        mlines.sort(key=lambda r: (r["shortage_quantity"] <= 0, r["sku"]))
        has_sh, prod_req, ready = any(r["shortage_quantity"] > 1e-9 for r in mlines), any(r["production_required"] > 1e-9 for r in plines), all(r["reserved_quantity"] >= r["remaining_quantity"] for r in plines)
        nxt = {"DRAFT": "CONFIRM", "FULFILLED": "COMPLETED", "CANCELLED": "CANCELLED"}.get(order.status) or ("SHIP" if ready else ("CONFIGURE_BOM" if mbom else ("PURCHASE" if has_sh else ("PRODUCE" if prod_req else "CHECK_STOCK"))))
        res[order.id] = {
            "order_id": order.id, "order_no": order.order_no, "status": order.status, "ready_to_ship": ready, "next_action": nxt,
            "product_lines": plines, "material_lines": mlines, "missing_bom": mbom,
            "estimated_completion_at": order.estimated_completion_at.isoformat() if order.estimated_completion_at else None,
            "eta_calculated_at": order.eta_calculated_at.isoformat() if order.eta_calculated_at else None,
            "eta_reliable": order.eta_reliable, "eta_note": order.eta_note,
        }
    return res


def order_workflow_dict(db: Session, order: SalesOrder) -> dict:
    return order_workflows_batch(db, [order])[order.id]


def prepare_order_stock(db: Session, order: SalesOrder) -> dict:
    raise HTTPException(410, "订单级备货已停用，请使用待购买、订单排产和生产入库流程")


def release_order_reservations(db: Session, order: SalesOrder) -> None:
    lids = [l.id for l in order.items]
    if lids:
        for r in db.scalars(select(StockReservation).where(StockReservation.order_item_id.in_(lids))).all():
            r.quantity, r.status = 0, "RELEASED"
    for l in order.items:
        l.reserved_quantity = 0


def seed_demo(db: Session) -> None:
    if db.scalar(select(InventoryItem.id).limit(1)):
        return
    parts = [
        InventoryItem(sku="P-AL-001", name="铝合金外壳", kind="PART", unit="个", spec="120×80×35mm", cost_price=18.5, min_stock=30),
        InventoryItem(sku="P-PCB-002", name="控制主板", kind="PART", unit="块", spec="V2.1 / 24V", cost_price=68, min_stock=20),
        InventoryItem(sku="P-SCR-003", name="M3 固定螺丝", kind="PART", unit="颗", spec="M3×8", cost_price=0.12, min_stock=200),
        InventoryItem(sku="P-CAB-004", name="电源连接线", kind="PART", unit="根", spec="1.5m", cost_price=6.8, min_stock=40),
    ]
    products = [
        InventoryItem(sku="FG-CTRL-A", name="智能控制器 A", kind="PRODUCT", unit="台", spec="标准版", cost_price=96, sale_price=239, min_stock=8),
        InventoryItem(sku="FG-CTRL-P", name="智能控制器 Pro", kind="PRODUCT", unit="台", spec="增强版", cost_price=128, sale_price=329, min_stock=5),
    ]
    db.add_all(parts + products); db.flush()
    db.add_all([
        ProductBomItem(product_id=products[0].id, part_id=parts[0].id, quantity=1), ProductBomItem(product_id=products[0].id, part_id=parts[1].id, quantity=1), ProductBomItem(product_id=products[0].id, part_id=parts[2].id, quantity=4),
        ProductBomItem(product_id=products[1].id, part_id=parts[0].id, quantity=1), ProductBomItem(product_id=products[1].id, part_id=parts[1].id, quantity=1), ProductBomItem(product_id=products[1].id, part_id=parts[2].id, quantity=6), ProductBomItem(product_id=products[1].id, part_id=parts[3].id, quantity=1),
    ])
    create_transaction(db, "OPENING", [(parts[0], 120, parts[0].cost_price), (parts[1], 75, parts[1].cost_price), (parts[2], 600, parts[2].cost_price), (parts[3], 90, parts[3].cost_price), (products[0], 16, products[0].cost_price), (products[1], 8, products[1].cost_price)], "系统演示期初库存")
    order = SalesOrder(order_no=serial("SO", db), customer_name="上海示例科技", customer_phone="021-5555 0188", customer_address="上海市浦东新区", status="CONFIRMED", order_date=date.today(), required_date=date.today(), notes="演示客单", items=[SalesOrderItem(product_id=products[0].id, quantity=3, reference_price=239, unit_price=239, line_total=717)], total_amount=717)
    db.add(order); db.commit()
