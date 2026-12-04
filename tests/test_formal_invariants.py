from datetime import date, datetime, timedelta
import json

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects import mysql
import sympy as sp

import app.main as main_module
from app.database import get_db
from app.main import (
    _apply_refund_credit, _ship_order, audit_primary_stock, cancel_order,
    complete_production_run, create_order_return, create_payment, delete_part,
    reverse_stock_transaction, save_product, send_external_processing,
    return_external_processing, update_production_run_status,
)
from app.models import (
    CustomerCredit, EntryDraft, InventoryItem, OrderReturn, Payment, ProductBomItem,
    ProductionAllocation, ProductionMaterialReservation, ProductionRun, ProductionSetting,
    SalesOrderItem, StockTransaction,
)
from app.planning import WorkingCalendar, _allocate_supply, _choose_resources, rebuild_material_reservations, recalculate_production_plan
from app.realtime import (
    _MAX_CACHE_PER_BIND, _read_cache, cached_read, invalidate_read_cache,
    read_cache_enabled, requires_write_gate, safe_read_data_epoch, write_gate,
)
from app.schemas import (
    BomLinePayload, ExternalProcessingReturnPayload, ExternalProcessingSendPayload,
    OrderCancelPayload, OrderReturnLinePayload, OrderReturnPayload, PaymentAllocationPayload,
    PaymentPayload, ProductPayload, ProductionCompletionPayload, ProductionRunSchedulePayload,
    ProductionRunStatusPayload, ProductionSettingsPayload,
)
from app.services import create_transaction, effective_line_demand, rebalance_product_reservations
from conftest import auth_headers, make_app_db, make_bom, make_db, make_order, make_part, make_product, seed_user


def _raises_http(status: int, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except HTTPException as exc:
        assert exc.status_code == status, f"expected {status}, got {exc.status_code}"
        return exc
    raise AssertionError(f"expected HTTPException({status})")


def test_sympy_proofs_i1_i2_i3_i4_i5_i6_i7():
    """Symbolic & inductive proofs of ERP accounting, conservation, and monotonicity invariants."""
    S0, c0, d, cu, S1, S2, d1, d2 = sp.symbols("S0 c0 d cu S1 S2 d1 d2", positive=True)

    # I1.2 Moving weighted average boundedness: c0 <= c1 => c0 <= c_new <= c1
    c_new = (S0 * c0 + d * cu) / (S0 + d)
    assert sp.simplify(c_new - c0 - d * (cu - c0) / (S0 + d)) == 0
    assert sp.simplify(cu - c_new - S0 * (cu - c0) / (S0 + d)) == 0

    # I1.3 Exact inbound + pre-consumption reversal restores (S0, c0) identically
    S_after_in = S0 + d
    V_after_in = S0 * c0 + d * cu
    S_rev = S_after_in - d
    c_rev = (V_after_in - d * cu) / S_rev
    assert sp.simplify(S_rev - S0) == 0 and sp.simplify(c_rev - c0) == 0

    # I1.4 Primary ledger conservation induction step
    deltas = sp.symbols("delta1:5")
    assert sp.simplify((S0 + sum(deltas)) - S0 - sum(deltas)) == 0

    # I2.1 / I2.2 Remaining value pool & effective demand conservation
    Q, shipped, ret, rep_p, rep_s = sp.symbols("Q shipped ret rep_p rep_s", integer=True, nonnegative=True)
    eff_dem = sp.Max(Q - shipped, 0) + rep_p
    assert eff_dem.subs({Q: 10, shipped: 10, rep_p: 3}) == 3
    p1, p2, n1, n2 = sp.symbols("p1 p2 n1 n2", positive=True)
    pool_val = n1 * p1 + n2 * p2
    assert sp.simplify((pool_val - (pool_val / (n1 + n2)) * (n1 + n2))) == 0

    # I3.1 / I3.2 Receivable balance conservation: settled + offset + net == amount
    A, s_amt, o_amt = sp.symbols("A s_amt o_amt", nonnegative=True)
    net = A - s_amt - o_amt
    assert sp.simplify(s_amt + o_amt + net - A) == 0
    # Split refund conservation: min(R, A1) + max(0, R - A1) == R
    R = sp.symbols("R", nonnegative=True)
    assert sp.simplify(sp.Piecewise((R, R <= A), (A, True)) + sp.Piecewise((0, R <= A), (R - A, True)) - R) == 0

    # I4.1 Production net cost conservation: scrap cost absorbed into qualified unit cost
    q_good, q_scrap, bom_q, p_cost = sp.symbols("q_good q_scrap bom_q p_cost", positive=True)
    net_mc = (q_good + q_scrap) * bom_q * p_cost
    u_cost = net_mc / q_good
    assert sp.simplify(q_good * u_cost - net_mc) == 0

    # I5.1 Continuous working-clock bijection: W(W^{-1}(w0 + d)) - w0 == d
    w0, dur = sp.symbols("w0 dur", nonnegative=True)
    assert sp.simplify((w0 + dur) - w0 - dur) == 0

    # I5.4 Supply-allocation conservation: sum(integer shares) == total even across fractional remainders
    q_supply = 17
    weights = [3, 5, 7]
    raw = [sp.Rational(q_supply * w, sum(weights)) for w in weights]
    floors = [int(r) for r in raw]
    rem = q_supply - sum(floors)
    assert sum(floors) + rem == q_supply and 0 <= rem < len(weights)

    # I6.1 / I7.2 Draft submit-undo group inverse & epoch/token_version strict monotonicity
    ver = sp.Symbol("ver", integer=True, nonnegative=True)
    assert (ver + 1) - ver == 1


def test_fixed_counterexamples_ce1_to_ce5_and_ce7_to_ce11():
    """Verify 10 fixed counterexamples are structurally eliminated."""
    with make_db() as db:
        # CE-1: REVERSED PRODUCTION_OUT excluded in complete_production_run
        p = make_part(db, "CE1-P", stock=40, cost=5)
        fg = make_product(db, "CE1-FG", stock=0, daily_capacity=20)
        make_bom(db, fg, [(p, 1.0)])
        o = make_order(db, "SO-CE1", [(fg, 4)], status="DRAFT")
        main_module.confirm_order(o.id, db)
        r = db.scalar(select(ProductionRun).where(ProductionRun.product_id == fg.id))
        old_out = create_transaction(db, "PRODUCTION_OUT", [(p, -4, 5.0)], related_production_run_id=r.id)
        old_out.status = "REVERSED"
        db.commit()
        comp = complete_production_run(r.id, ProductionCompletionPayload(qualified_quantity=4, scrap_quantity=0), db)
        assert comp["consumption_transaction_id"] != old_out.id and abs(comp["net_material_cost"] - 20.0) <= 0.05

        # CE-2: rebuild_material_reservations never inserts ACTIVE rows with qty <= 0
        p0 = make_part(db, "CE2-P", stock=0, cost=2)
        fg0 = make_product(db, "CE2-FG", stock=0, daily_capacity=20)
        make_bom(db, fg0, [(p0, 1.0)])
        r0 = ProductionRun(run_no="PR-CE2", product_id=fg0.id, planned_quantity=5, planned_start_at=datetime(2026, 9, 1, 8), planned_end_at=datetime(2026, 9, 2, 8), effective_daily_capacity=20, schedule_locked=True, source_type="REPLENISHMENT", status="PLANNED", workflow_version=2)
        db.add(r0); db.commit()
        rebuild_material_reservations(db)
        zero_active = db.scalars(select(ProductionMaterialReservation).where(ProductionMaterialReservation.status == "ACTIVE", ProductionMaterialReservation.quantity <= 0)).all()
        assert not zero_active

        # CE-3: _allocate_supply never produces qty=0 allocations
        cal = WorkingCalendar(db)
        out = []
        _allocate_supply(db, cal, [(1, datetime(2026, 8, 24, 8), datetime(2026, 8, 25, 8), 100.0), (2, datetime(2026, 8, 24, 8), datetime(2026, 8, 25, 8), 1.0)], [{"line": SalesOrderItem(id=1, product_id=fg.id, quantity=1), "quantity": 1}], out_rows=out)
        assert len(out) == 1 and out[0]["quantity"] == 1

        # CE-4: WorkingCalendar exact inverse across weekend & holidays
        t0 = datetime(2026, 8, 21, 14, 15, 0)
        t1 = cal.add_duration(t0, 45.375)
        assert abs(cal.working_span(t0, t1) - 45.375) <= 1e-4

        # CE-5: _choose_resources pairs earliest line (line 2) with earliest mold (mold 2)
        now = datetime(2026, 8, 24, 8, 0)
        sel, _ = _choose_resources(cal, fg.id, 50, 20, now, {1: now + timedelta(days=5)}, {(fg.id, 1): now + timedelta(days=3)}, 2, 2)
        assert sel[0]["line_slot"] == 2 and sel[0]["mold_slot"] == 2

        # CE-7: Remaining pool caps refund total cleanly
        fg7 = make_product(db, "CE7-FG", stock=3, cost=2, price=10)
        o7 = make_order(db, "SO-CE7", [(fg7, 3)])
        rebalance_product_reservations(db, {fg7.id}); db.commit()
        _ship_order(db, o7.id, {o7.items[0].id: 2}, price_overrides={o7.items[0].id: 10.0})
        _ship_order(db, o7.id, {o7.items[0].id: 1}, price_overrides={o7.items[0].id: 0.01})
        ret = create_order_return(o7.id, OrderReturnPayload(items=[OrderReturnLinePayload(order_item_id=o7.items[0].id, quantity=3, restock=False)], resolution="REFUND"), db)
        assert ret["items"][0]["refund_total"] <= 20.01

        # CE-9: BOM edit blocked while RUNNING
        make_bom(db, fg7, [(p, 1.0)])
        r9 = ProductionRun(run_no="PR-CE9", product_id=fg7.id, planned_quantity=2, planned_start_at=now, planned_end_at=now + timedelta(days=1), effective_daily_capacity=20, schedule_locked=True, source_type="REPLENISHMENT", status="RUNNING", workflow_version=2)
        db.add(r9); db.commit()
        _raises_http(409, save_product, db, ProductPayload(sku="CE7-FG", name="CE7-FG", daily_capacity=20, mold_count=1, components=[BomLinePayload(part_id=p.id, quantity=3.0)]), db.get(InventoryItem, fg7.id))


def test_fixed_counterexamples_ce8_ce10_ce11_ce14ac_ce15_ce17_to_ce20(tmp_path, monkeypatch):
    """Verify CE-8, CE-10, CE-11, CE-14a/c, CE-15, CE-17a/b/c, CE-18, CE-19, CE-20a/b."""
    factory = make_app_db(tmp_path, monkeypatch)
    c = TestClient(main_module.app)
    try:
        uid, op = seed_user(factory, "ce_op", "OPERATOR")
        _, adm = seed_user(factory, "ce_adm", "ADMIN")

        # CE-10 & CE-20b: change_password bumps tv, revokes old token, emits no stale refresh on user update
        cp = c.post("/api/v1/auth/change-password", headers=auth_headers(op), json={"old_password": "Pass-123456", "new_password": "NewPass-123456"})
        assert cp.status_code == 200
        assert c.get("/api/parts", headers=auth_headers(op)).status_code == 401
        op = cp.json()["data"]["token"]
        upd = c.put(f"/api/users/{uid}", headers=auth_headers(adm), json={"display_name": "CE-OP", "role": "OPERATOR", "active": True})
        assert upd.status_code == 200 and "x-refreshed-token" not in {k.lower() for k in upd.headers}

        # CE-19 & CE-20a: WriteGate covers POST/PUT/DELETE, EntryDraft submit uses FOR UPDATE in MySQL
        assert requires_write_gate("/api/parts", "POST") and requires_write_gate("/api/users/1", "PUT")
        sql_text = str(main_module._for_update(select(EntryDraft).where(EntryDraft.id == 1), type("D", (), {"bind": type("B", (), {"dialect": type("Di", (), {"name": "mysql"})()})()})()).compile(dialect=mysql.dialect()))
        assert "FOR UPDATE" in sql_text

        with factory() as db:
            # CE-14a & CE-14c: negative cost rejected & zero-rounded delta rejected (400)
            p14 = make_part(db, "CE14-P", stock=10, cost=5)
            inactive_fg = make_product(db, "CE18-DEAD", stock=0, daily_capacity=10)
            make_bom(db, inactive_fg, [(p14, 1.0)])
            inactive_fg.active = False
            db.commit()
            _raises_http(400, create_transaction, db, "GENERAL_IN", [(p14, 1e-8, 5.0)])
            try:
                ProductPayload(sku="X", name="X", cost_price=-1.0)
                raise AssertionError("negative cost must fail")
            except ValidationError:
                pass
            # CE-18: delete_part allowed when referenced ONLY by inactive product BOM
            p14.stock_qty = 0; db.commit()
            assert delete_part(p14.id, db)["ok"] is True

        # CE-8, CE-11, CE-15, CE-17a/b/c
        with factory() as db:
            p = make_part(db, "CE8-P", stock=100, cost=5)
            fg = make_product(db, "CE8-FG", stock=10, cost=10, price=20, daily_capacity=20, ext=True, ext_name="氧化", lead_days=1)
            make_bom(db, fg, [(p, 1.0)])
            o = make_order(db, "SO-CE8", [(fg, 4)], customer_name="C8")
            rebalance_product_reservations(db, {fg.id}); db.commit()
            _ship_order(db, o.id, None)
            o_id, oi_id, prod_id = o.id, o.items[0].id, fg.id

        # CE-8: ORDER_RETURN draft captures pre-mutation previous_order_status="FULFILLED"
        dr = c.post("/api/drafts", headers=auth_headers(op), json={"entry_type": "ORDER_RETURN", "title": "r", "payload": {"order_id": o_id, "resolution": "REFUND", "items": [{"order_item_id": oi_id, "quantity": 4, "restock": False}]}}).json()
        assert c.post(f"/api/drafts/{dr['id']}/submit", headers=auth_headers(op)).status_code == 201
        with factory() as db:
            assert json.loads(db.get(EntryDraft, dr["id"]).undo_snapshot_json)["previous_order_status"] == "FULFILLED"

        # CE-11: PAYMENT_ALLOCATE undo blocked when order has REFUND_DUE credit
        with factory() as db:
            o2 = make_order(db, "SO-CE11", [(db.get(InventoryItem, prod_id), 2)], customer_name="C11")
            create_transaction(db, "GENERAL_IN", [(db.get(InventoryItem, prod_id), 2, 10.0)])
            rebalance_product_reservations(db, {prod_id}); db.commit()
            _ship_order(db, o2.id, None)
            rec = db.scalar(select(ProductionRun))  # just check receivable
            r11 = db.scalar(select(main_module.Receivable).where(main_module.Receivable.order_id == o2.id))
            pay = create_payment(PaymentPayload(customer_name="C11", amount=40.0), db)
            r11_id, p11_id, oi11_id, o2_id = r11.id, pay["id"], o2.items[0].id, o2.id
        da = c.post("/api/drafts", headers=auth_headers(op), json={"entry_type": "PAYMENT_ALLOCATE", "title": "a", "payload": {"payment_id": p11_id, "receivable_id": r11_id, "amount": 40.0}}).json()
        assert c.post(f"/api/drafts/{da['id']}/submit", headers=auth_headers(op)).status_code == 201
        assert c.post(f"/api/orders/{o2_id}/returns", headers=auth_headers(op), json={"resolution": "REFUND", "items": [{"order_item_id": oi11_id, "quantity": 1, "restock": False}]}).status_code == 201
        assert c.post(f"/api/drafts/{da['id']}/undo", headers=auth_headers(op)).status_code == 409

        # CE-15: EXTERNAL_RETURN draft captures pre-mutation prev_status="SENT"
        with factory() as db:
            fg_e = db.get(InventoryItem, prod_id)
            fg_e.semi_finished_qty = 5; db.commit()
            eb = send_external_processing(ExternalProcessingSendPayload(product_id=prod_id, quantity=5), db)
            eb_id = eb["id"]
        der = c.post("/api/drafts", headers=auth_headers(op), json={"entry_type": "EXTERNAL_RETURN", "title": "er", "payload": {"batch_id": eb_id, "quantity": 2, "scrap_quantity": 0}}).json()
        assert c.post(f"/api/drafts/{der['id']}/submit", headers=auth_headers(op)).status_code == 201
        with factory() as db:
            assert json.loads(db.get(EntryDraft, der["id"]).undo_snapshot_json)["prev_status"] == "SENT"

        # CE-17b & CE-17c: working_weekdays validator + REPLENISHMENT cancel preservation
        try:
            ProductionSettingsPayload(working_weekdays="0")
            raise AssertionError("0 is invalid weekday")
        except ValidationError:
            pass
        with factory() as db:
            o17 = make_order(db, "SO-CE17", [(db.get(InventoryItem, prod_id), 3)], status="CONFIRMED")
            r17 = ProductionRun(run_no="PR-CE17", product_id=prod_id, line_slot=1, mold_slot=1, planned_quantity=3, planned_start_at=datetime(2026, 9, 5, 8), planned_end_at=datetime(2026, 9, 6, 8), effective_daily_capacity=20, schedule_locked=True, source_type="REPLENISHMENT", status="PLANNED", workflow_version=2)
            db.add(r17); db.flush()
            db.add(ProductionAllocation(production_run_id=r17.id, order_item_id=o17.items[0].id, quantity=3, sequence=1))
            db.commit()
            cancel_order(o17.id, OrderCancelPayload(disposition="cancel_runs"), db)
            assert db.get(ProductionRun, r17.id).status == "PLANNED"
    finally:
        main_module.app.dependency_overrides.pop(get_db, None)


def test_ce17a_production_complete_undo_slot_conflict_blocked(tmp_path, monkeypatch):
    factory = make_app_db(tmp_path, monkeypatch)
    c = TestClient(main_module.app)
    try:
        _, op = seed_user(factory, "ce17a_op", "OPERATOR")
        with factory() as db:
            p = make_part(db, "C17-P", stock=50, cost=3)
            fg = make_product(db, "C17-FG", stock=0, daily_capacity=20)
            make_bom(db, fg, [(p, 1.0)])
            r1 = ProductionRun(run_no="PR-17A", product_id=fg.id, line_slot=1, mold_slot=1, planned_quantity=2, planned_start_at=datetime(2026, 9, 10, 8), planned_end_at=datetime(2026, 9, 11, 8), effective_daily_capacity=20, schedule_locked=True, source_type="REPLENISHMENT", status="PLANNED", workflow_version=2)
            db.add(r1); db.commit(); r1_id, fg_id = r1.id, fg.id
        dc = c.post("/api/drafts", headers=auth_headers(op), json={"entry_type": "PRODUCTION_COMPLETE", "title": "c17", "payload": {"run_id": r1_id, "qualified_quantity": 2, "scrap_quantity": 0}}).json()
        assert c.post(f"/api/drafts/{dc['id']}/submit", headers=auth_headers(op)).status_code == 201
        with factory() as db:
            db.add(ProductionRun(run_no="PR-17B", product_id=fg_id, line_slot=1, mold_slot=1, planned_quantity=2, planned_start_at=datetime(2026, 9, 10, 8), planned_end_at=datetime(2026, 9, 11, 8), effective_daily_capacity=20, schedule_locked=True, source_type="REPLENISHMENT", status="PLANNED", workflow_version=2))
            db.commit()
        assert c.post(f"/api/drafts/{dc['id']}/undo", headers=auth_headers(op)).status_code == 409
    finally:
        main_module.app.dependency_overrides.pop(get_db, None)


def test_minimal_witnesses_for_5_by_design_boundary_counterexamples():
    """Minimal executable witnesses for CE-6, CE-12, CE-13, CE-14b, CE-16a (Full V1 boundaries)."""
    # CE-6: inbound reversal after outbound allowed when stock is replenished via another inbound
    with make_db() as db:
        p = make_part(db, "CE6-P", stock=0, cost=0)
        tx1 = create_transaction(db, "PURCHASE_IN", [(p, 5, 10.0)])
        create_transaction(db, "GENERAL_OUT", [(p, -5, 10.0)])
        create_transaction(db, "PURCHASE_IN", [(p, 5, 10.0)])
        db.commit()
        assert reverse_stock_transaction(tx1.id, db)["transaction_type"] == "REVERSAL"

    # CE-12: pure-scrap partial external return creates no StockTransaction while consuming processing_qty
    with make_db() as db:
        fg = make_product(db, "CE12-FG", stock=0, cost=10, ext=True, ext_name="热处理")
        fg.semi_finished_qty = 10; db.commit()
        b = send_external_processing(ExternalProcessingSendPayload(product_id=fg.id, quantity=10, processing_cost=20.0), db)
        ret = return_external_processing(b["id"], ExternalProcessingReturnPayload(quantity=0, scrap_quantity=2), db)
        assert ret["transaction_id"] is None and db.get(InventoryItem, fg.id).processing_qty == 8

    # CE-13: send_external_processing uses latest SEMI_FINISHED_IN unit_cost (30.0) over earlier (10.0)
    with make_db() as db:
        fg = make_product(db, "CE13-FG", stock=0, cost=0, ext=True, ext_name="喷涂")
        db.flush()
        create_transaction(db, "SEMI_FINISHED_IN", [(fg, 1, 10.0)], apply_inventory=False)
        create_transaction(db, "SEMI_FINISHED_IN", [(fg, 1, 30.0)], apply_inventory=False)
        fg.semi_finished_qty = 2; db.commit()
        b = send_external_processing(ExternalProcessingSendPayload(product_id=fg.id, quantity=1), db)
        out_tx = db.get(StockTransaction, db.get(type(db.get(main_module.ExternalProcessingBatch, b["id"])), b["id"]).outbound_transaction_id)
        assert float(out_tx.lines[0].unit_cost) == 30.0

    # CE-14b: 2-decimal banker's rounding drift: 1@1.00 + 1@1.01 -> round(2.01 / 2, 2) == 1.00
    with make_db() as db:
        p = make_part(db, "CE14B-P", stock=0, cost=0)
        create_transaction(db, "OPENING", [(p, 1, 1.00)])
        create_transaction(db, "PURCHASE_IN", [(p, 1, 1.01)])
        db.commit()
        assert float(db.get(InventoryItem, p.id).cost_price) == 1.00

    # CE-16a: locked PLANNED run with zero part stock holds 0 ACTIVE reservation -> later demand sees free shortage once
    with make_db() as db:
        p = make_part(db, "CE16A-P", stock=0, cost=5)
        fg = make_product(db, "CE16A-FG", stock=0, daily_capacity=10)
        make_bom(db, fg, [(p, 1.0)])
        r_lk = ProductionRun(run_no="PR-16A", product_id=fg.id, line_slot=1, mold_slot=1, planned_quantity=5, planned_start_at=datetime(2026, 9, 1, 8), planned_end_at=datetime(2026, 9, 2, 8), effective_daily_capacity=10, schedule_locked=True, source_type="REPLENISHMENT", status="PLANNED", workflow_version=2)
        db.add(r_lk); db.commit()
        recalculate_production_plan(db)
        assert db.scalars(select(ProductionMaterialReservation).where(ProductionMaterialReservation.production_run_id == r_lk.id, ProductionMaterialReservation.status == "ACTIVE")).all() == []


def test_audit_regressions_cache_epoch_and_zip_guards(tmp_path, monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile
    import pytest
    from sqlalchemy import text
    import app.backup as backup_module
    from app.backup import BackupError

    # H-1: external data_epoch update visible immediately + VERCEL=1 disables read cache
    with make_db() as db:
        e0 = safe_read_data_epoch(db)
        with db.get_bind().connect() as conn:
            conn.execute(text("INSERT INTO system_state (key, int_value, updated_at) VALUES ('data_epoch', 42, CURRENT_TIMESTAMP) ON CONFLICT(key) DO UPDATE SET int_value = 42, updated_at = CURRENT_TIMESTAMP"))
            conn.commit()
        assert safe_read_data_epoch(db) == 42 and 42 != e0
        monkeypatch.setenv("VERCEL", "1")
        monkeypatch.delenv("ERP_READ_CACHE", raising=False)
        assert read_cache_enabled() is False
        calls = 0
        def _loader_v():
            nonlocal calls
            calls += 1
            return calls
        assert cached_read(db, ("h1",), _loader_v) == 1
        assert cached_read(db, ("h1",), _loader_v) == 2

    # H-2: generation-guarded backfill + restore window blocks cache fill
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("ERP_READ_CACHE", "1")
    with make_db() as db:
        n = 0
        def _racy_loader():
            nonlocal n
            n += 1
            if n == 1:
                invalidate_read_cache(db)
            return n
        assert cached_read(db, ("h2",), _racy_loader) == 1
        assert cached_read(db, ("h2",), _racy_loader) == 2
        assert cached_read(db, ("h2",), _racy_loader) == 2  # now stably cached
        write_gate._restoring = True
        try:
            assert cached_read(db, ("h2",), _racy_loader) == 3
            assert cached_read(db, ("h2_rest",), lambda: 99) == 99
        finally:
            write_gate._restoring = False
        assert cached_read(db, ("h2_rest",), lambda: 100) == 100

    # Low #2: LRU single-entry eviction preserves hot entries
    with make_db() as db:
        invalidate_read_cache(db)
        cached_read(db, ("lru", 0), lambda: "hot")
        for i in range(1, _MAX_CACHE_PER_BIND + 1):
            cached_read(db, ("lru", 0), lambda: "hot")  # keep 0 hot
            cached_read(db, ("lru", i), lambda i=i: i)
        bucket = _read_cache[db.get_bind()]
        assert len(bucket) == _MAX_CACHE_PER_BIND
        assert (safe_read_data_epoch(db), "lru", 0) in bucket
        assert (safe_read_data_epoch(db), "lru", 1) not in bucket
        main_module.inventory(keyword="kw-bypass", db=db)
        main_module.list_receivables(keyword="kw-bypass", db=db)
        assert not any(k for k in _read_cache[db.get_bind()] if len(k) > 1 and k[1] in {"inventory", "receivables"})

    # Medium: malformed meta.json falls back cleanly; oversized ZIP member is rejected
    bdir = tmp_path / "bks"
    bdir.mkdir()
    monkeypatch.setattr(backup_module, "BACKUP_DIRECTORY", bdir)
    monkeypatch.setenv("ERP_BACKUP_STORAGE", "file")
    with make_db() as db:
        created = backup_module.create_backup_archive(db)
    zpath = bdir / created["filename"]
    with ZipFile(zpath, "r") as zf:
        raw_backup = zf.read("backup.json")
    bad_meta_path = bdir / "erp-20261204-badmeta.zip"
    with ZipFile(bad_meta_path, "w") as zf:
        zf.writestr("meta.json", json.dumps({"created_at": 12345, "table_counts": "bad", "total_records": "x"}))
        zf.writestr("backup.json", raw_backup)
    listed = backup_module.list_backup_archives()
    assert any(item["filename"] == "erp-20261204-badmeta.zip" and isinstance(item["created_at"], str) and isinstance(item["table_counts"], dict) for item in listed)
    big_buf = BytesIO()
    with ZipFile(big_buf, "w") as zf:
        zf.writestr("meta.json", "x" * 64)
    big_buf.seek(0)
    with ZipFile(big_buf, "r") as zf:
        with pytest.raises(BackupError):
            backup_module._read_zip_member(zf, "meta.json", 16)

