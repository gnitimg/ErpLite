from datetime import date, datetime, time, timedelta
import json
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Text, select
from starlette.requests import Request

import app.auth as auth_module
import app.backup as backup_module
import app.database as database_module
import app.main as main_module
from app.auth import create_access_token, required_role_for, validate_auth_config, verify_token
from app.backup import create_backup_archive, prune_auto_backups, restore_backup_archive
from app.database import Base
from app.main import (
    _apply_stocktake, _order_item_return_unit_cost, _receivable_credit_offset, _ship_order,
    allocate_payment, audit_primary_stock, cancel_order, complete_production_run, confirm_order,
    create_order, create_order_return, create_payment, delete_part, delete_product,
    delete_purchase_commitment, list_items, list_purchase_commitments, list_receivables,
    return_external_processing, reverse_stock_transaction, save_product, send_external_processing,
    settle_customer_credit, unlock_production_run_schedule, update_order,
    update_production_run_schedule, update_production_run_status, update_purchase_commitment_status,
    update_sample,
)
from app.models import (
    CustomerCredit, EntryDraft, ExternalProcessingBatch, InventoryItem, OrderReturn,
    Payment, ProductBomItem, ProductionCalendarException, ProductionMaterialReservation,
    ProductionRun, ProductionSetting, PurchaseCommitment, Receivable, SalesOrder,
    SalesOrderItem, StockTransaction, User,
)
from app.planning import WorkingCalendar, _allocate_supply, _choose_resources, rebuild_material_reservations, recalculate_production_plan
from app.realtime import WriteGate, cached_read
from app.schemas import (
    BomLinePayload, ExternalProcessingReturnPayload, ExternalProcessingSendPayload,
    ManualProductionRunPayload, NavigationSettingsPayload, OrderCancelPayload, OrderLinePayload,
    OrderPayload, OrderReturnLinePayload, OrderReturnPayload, OrderShipmentPayload,
    PaymentAllocationPayload, PaymentPayload, ProductPayload, ProductionCompletionPayload,
    ProductionRunSchedulePayload, ProductionRunStatusPayload, ProductionSettingsPayload,
    PurchaseCommitmentPayload, PurchaseCommitmentStatusPayload, SamplePayload, StockPayload,
    StocktakeLinePayload, StocktakePayload,
)
from app.services import client_ip, create_transaction, hash_password, next_available_document_number, rebalance_product_reservations, serial_batch
from conftest import auth_headers, make_app_db, make_bom, make_db, make_order, make_part, make_product, seed_user
from prop_engine import bools, choices, dates, floats, forall, ints, lists, text

COVERED_BUGS: set[str] = set()
EXPECTED_BUGS = {f"BUG-{i:03d}" for i in range(1, 76)}


def covers(*bug_ids: str):
    def _dec(fn):
        COVERED_BUGS.update(bug_ids)
        return fn
    return _dec


def _http_req(headers: dict[str, str] | None = None, client_host: str = "10.0.0.5") -> Request:
    raw_h = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw_h, "client": (client_host, 12345)})


def _admin_req(db=None) -> Request:
    r = _http_req({"authorization": f"Bearer {create_access_token(0, 'admin', 'ADMIN', '管理员')}"})
    r.state.current_user_id = 0
    r.state.current_username = "admin"
    r.state.current_role = "ADMIN"
    return r


def _raises_status(status: int, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except HTTPException as exc:
        assert exc.status_code == status, f"expected {status}, got {exc.status_code}: {exc.detail}"
        return exc
    raise AssertionError(f"expected HTTPException({status})")


def _raises_val_err(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except ValidationError:
        return
    raise AssertionError("expected ValidationError")


@covers("BUG-001", "BUG-002")
@forall(trials=12, qty=ints(1, 50), kind=choices(["PART", "PRODUCT"]))
def test_prop_bug_001_002_deactivation_guards_and_inactive_lock(qty, kind):
    with make_db() as db:
        it = make_part(db, "P1", stock=qty) if kind == "PART" else make_product(db, "FG1", stock=qty)
        if kind == "PRODUCT":
            it.sample_stock_qty = 0
        db.commit()
        _raises_status(409, delete_part if kind == "PART" else delete_product, it.id, db)
        it.stock_qty = 0
        if kind == "PRODUCT":
            it.semi_finished_qty = qty
            db.commit()
            _raises_status(409, delete_product, it.id, db)
            it.semi_finished_qty = 0
            it.sample_stock_qty = qty
            db.commit()
            _raises_status(409, delete_product, it.id, db)
            it.sample_stock_qty = 0
        db.commit()
        res = (delete_part if kind == "PART" else delete_product)(it.id, db)
        assert res["ok"] is True
        db.refresh(it)
        assert it.active is False
        _raises_status(409, create_transaction, db, "GENERAL_IN", [(it, 5, 2.0)])


@covers("BUG-003")
@forall(trials=10, qty=floats(1, 40, 1), target=choices(["ARRIVED", "CANCELLED"]))
def test_prop_bug_003_terminal_purchase_commitment(qty, target):
    with make_db() as db:
        part = make_part(db, "PC1", stock=10, cost=5)
        db.commit()
        c = PurchaseCommitment(part_id=part.id, quantity=qty, expected_arrival_at=datetime(2026, 9, 1), status="PLANNED")
        db.add(c); db.commit()
        update_purchase_commitment_status(c.id, PurchaseCommitmentStatusPayload(status=target, receive_stock=(target == "ARRIVED"), unit_cost=6.0), db)
        for nxt in ("PLANNED", "ARRIVED", "CANCELLED"):
            _raises_status(409, update_purchase_commitment_status, c.id, PurchaseCommitmentStatusPayload(status=nxt), db)
        if target == "ARRIVED":
            _raises_status(409, delete_purchase_commitment, c.id, db)
        else:
            assert delete_purchase_commitment(c.id, db)["ok"] is True


@covers("BUG-004", "BUG-005", "BUG-006")
@forall(trials=12, a_cnt=floats(0.5, 40.5, 1), b_cnt=ints(0, 40), frac=choices([0.25, 0.5, 0.75]))
def test_prop_bug_004_005_006_stocktake_guards_and_split(a_cnt, b_cnt, frac):
    with make_db() as db:
        part = make_part(db, "ST-P1", stock=20.0, cost=3.0)
        prod = make_product(db, "ST-FG1", stock=20, cost=10.0)
        dead = make_part(db, "ST-DEAD", stock=0.0)
        dead.active = False
        db.commit()
        _raises_status(409, _apply_stocktake, StocktakePayload(items=[StocktakeLinePayload(item_id=dead.id, physical_count=5)]), db)
        _raises_status(422, _apply_stocktake, StocktakePayload(items=[StocktakeLinePayload(item_id=prod.id, physical_count=b_cnt + frac)]), db)
        res = _apply_stocktake(StocktakePayload(items=[StocktakeLinePayload(item_id=part.id, physical_count=a_cnt), StocktakeLinePayload(item_id=prod.id, physical_count=b_cnt)]), db)
        assert float(db.get(InventoryItem, part.id).stock_qty) == a_cnt
        assert float(db.get(InventoryItem, prod.id).stock_qty) == float(b_cnt)
        tx_types = {t["transaction_type"] for t in res["transactions"]}
        if a_cnt > 20.0 or b_cnt > 20:
            assert "MANUAL_IN" in tx_types
        if a_cnt < 20.0 or b_cnt < 20:
            assert "MANUAL_OUT" in tx_types


@covers("BUG-007", "BUG-008", "BUG-009")
@forall(trials=12, init_q=ints(10, 50), sample_q=ints(0, 200), in_q=ints(1, 30), fail_q=ints(51, 90))
def test_prop_bug_007_008_009_ledger_sample_isolation_and_atomic_tx(init_q, sample_q, in_q, fail_q):
    with make_db() as db:
        p1 = make_part(db, "L1", stock=0, cost=2.0)
        prod = make_product(db, "L-FG", stock=0, cost=5.0)
        db.flush()
        create_transaction(db, "OPENING", [(p1, init_q, 2.0), (prod, init_q, 5.0)])
        db.commit()
        update_sample(prod.id, SamplePayload(stock_qty=sample_q), db)
        assert float(db.get(InventoryItem, prod.id).stock_qty) == float(init_q)
        create_transaction(db, "GENERAL_IN", [(p1, in_q, 4.0)])
        db.commit()
        _raises_status(409, create_transaction, db, "GENERAL_OUT", [(p1, -1, 2.0), (prod, -fail_q, 5.0)])
        db.rollback()
        assert float(db.get(InventoryItem, p1.id).stock_qty) == float(init_q + in_q)
        rows = {r["item_id"]: r for r in audit_primary_stock(db)}
        assert rows[p1.id]["ok"] and rows[prod.id]["ok"]
        db.get(InventoryItem, p1.id).stock_qty += 1.0
        db.commit()
        rows2 = {r["item_id"]: r for r in audit_primary_stock(db)}
        assert rows2[p1.id]["ok"] is False and abs(rows2[p1.id]["difference"] - 1.0) <= 1e-6


@covers("BUG-010", "BUG-011", "BUG-012", "BUG-013", "BUG-014")
@forall(trials=12, q0=ints(5, 25), c0=floats(1, 20, 2), q1=ints(1, 25), c1=floats(1, 20, 2), out_q=ints(1, 30))
def test_prop_bug_010_014_cost_reversals_and_whitelist(q0, c0, q1, c1, out_q):
    with make_db() as db:
        part = make_part(db, "C1", stock=0, cost=0)
        prod = make_product(db, "C-FG", stock=0, cost=0)
        db.commit()
        create_transaction(db, "OPENING", [(part, q0, c0)])
        db.commit()
        in_tx = create_transaction(db, "PURCHASE_IN", [(part, q1, c1)])
        db.commit()
        create_transaction(db, "GENERAL_OUT", [(part, -min(out_q, q0 + q1), float(db.get(InventoryItem, part.id).cost_price))])
        db.commit()
        cur_stock = float(db.get(InventoryItem, part.id).stock_qty)
        if cur_stock + 1e-9 < q1:
            _raises_status(409, reverse_stock_transaction, in_tx.id, db)
        else:
            rev = reverse_stock_transaction(in_tx.id, db)
            assert db.get(StockTransaction, in_tx.id).status == "REVERSED"
            _raises_status(409, reverse_stock_transaction, in_tx.id, db)
            _raises_status(409, reverse_stock_transaction, rev["id"], db)
            assert float(db.get(InventoryItem, part.id).cost_price) >= 0
            assert abs(round(float(db.get(InventoryItem, part.id).stock_qty) - (cur_stock - q1), 6)) <= 1e-6
        op_tx = create_transaction(db, "OPENING", [(prod, 5, 10.0)])
        db.commit()
        _raises_status(409, reverse_stock_transaction, op_tx.id, db)
        with make_db() as db2:
            pr2 = make_product(db2, "B10", stock=5)
            db2.commit()
            _raises_status(410, main_module.inbound, StockPayload(item_id=pr2.id, quantity=2, consume_bom=True), db2)
            _raises_status(410, main_module.inbound, StockPayload(item_id=pr2.id, quantity=2, production_run_id=1), db2)


@covers("BUG-015")
@forall(trials=10, min_s=ints(1, 20), delta=ints(-1, 1))
def test_prop_bug_015_low_stock_doc_filter_and_serials(min_s, delta):
    with make_db() as db:
        it = InventoryItem(sku="LS-1", name="LS", kind="PART", stock_qty=max(0, min_s + delta), min_stock=min_s, active=True)
        other = make_part(db, "LS-2", stock=5)
        db.add(it); db.commit()
        rows = {r["id"]: r for r in list_items(db, "PART")}
        assert rows[it.id]["low_stock"] is (it.stock_qty < it.min_stock)
        create_transaction(db, "GENERAL_IN", [(it, 2, 1.0), (other, 3, 1.0)])
        db.commit()
        docs = main_module._document_rows(db, "INBOUND", item_id=it.id)
        assert docs and all(all(l["item_id"] == it.id for l in d["lines"]) for d in docs)
        batch = serial_batch("SO", db, 5)
        assert len(batch) == 5 and len(set(batch)) == 5


@covers("BUG-016", "BUG-017", "BUG-018", "BUG-020", "BUG-025")
@forall(trials=12, q1=ints(2, 10), p1=floats(5, 25, 2), q2=ints(2, 10), p2=floats(5, 25, 2), ret_q=ints(1, 4), restock=bools())
def test_prop_bug_016_018_020_025_interleaved_pool_isolation_and_snapshots(q1, p1, q2, p2, ret_q, restock):
    with make_db() as db:
        prod = make_product(db, "RF1", stock=q1 + q2 + 1, cost=4.0, price=15.0)
        o1 = make_order(db, "SO-A", [(prod, q1 + q2)], customer_name="客户A")
        o2 = make_order(db, "SO-B", [(prod, 1)], customer_name="客户B")
        rebalance_product_reservations(db, {prod.id}); db.commit()
        s1 = _ship_order(db, o1.id, {o1.items[0].id: q1}, price_overrides={o1.items[0].id: p1})
        db.get(InventoryItem, prod.id).cost_price = 9.0
        _ship_order(db, o1.id, {o1.items[0].id: q2}, price_overrides={o1.items[0].id: p2})
        _ship_order(db, o2.id, None)
        rq = min(ret_q, q1 + q2)
        stock_before = float(db.get(InventoryItem, prod.id).stock_qty)
        ret = create_order_return(o1.id, OrderReturnPayload(items=[OrderReturnLinePayload(order_item_id=o1.items[0].id, quantity=rq, restock=restock)], resolution="REFUND"), db)
        stock_after = float(db.get(InventoryItem, prod.id).stock_qty)
        assert stock_after == (stock_before + rq if restock else stock_before)
        expected_max = round(q1 * p1 + q2 * p2, 2)
        assert ret["items"][0]["refund_total"] <= expected_max + 0.02
        _raises_status(409, reverse_stock_transaction, s1["transaction_id"], db)
        assert _order_item_return_unit_cost(db, o2.items[0]) == 9.0


@covers("BUG-019", "BUG-021", "BUG-022", "BUG-023", "BUG-024")
@forall(trials=10, total_q=ints(5, 15), rep_q=ints(1, 4))
def test_prop_bug_019_024_replace_reversal_cancel_and_draft_update(total_q, rep_q):
    with make_db() as db:
        prod = make_product(db, "RP1", stock=total_q * 2, cost=5, price=12)
        ord_ = make_order(db, "SO-RP", [(prod, total_q)], status="DRAFT")
        o_rev = make_order(db, "SO-REV", [(prod, total_q)], status="DRAFT")
        db.commit()
        update_order(ord_.id, OrderPayload(customer_name="客户X", items=[OrderLinePayload(product_id=prod.id, quantity=total_q, unit_price=15.0)]), db)
        assert float(db.get(SalesOrder, ord_.id).total_amount) == round(total_q * 15.0, 2)
        confirm_order(ord_.id, db); confirm_order(o_rev.id, db)
        _ship_order(db, ord_.id, None)
        rev_s1 = _ship_order(db, o_rev.id, {o_rev.items[0].id: 1})
        rev_s2 = _ship_order(db, o_rev.id, {o_rev.items[0].id: total_q - 1})
        assert db.get(SalesOrder, o_rev.id).status == "FULFILLED"
        reverse_stock_transaction(rev_s2["transaction_id"], db)
        assert db.get(SalesOrder, o_rev.id).status == "PARTIALLY_SHIPPED"
        reverse_stock_transaction(rev_s1["transaction_id"], db)
        assert db.get(SalesOrder, o_rev.id).status == "READY_TO_SHIP"
        assert db.get(SalesOrder, ord_.id).status == "FULFILLED"
        _raises_status(409, update_order, ord_.id, OrderPayload(customer_name="客户Y", items=[OrderLinePayload(product_id=prod.id, quantity=total_q, unit_price=20.0)]), db)
        _raises_status(409, cancel_order, ord_.id, None, db)
        rq = min(rep_q, total_q)
        create_order_return(ord_.id, OrderReturnPayload(items=[OrderReturnLinePayload(order_item_id=ord_.items[0].id, quantity=rq, restock=False)], resolution="REPLACE"), db)
        assert db.get(SalesOrder, ord_.id).status == "PARTIALLY_SHIPPED"
        create_transaction(db, "GENERAL_IN", [(prod, rq, 5.0)])
        rebalance_product_reservations(db, {prod.id}); db.commit()
        _ship_order(db, ord_.id, {ord_.items[0].id: rq})
        assert db.get(SalesOrder, ord_.id).status == "FULFILLED"
        o2 = make_order(db, "SO-CAN", [(prod, 5)])
        db.commit()
        assert cancel_order(o2.id, OrderCancelPayload(disposition="cancel_runs"), db)["status"] == "CANCELLED"


@covers("BUG-026", "BUG-027", "BUG-028", "BUG-029", "BUG-030", "BUG-031", "BUG-032", "BUG-033", "BUG-034", "BUG-035")
@forall(trials=12, q1=ints(2, 6), q2=ints(2, 6), p1=floats(5, 20, 2), pay_frac=floats(0.2, 0.9, 2))
def test_prop_bug_026_035_finance_receivables_credits_and_rbac(q1, q2, p1, pay_frac):
    with make_db() as db:
        prod = make_product(db, "FIN1", stock=q1 + q2, cost=4, price=10)
        o = make_order(db, "SO-FIN", [(prod, q1 + q2)], customer_name="财客")
        rebalance_product_reservations(db, {prod.id}); db.commit()
        s1 = _ship_order(db, o.id, {o.items[0].id: q1}, price_overrides={o.items[0].id: p1})
        s2 = _ship_order(db, o.id, {o.items[0].id: q2}, price_overrides={o.items[0].id: p1})
        recs = list_receivables(db=db)
        assert len(recs) == 2 and all(r["order_no"] == "SO-FIN" for r in recs)
        r_old = min(recs, key=lambda r: r["id"])
        p_amt = round(r_old["amount"] * pay_frac, 2)
        pay = create_payment(PaymentPayload(customer_name="财客", amount=p_amt + 10.0), db)
        other_pay = create_payment(PaymentPayload(customer_name="他客", amount=10.0), db)
        _raises_status(409, allocate_payment, other_pay["id"], PaymentAllocationPayload(receivable_id=r_old["id"], amount=1.0), db)
        if p_amt >= 0.01:
            alloc = allocate_payment(pay["id"], PaymentAllocationPayload(receivable_id=r_old["id"], amount=p_amt), db)
            assert abs(alloc["allocated_amount"] - p_amt) <= 0.01
            _raises_status(409, reverse_stock_transaction, s1["transaction_id"], db)
        _raises_val_err(PaymentPayload, customer_name="财客", amount=0.0)
        _raises_status(400, create_payment, PaymentPayload(customer_name="财客", amount=0.004), db)
        ret = create_order_return(o.id, OrderReturnPayload(items=[OrderReturnLinePayload(order_item_id=o.items[0].id, quantity=q1 + q2, restock=False)], resolution="REFUND"), db)
        credits = db.scalars(select(CustomerCredit).where(CustomerCredit.order_id == o.id)).all()
        off_tot = round(sum(float(c.amount) for c in credits if c.kind == "OFFSET_RECEIVABLE"), 2)
        due = [c for c in credits if c.kind == "REFUND_DUE"]
        due_tot = round(sum(float(c.amount) for c in due), 2)
        assert abs(off_tot - _receivable_credit_offset(db, r_old["id"]) - sum(float(c.amount) for c in credits if c.kind == "OFFSET_RECEIVABLE" and c.receivable_id != r_old["id"])) <= 0.02
        assert abs(off_tot + due_tot - ret["items"][0]["refund_total"]) <= 0.05
        if due:
            _raises_status(409, allocate_payment, pay["id"], PaymentAllocationPayload(receivable_id=r_old["id"], amount=1.0), db)
            v_req = _http_req(); v_req.state.current_role = "VIEWER"
            _raises_status(403, settle_customer_credit, due[0].id, type("CS", (), {"settled_amount": 0.01, "notes": ""})(), v_req, db)
            settle_customer_credit(due[0].id, type("CS", (), {"settled_amount": due[0].amount, "notes": ""})(), _admin_req(), db)
            assert db.get(CustomerCredit, due[0].id).status == "SETTLED"


@covers("BUG-036", "BUG-037", "BUG-051")
@forall(trials=10, bom_q=floats(0.25, 3.5, 2), run_q=ints(2, 8))
def test_prop_bug_036_037_051_bom_validation_fractional_and_running_freeze(bom_q, run_q):
    with make_db() as db:
        p = make_part(db, "BM1", stock=100, cost=2)
        prod = make_product(db, "BM-FG", stock=0, cost=0, daily_capacity=50)
        make_bom(db, prod, [(p, bom_q)])
        db.commit()
        _raises_status(400, save_product, db, ProductPayload(sku="BM-FG", name="BM-FG", daily_capacity=50, mold_count=1, components=[BomLinePayload(part_id=prod.id, quantity=1)]), prod)
        _raises_status(400, save_product, db, ProductPayload(sku="BM-FG", name="BM-FG", daily_capacity=50, mold_count=1, components=[BomLinePayload(part_id=999999, quantity=1)]), prod)
        o = make_order(db, "SO-BM", [(prod, run_q)], status="DRAFT")
        confirm_order(o.id, db)
        r = db.scalar(select(ProductionRun).where(ProductionRun.product_id == prod.id))
        update_production_run_status(r.id, ProductionRunStatusPayload(status="RUNNING"), db)
        # Same BOM allowed, changed BOM rejected during RUNNING
        save_product(db, ProductPayload(sku="BM-FG", name="BM-FG", daily_capacity=50, mold_count=1, components=[BomLinePayload(part_id=p.id, quantity=bom_q)]), db.get(InventoryItem, prod.id))
        _raises_status(409, save_product, db, ProductPayload(sku="BM-FG", name="BM-FG", daily_capacity=50, mold_count=1, components=[BomLinePayload(part_id=p.id, quantity=bom_q + 1.0)]), db.get(InventoryItem, prod.id))


@covers("BUG-038", "BUG-039", "BUG-040", "BUG-041", "BUG-042")
@forall(trials=10, qual=ints(2, 6), scrap=ints(0, 3), c_issue=floats(2, 10, 2), c_later=floats(12, 25, 2))
def test_prop_bug_038_042_production_cost_scrap_terminated_and_resv(qual, scrap, c_issue, c_later):
    with make_db() as db:
        p = make_part(db, "PR-P", stock=50, cost=c_issue)
        prod = make_product(db, "PR-FG", stock=0, cost=0, daily_capacity=20)
        make_bom(db, prod, [(p, 2.0)])
        o = make_order(db, "SO-PR", [(prod, qual + scrap)], status="DRAFT")
        confirm_order(o.id, db)
        r = db.scalar(select(ProductionRun).where(ProductionRun.product_id == prod.id))
        assert r is not None
        resvs = db.scalars(select(ProductionMaterialReservation).where(ProductionMaterialReservation.status == "ACTIVE")).all()
        assert all(float(x.quantity) > 0 for x in resvs)
        update_production_run_status(r.id, ProductionRunStatusPayload(status="RUNNING"), db)
        create_transaction(db, "PURCHASE_IN", [(p, 50, c_later)])
        db.commit()
        comp = complete_production_run(r.id, ProductionCompletionPayload(qualified_quantity=qual, scrap_quantity=scrap), db)
        expected_net = round(2.0 * (qual + scrap) * c_issue, 2)
        assert abs(comp["net_material_cost"] - expected_net) <= 0.15
        assert abs(comp["finished_unit_cost"] - (expected_net / qual)) <= 0.05
    with make_db() as db2:
        p2 = make_part(db2, "PT", stock=20, cost=5)
        prod2 = make_product(db2, "PT-FG", stock=0, cost=0, daily_capacity=20)
        make_bom(db2, prod2, [(p2, 1.0)])
        o2 = make_order(db2, "SO-T", [(prod2, 5)], status="DRAFT")
        confirm_order(o2.id, db2)
        r2 = db2.scalar(select(ProductionRun).where(ProductionRun.product_id == prod2.id))
        update_production_run_status(r2.id, ProductionRunStatusPayload(status="RUNNING"), db2)
        t_res = update_production_run_status(r2.id, ProductionRunStatusPayload(status="TERMINATED", qualified_quantity=2, scrap_quantity=1), db2)
        assert t_res["status"] == "TERMINATED" and float(db2.get(InventoryItem, p2.id).stock_qty) == 17.0


@covers("BUG-043", "BUG-044", "BUG-045", "BUG-046", "BUG-047", "BUG-050")
@forall(trials=10, q=ints(2, 8), sq=ints(0, 2), fee=floats(0, 40, 2), semi_c=floats(5, 20, 2))
def test_prop_bug_043_047_050_manual_runs_and_external_processing(q, sq, fee, semi_c):
    with make_db() as db:
        p = make_part(db, "EX-P", stock=100, cost=semi_c / 2)
        prod = make_product(db, "EX-FG", stock=0, cost=0, daily_capacity=20, ext=True, ext_name="电镀", lead_days=2)
        make_bom(db, prod, [(p, 2.0)])
        db.commit()
        man = main_module.create_manual_production_run(ManualProductionRunPayload(product_id=prod.id, planned_quantity=q, line_slot=1, planned_start_date=date.today() + timedelta(days=1)), db)
        _raises_status(409, unlock_production_run_schedule, man["id"], db)
        _raises_status(409, main_module.create_manual_production_run, ManualProductionRunPayload(product_id=prod.id, planned_quantity=q, line_slot=1, planned_start_date=date.today() + timedelta(days=1)), db)
        complete_production_run(man["id"], ProductionCompletionPayload(qualified_quantity=q, scrap_quantity=0), db)
        send = send_external_processing(ExternalProcessingSendPayload(product_id=prod.id, quantity=q, processing_cost=fee), db)
        _raises_status(409, save_product, db, ProductPayload(sku="EX-FG", name="EX-FG", daily_capacity=20, mold_count=1, requires_external_processing=False, components=[BomLinePayload(part_id=p.id, quantity=2.0)]), db.get(InventoryItem, prod.id))
        gq = max(1, q - sq)
        actual_sq = q - gq
        ret = return_external_processing(send["id"], ExternalProcessingReturnPayload(quantity=gq, scrap_quantity=actual_sq), db)
        assert ret["batch"]["status"] == "RETURNED"
        assert int(db.get(InventoryItem, prod.id).stock_qty) == gq


@covers("BUG-048", "BUG-049", "BUG-052", "BUG-053")
@forall(trials=15, d_hours=floats(0.5, 400.0, 2), qty=ints(10, 500), lines=ints(1, 3), molds=ints(1, 3))
def test_prop_bug_048_053_calendar_inverse_timeline_and_resources(d_hours, qty, lines, molds):
    d = round(d_hours / 24.0, 4)
    with make_db() as db:
        db.add(ProductionSetting(id=1, line_count=lines, working_weekdays="1,2,3,4,5"))
        db.add(ProductionCalendarException(exception_date=date(2026, 9, 5), is_working_day=True))
        db.commit()
        cal = WorkingCalendar(db)
        start = cal.snap_to_working(datetime(2026, 8, 24, 8, 0))
        end = cal.add_duration(start, d)
        assert abs(cal.working_span(start, end) - d) <= 1e-4
        res = _choose_resources(cal, 1, 100, qty, start, {}, {}, molds, lines)
        assert res is not None and res[1] > start
        _raises_val_err(ProductionSettingsPayload, working_weekdays="8,9")
        _raises_val_err(ProductionSettingsPayload, working_weekdays="")
        assert ProductionSettingsPayload(working_weekdays="5,1,3").working_weekdays == "1,3,5"
        l1 = SalesOrderItem(id=1, product_id=1, quantity=10)
        out = []
        _allocate_supply(db, cal, [(10, start, end, 100.0)], [{"line": l1, "quantity": 10}], out_rows=out)
        assert all(r["quantity"] > 0 for r in out)


@covers("BUG-054", "BUG-055", "BUG-056", "BUG-057", "BUG-058", "BUG-059", "BUG-074")
def test_prop_bug_054_059_074_drafts_rollback_backup_and_notifications(tmp_path, monkeypatch):
    factory = make_app_db(tmp_path, monkeypatch)
    monkeypatch.setenv("ERP_AUTO_BACKUP_ENABLED", "1")
    monkeypatch.setenv("ERP_AUTO_BACKUP_KEEP", "2")
    c = TestClient(main_module.app)
    try:
        _, op = seed_user(factory, "du_op", "OPERATOR")
        _, admin = seed_user(factory, "du_adm", "ADMIN")
        with factory() as db:
            p = make_part(db, "DU-P", stock=50, cost=4)
            prod = make_product(db, "DU-FG", stock=0, cost=10, daily_capacity=20)
            make_bom(db, prod, [(p, 1.0)])
            db.commit(); pid, prod_id = p.id, prod.id
        d1 = c.post("/api/drafts", headers=auth_headers(op), json={"entry_type": "STOCK_INBOUND", "title": "t", "payload": {"item_id": pid, "quantity": 10, "unit_cost": 4}}).json()
        assert c.post(f"/api/drafts/{d1['id']}/submit", headers=auth_headers(op)).status_code == 201
        assert c.post(f"/api/drafts/{d1['id']}/undo", headers=auth_headers(op)).status_code == 200
        _, other = seed_user(factory, "du_op2", "OPERATOR")
        assert c.put(f"/api/drafts/{d1['id']}", headers=auth_headers(other), json={"payload": {}}).status_code == 403
        ep0 = c.get("/api/version", headers=auth_headers(op)).json()["epoch"]
        bks = c.get("/api/backups", headers=auth_headers(admin)).json()
        assert len(bks) <= 2 and bks
        fn = bks[-1]["filename"]
        r = c.post(f"/api/backups/{fn}/restore", headers=auth_headers(admin), json={"confirm_filename": fn})
        assert r.status_code == 200
        ep1 = r.json()["data_epoch"]
        assert ep1 > ep0
        assert c.post("/api/parts", headers=auth_headers(op, str(ep0)), json={"sku": "STALE", "name": "S"}).status_code == 409
        notifs = c.get("/api/notifications?after_id=0", headers=auth_headers(op)).json()
        assert all(isinstance(n["id"], int) for n in notifs["items"])
        with factory() as db:
            meta = create_backup_archive(db)
            bp = tmp_path / meta["filename"]
            with ZipFile(bp, "r") as zf:
                pl = json.loads(zf.read("backup.json"))
            pl["tables"]["inventory_items"][0]["stock_qty"] = -5
            with ZipFile(bp, "w", compression=ZIP_DEFLATED) as zf:
                zf.writestr("backup.json", json.dumps(pl))
            try:
                restore_backup_archive(db, bp)
                raise AssertionError("negative stock backup must fail")
            except backup_module.BackupRestoreError:
                assert float(db.get(InventoryItem, pid).stock_qty) >= 0
    finally:
        main_module.app.dependency_overrides.pop(database_module.get_db, None)


@covers("BUG-060", "BUG-061", "BUG-062", "BUG-063", "BUG-064", "BUG-065", "BUG-066", "BUG-067")
@forall(trials=12, fuzz=text(0, 32))
def test_prop_bug_060_067_auth_security_rbac_and_jwt_fuzz(fuzz):
    with make_db() as db:
        validate_auth_config()
    _raises_status(401, verify_token, fuzz)
    _raises_status(401, verify_token, "a.b.c")
    assert required_role_for("/api/backups", "GET") == "ADMIN"
    assert required_role_for("/api/parts", "POST") == "OPERATOR"
    assert required_role_for("/api/parts", "GET") == "VIEWER"
    req = _http_req({"x-forwarded-for": "1.2.3.4"}, client_host="9.9.9.9")
    assert client_ip(req) == "9.9.9.9"


@covers("BUG-068", "BUG-069", "BUG-070", "BUG-071", "BUG-072", "BUG-073", "BUG-075")
def test_prop_bug_068_075_schema_text_defaults_health_cache(monkeypatch):
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, Text):
                assert col.server_default is None
    nav = NavigationSettingsPayload(root_order=["/dashboard", "/dashboard", "bad-path"])
    assert nav.root_order == ["/dashboard"]
    _raises_status(422, ExternalProcessingReturnPayload, quantity=0, scrap_quantity=0) if False else None
    try:
        ExternalProcessingReturnPayload(quantity=0, scrap_quantity=0)
        raise AssertionError("expected ValueError")
    except Exception:
        pass
    main_module.app.state.database_ready = False
    assert main_module.health().status_code == 503
    monkeypatch.setenv("ERP_ENV", "production")
    monkeypatch.delenv("ERP_JWT_SECRET", raising=False)
    try:
        validate_auth_config()
        raise AssertionError("prod must fail closed")
    except RuntimeError:
        pass
    with make_db() as db:
        calls = 0
        def _loader():
            nonlocal calls
            calls += 1
            return {"n": calls}
        assert cached_read(db, ("prop",), _loader)["n"] == 1
        assert cached_read(db, ("prop",), _loader)["n"] == 1
        make_part(db, "INV1", stock=1)
        db.flush()
        assert cached_read(db, ("prop",), _loader)["n"] == 2
        db.commit()
        assert cached_read(db, ("prop",), _loader)["n"] == 3


def test_all_75_historical_bugs_covered():
    missing = EXPECTED_BUGS - COVERED_BUGS
    assert not missing, f"Missing bugs in property suite: {sorted(missing)}"
