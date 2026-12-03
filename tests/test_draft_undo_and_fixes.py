"""验证高危安全/逻辑修复、节假日排期确认、外协损耗、到货入库及两层草稿提交/5分钟撤回机制。"""
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import app.backup as backup_module
import app.drafts as drafts_module
import app.main as main_module
from app.auth import create_access_token
from app.backup import create_backup_archive, restore_backup_archive
from app.database import Base, get_db
from app.models import (
    CustomerCredit,
    EntryDraft,
    ExternalProcessingBatch,
    InventoryItem,
    OperationLog,
    OrderReturn,
    Payment,
    PaymentAllocation,
    ProductBomItem,
    ProductionCalendarException,
    ProductionRun,
    ProductionSetting,
    PurchaseCommitment,
    Receivable,
    SalesOrder,
    SalesOrderItem,
    StockTransaction,
    User,
)
from app.planning import WorkingCalendar, recalculate_production_plan
from app.services import hash_password


client = TestClient(main_module.app)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    def override_get_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    main_module.app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(main_module, "SessionLocal", factory)
    monkeypatch.setattr(backup_module, "BACKUP_DIRECTORY", tmp_path)
    yield factory
    main_module.app.dependency_overrides.pop(get_db, None)


def add_user(factory, username: str, role: str, password: str = "Pass-123456", must_change: bool = False) -> tuple[int, str]:
    with factory() as session:
        user = User(
            username=username,
            password_hash=hash_password(password),
            display_name=username,
            role=role,
            active=True,
            must_change_password=must_change,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        token = create_access_token(user.id, user.username, user.role, user.display_name)
        return int(user.id), token


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def setup_part_and_product(factory, *, part_stock=100.0, product_stock=0, ext=False, lead_days=0):
    with factory() as session:
        if session.get(ProductionSetting, 1) is None:
            session.add(ProductionSetting(id=1, line_count=2, working_weekdays="1,2,3,4,5"))
        part = InventoryItem(
            sku="PART-T1",
            name="测试零件",
            kind="PART",
            unit="个",
            stock_qty=part_stock,
            cost_price=5.0,
        )
        product = InventoryItem(
            sku="PROD-T1",
            name="测试成品",
            kind="PRODUCT",
            unit="套",
            stock_qty=product_stock,
            cost_price=10.0,
            sale_price=20.0,
            daily_capacity=50,
            mold_count=1,
            requires_external_processing=ext,
            external_process_name="喷漆" if ext else "",
            default_external_lead_days=lead_days,
        )
        session.add_all([part, product])
        session.flush()
        session.add(ProductBomItem(product_id=product.id, part_id=part.id, quantity=2.0))
        session.commit()
        return int(part.id), int(product.id)


# ─────────────── 1. 安全与 RBAC 高危修复 ───────────────

def test_unauthenticated_post_does_not_write_operation_log_and_options_allowed(db):
    res = client.post("/api/parts", json={"sku": "HACK", "name": "HACK"})
    assert res.status_code == 401
    with db() as session:
        assert session.scalar(select(OperationLog)) is None

    opt = client.options("/api/orders")
    assert opt.status_code != 401


def test_calendar_exceptions_and_recalculate_require_admin(db):
    _, op_tok = add_user(db, "op_cal", "OPERATOR")
    _, admin_tok = add_user(db, "admin_cal", "ADMIN")

    assert client.post(
        "/api/system/calendar/exceptions",
        headers=auth(op_tok),
        json={"exception_date": "2026-12-25", "is_working_day": False, "note": "Holiday"},
    ).status_code == 403
    assert client.post("/api/production/plan/recalculate", headers=auth(op_tok)).status_code == 403

    created = client.post(
        "/api/system/calendar/exceptions",
        headers=auth(admin_tok),
        json={"exception_date": "2026-12-25", "is_working_day": False, "note": "Holiday"},
    )
    assert created.status_code == 201
    exc_id = created.json()["id"]
    assert client.delete(f"/api/system/calendar/exceptions/{exc_id}", headers=auth(op_tok)).status_code == 403
    assert client.delete(f"/api/system/calendar/exceptions/{exc_id}", headers=auth(admin_tok)).status_code == 200


def test_must_change_password_blocks_business_api_and_deactivated_user_cannot_change_password(db):
    uid, tok = add_user(db, "weak_admin", "ADMIN", password="12345678", must_change=True)
    assert client.get("/api/orders", headers=auth(tok)).status_code == 403
    assert client.get("/api/v1/users/me", headers=auth(tok)).status_code == 200

    # 停用后，即使改密路径在 PUBLIC_API_PATHS 中，也必须拒绝
    with db() as session:
        u = session.get(User, uid)
        u.active = False
        session.commit()
    res = client.post(
        "/api/v1/auth/change-password",
        headers=auth(tok),
        json={"old_password": "12345678", "new_password": "NewPass-123456"},
    )
    assert res.status_code == 401


def test_svg_logo_rejected_in_print_settings(db):
    _, admin_tok = add_user(db, "admin_svg", "ADMIN")
    res = client.put(
        "/api/system/print-settings",
        headers=auth(admin_tok),
        json={
            "paper_preset": "A4_LANDSCAPE",
            "width_mm": 210,
            "height_mm": 297,
            "header_mode": "both",
            "company_name": "TestCo",
            "logo": "data:image/svg+xml;base64,PHN2Zy8+",
        },
    )
    assert res.status_code == 400


# ─────────────── 2. 财务、排产、外协、盘点高危修复 ───────────────

def test_finance_order_no_subcent_and_settled_receivable_guard(db):
    _, op_tok = add_user(db, "fin_op", "OPERATOR")
    _, prod_id = setup_part_and_product(db, product_stock=10)

    order = client.post("/api/orders", headers=auth(op_tok), json={
        "customer_name": "张三公司",
        "items": [{"product_id": prod_id, "quantity": 5, "unit_price": 20}],
    }).json()
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth(op_tok))
    client.post(f"/api/orders/{order['id']}/ship-all", headers=auth(op_tok))

    recs = client.get("/api/finance/receivables", headers=auth(op_tok)).json()
    assert len(recs) == 1
    assert recs[0]["order_no"] == order["order_no"]
    rec_id = recs[0]["id"]

    # 小于 0.01 元的金额直接拒绝
    assert client.post(
        "/api/finance/payments",
        headers=auth(op_tok),
        json={"customer_name": "张三公司", "amount": 0.004, "payment_date": "2026-12-03"},
    ).status_code == 400

    pay = client.post(
        "/api/finance/payments",
        headers=auth(op_tok),
        json={"customer_name": "张三公司", "amount": 100, "payment_date": "2026-12-03"},
    ).json()
    assert client.post(
        f"/api/finance/payments/{pay['id']}/allocate",
        headers=auth(op_tok),
        json={"receivable_id": rec_id, "amount": 100},
    ).status_code == 201

    # 已结清的应收禁止再次核销
    pay2 = client.post(
        "/api/finance/payments",
        headers=auth(op_tok),
        json={"customer_name": "张三公司", "amount": 10, "payment_date": "2026-12-03"},
    ).json()
    assert client.post(
        f"/api/finance/payments/{pay2['id']}/allocate",
        headers=auth(op_tok),
        json={"receivable_id": rec_id, "amount": 10},
    ).status_code == 409


def test_working_span_fractional_manual_run_no_double_schedule_and_running_no_false_shortage(db):
    _, op_tok = add_user(db, "plan_op", "OPERATOR")
    _, prod_id = setup_part_and_product(db, part_stock=200.0, product_stock=0)

    with db() as session:
        cal = WorkingCalendar(session)
        # 周一 08:00 到周二 08:00 恰好是 1.0 天
        assert abs(cal.working_span(datetime(2026, 8, 17, 8, 0), datetime(2026, 8, 18, 8, 0)) - 1.0) < 1e-6

    order = client.post("/api/orders", headers=auth(op_tok), json={
        "customer_name": "排产客户",
        "items": [{"product_id": prod_id, "quantity": 100, "unit_price": 20}],
    }).json()
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth(op_tok))

    # 创建自主补库 80 件：总排产数量应保持 100 件（80 手动 + 20 自动），绝不翻倍成 200
    next_workday = date.today() + timedelta(days=1)
    while next_workday.weekday() >= 5:
        next_workday += timedelta(days=1)
    manual = client.post("/api/production/runs/manual", headers=auth(op_tok), json={
        "product_id": prod_id,
        "planned_quantity": 80,
        "line_slot": 2,
        "planned_start_date": next_workday.isoformat(),
    })
    assert manual.status_code == 201
    runs = client.get("/api/production/runs", headers=auth(op_tok)).json()
    planned_total = sum(r["planned_quantity"] for r in runs if r["status"] in {"PLANNED", "RUNNING"})
    assert planned_total == 100

    # 启动该 80 件批次为 RUNNING 后，已领掉 160 个零件，库存剩 40 个恰好满足剩余 20 件（需要 40 个），不应误报缺料
    manual_id = manual.json()["id"]
    assert client.put(
        f"/api/production/runs/{manual_id}/status",
        headers=auth(op_tok),
        json={"status": "RUNNING"},
    ).status_code == 200
    shortages = client.get("/api/purchase/requirements", headers=auth(op_tok)).json()
    assert shortages == []


def test_holiday_weekend_schedule_prompt_and_confirm_flow(db):
    _, op_tok = add_user(db, "sched_op", "OPERATOR")
    _, prod_id = setup_part_and_product(db, part_stock=200.0)
    order = client.post("/api/orders", headers=auth(op_tok), json={
        "customer_name": "周末排产客户",
        "items": [{"product_id": prod_id, "quantity": 50, "unit_price": 20}],
    }).json()
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth(op_tok))
    runs = client.get("/api/production/runs", headers=auth(op_tok)).json()
    run_id = runs[0]["id"]

    # 找一个未来的周六
    sat = date.today() + timedelta(days=1)
    while sat.weekday() != 5:
        sat += timedelta(days=1)
    sat_start = datetime.combine(sat, time(9, 0)).isoformat()

    conflict = client.put(
        f"/api/production/runs/{run_id}/schedule",
        headers=auth(op_tok),
        json={"line_slot": 1, "planned_start_at": sat_start, "check_non_working_days": True},
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "NON_WORKING_DAY_CONFLICT"

    # 确认保存（allow_non_working_days=True）应成功，且结束时间落在连续工时后
    saved = client.put(
        f"/api/production/runs/{run_id}/schedule",
        headers=auth(op_tok),
        json={
            "line_slot": 1,
            "planned_start_at": sat_start,
            "check_non_working_days": False,
            "allow_non_working_days": True,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["schedule_locked"] is True


def test_external_processing_send_recalculates_eta_and_return_scrap_absorbs_cost(db):
    _, op_tok = add_user(db, "ext_op", "OPERATOR")
    _, prod_id = setup_part_and_product(db, part_stock=100.0, ext=True, lead_days=3)

    order = client.post("/api/orders", headers=auth(op_tok), json={
        "customer_name": "外协客户",
        "items": [{"product_id": prod_id, "quantity": 10, "unit_price": 30}],
    }).json()
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth(op_tok))
    runs = client.get("/api/production/runs", headers=auth(op_tok)).json()
    # 完工入半成品
    comp = client.post(
        f"/api/production/runs/{runs[0]['id']}/complete",
        headers=auth(op_tok),
        json={"qualified_quantity": 10, "scrap_quantity": 0, "completion_date": date.today().isoformat()},
    )
    assert comp.status_code == 201

    # 送出外协应重算 ETA
    sent = client.post("/api/external-processing/send", headers=auth(op_tok), json={
        "product_id": prod_id,
        "quantity": 10,
        "supplier": "外协甲",
        "occurred_date": date.today().isoformat(),
        "lead_days": 4,
        "processing_cost": 20.0,
    })
    assert sent.status_code == 201
    batch_id = sent.json()["id"]
    refreshed_order = client.get(f"/api/orders/{order['id']}", headers=auth(op_tok)).json()
    assert refreshed_order["eta_reliable"] is True

    # 8 件合格 + 2 件报废损耗结案，processing_qty 应清零，成品单价吸收损耗与外协费
    ret = client.post(f"/api/external-processing/{batch_id}/return", headers=auth(op_tok), json={
        "quantity": 8,
        "scrap_quantity": 2,
        "occurred_date": date.today().isoformat(),
    })
    assert ret.status_code == 201
    assert ret.json()["batch"]["status"] == "RETURNED"
    assert ret.json()["batch"]["scrap_quantity"] == 2
    assert ret.json()["batch"]["remaining_quantity"] == 0
    with db() as session:
        prod = session.get(InventoryItem, prod_id)
        assert prod.processing_qty == 0
        assert prod.stock_qty == 8
        # 半成品成本 10/件 + 加工费 2/件 = 12/件 * 10 = 120 -> 8 件合格吸收为 15.0/件
        assert round(float(prod.cost_price), 2) == 15.0


def test_stocktake_rejects_fractional_product_and_purchase_arrival_receives_stock(db):
    _, op_tok = add_user(db, "inv_op", "OPERATOR")
    part_id, prod_id = setup_part_and_product(db, part_stock=10.0, product_stock=5)

    bad_stocktake = client.post("/api/stock/stocktake", headers=auth(op_tok), json={
        "items": [{"item_id": prod_id, "physical_count": 3.5}],
    })
    assert bad_stocktake.status_code == 422

    # 采购到货联动入库
    comm = client.post("/api/purchase/commitments", headers=auth(op_tok), json={
        "part_id": part_id,
        "quantity": 25,
        "expected_arrival_date": date.today().isoformat(),
        "supplier_text": "钢材厂",
    }).json()
    arr = client.put(
        f"/api/purchase/commitments/{comm['id']}/status",
        headers=auth(op_tok),
        json={"status": "ARRIVED", "receive_stock": True, "unit_cost": 6.0},
    )
    assert arr.status_code == 200
    with db() as session:
        part = session.get(InventoryItem, part_id)
        assert float(part.stock_qty) == 35.0


# ─────────────── 3. 两层提交（草稿->提交）+ 5 分钟本人撤回 ───────────────

def test_two_tier_draft_submit_and_5min_creator_undo_across_flows(db):
    uid1, tok1 = add_user(db, "creator1", "OPERATOR")
    _, tok2 = add_user(db, "other_op", "OPERATOR")
    part_id, prod_id = setup_part_and_product(db, part_stock=50.0, product_stock=10)

    # A. 快捷入库：保存草稿 -> 提交 -> 他人不能撤回 -> 本人 5 分钟内撤回回退至草稿并撤销库存
    d1 = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "STOCK_INBOUND",
        "title": "入库草稿",
        "payload": {"item_id": part_id, "quantity": 20, "unit_cost": 8.0, "notes": "测试"},
    })
    assert d1.status_code == 201
    draft_id = d1.json()["id"]
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 50.0

    sub = client.post(f"/api/drafts/{draft_id}/submit", headers=auth(tok1))
    assert sub.status_code == 201
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 70.0

    # 他人尝试撤回应被拒绝
    assert client.post(f"/api/drafts/{draft_id}/undo", headers=auth(tok2)).status_code == 403

    # 本人 5 分钟内撤回至草稿，库存恢复为 50.0
    undone = client.post(f"/api/drafts/{draft_id}/undo", headers=auth(tok1))
    assert undone.status_code == 200
    assert undone.json()["draft"]["status"] == "DRAFT"
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 50.0

    # 超过 5 分钟后撤回被拒绝
    client.post(f"/api/drafts/{draft_id}/submit", headers=auth(tok1))
    with db() as session:
        row = session.get(EntryDraft, draft_id)
        row.submitted_at = datetime.now() - timedelta(seconds=301)
        session.commit()
    assert client.post(f"/api/drafts/{draft_id}/undo", headers=auth(tok1)).status_code == 409

    # B. 客单确认 5 分钟内撤回至草稿
    order = client.post("/api/orders", headers=auth(tok1), json={
        "customer_name": "撤回订单客户",
        "items": [{"product_id": prod_id, "quantity": 4, "unit_price": 20}],
    }).json()
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth(tok1))
    assert client.post(f"/api/orders/{order['id']}/revert-draft", headers=auth(tok2)).status_code == 403
    rev = client.post(f"/api/orders/{order['id']}/revert-draft", headers=auth(tok1))
    assert rev.status_code == 200
    assert rev.json()["order"]["status"] == "DRAFT"

    # C. 客单退货直接提交后在 5 分钟内通过 DraftUndoBar 撤回
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth(tok1))
    client.post(f"/api/orders/{order['id']}/ship-all", headers=auth(tok1))
    shipped_order = client.get(f"/api/orders/{order['id']}", headers=auth(tok1)).json()
    line_id = shipped_order["items"][0]["id"]
    ret_res = client.post(f"/api/orders/{order['id']}/returns", headers=auth(tok1), json={
        "items": [{"order_item_id": line_id, "quantity": 2, "restock": True}],
        "resolution": "REFUND",
        "occurred_date": date.today().isoformat(),
    })
    assert ret_res.status_code == 201
    drafts = client.get("/api/drafts?entry_type=ORDER_RETURN", headers=auth(tok1)).json()
    assert len(drafts) == 1
    assert drafts[0]["can_undo"] is True
    assert client.post(f"/api/drafts/{drafts[0]['id']}/undo", headers=auth(tok1)).status_code == 200
    reverted_order = client.get(f"/api/orders/{order['id']}", headers=auth(tok1)).json()
    assert reverted_order["status"] == "FULFILLED"
    assert reverted_order["items"][0]["returned_quantity"] == 0
    with db() as session:
        assert session.get(InventoryItem, prod_id).stock_qty == 6

    # D. 采购到货撤销（含自动入库回滚）
    comm = client.post("/api/purchase/commitments", headers=auth(tok1), json={
        "part_id": part_id,
        "quantity": 10,
        "expected_arrival_date": date.today().isoformat(),
    }).json()
    client.put(
        f"/api/purchase/commitments/{comm['id']}/status",
        headers=auth(tok1),
        json={"status": "ARRIVED", "receive_stock": True, "unit_cost": 5.0},
    )
    arr_drafts = client.get("/api/drafts?entry_type=PURCHASE_ARRIVAL", headers=auth(tok1)).json()
    assert len(arr_drafts) == 1
    assert client.post(f"/api/drafts/{arr_drafts[0]['id']}/undo", headers=auth(tok1)).status_code == 200
    with db() as session:
        assert session.get(PurchaseCommitment, comm["id"]).status == "PLANNED"
        assert float(session.get(InventoryItem, part_id).stock_qty) == 70.0


# ─────────────── 4. 备份 schema v24 与 v23 兼容恢复 ───────────────

def test_backup_schema24_roundtrip_and_schema23_compat(db, tmp_path):
    with db() as session:
        setup_part_and_product_raw = InventoryItem(sku="B24", name="B24", kind="PART", stock_qty=12)
        session.add(setup_part_and_product_raw)
        session.add(EntryDraft(
            entry_type="STOCK_INBOUND",
            status="DRAFT",
            title="备份草稿",
            payload_json="{}",
            created_by_user_id=1,
            created_by_username="admin",
        ))
        session.commit()
        meta = create_backup_archive(session)
        zip_path = tmp_path / meta["filename"]

        # 伪造降级为 schema 23 归档并移除新增字段/表，验证兼容恢复
        with ZipFile(zip_path, "r") as zf:
            payload = json.loads(zf.read("backup.json").decode("utf-8"))
        assert payload["schema_version"] >= 24
        assert len(payload["tables"]["entry_drafts"]) == 1
        payload["schema_version"] = 23
        payload["tables"].pop("entry_drafts", None)
        with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("backup.json", json.dumps(payload, ensure_ascii=False))

        setup_part_and_product_raw.stock_qty = 99
        session.commit()
        restored = restore_backup_archive(session, zip_path)
        assert restored["ok"] is True
        assert float(session.scalar(select(InventoryItem.stock_qty).where(InventoryItem.sku == "B24"))) == 12.0


def test_draft_submit_undo_remaining_entry_types_and_dependency_blocks(db):
    _, tok1 = add_user(db, "flow_op1", "OPERATOR")
    _, tok2 = add_user(db, "flow_op2", "OPERATOR")
    part_id, prod_id = setup_part_and_product(db, part_stock=80.0, product_stock=5, ext=True, lead_days=2)

    # 1. STOCK_DOCUMENT 草稿->提交->撤回，以及库存消耗后阻塞撤回
    doc_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "STOCK_DOCUMENT",
        "title": "盘盈入库单",
        "payload": {
            "direction": "INBOUND",
            "occurred_date": date.today().isoformat(),
            "notes": "草稿入库单",
            "items": [{"item_id": part_id, "quantity": 20, "unit_price": 4.0}],
        },
    })
    assert doc_draft.status_code == 201
    doc_id = doc_draft.json()["id"]
    assert client.post(f"/api/drafts/{doc_id}/submit", headers=auth(tok1)).status_code == 201
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 100.0
    assert client.post(f"/api/drafts/{doc_id}/undo", headers=auth(tok1)).status_code == 200
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 80.0

    # 库存消耗后阻止撤回：先入库 10，再直接出库 85 消耗殆尽
    in_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "STOCK_INBOUND",
        "title": "入10件",
        "payload": {"item_id": part_id, "quantity": 10, "unit_cost": 4.0},
    }).json()
    assert client.post(f"/api/drafts/{in_draft['id']}/submit", headers=auth(tok1)).status_code == 201
    assert client.post("/api/stock/outbound", headers=auth(tok1), json={
        "item_id": part_id,
        "quantity": 85,
        "notes": "领用消耗",
    }).status_code == 201
    assert client.post(f"/api/drafts/{in_draft['id']}/undo", headers=auth(tok1)).status_code == 409

    # 补充回库存以便后续测试
    assert client.post("/api/stock/inbound", headers=auth(tok1), json={
        "item_id": part_id,
        "quantity": 95,
        "unit_cost": 4.0,
    }).status_code == 201

    # 2. STOCKTAKE 草稿->提交->撤回
    st_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "STOCKTAKE",
        "title": "盘点草稿",
        "payload": {"items": [{"item_id": part_id, "physical_count": 90.0}], "notes": "盘点"},
    }).json()
    assert client.post(f"/api/drafts/{st_draft['id']}/submit", headers=auth(tok1)).status_code == 201
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 90.0
    assert client.post(f"/api/drafts/{st_draft['id']}/undo", headers=auth(tok1)).status_code == 200
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 100.0

    # 3. PRODUCTION_COMPLETE 草稿->提交->撤回
    order = client.post("/api/orders", headers=auth(tok1), json={
        "customer_name": "全流程客户",
        "items": [{"product_id": prod_id, "quantity": 10, "unit_price": 35}],
    }).json()
    assert client.post(f"/api/orders/{order['id']}/confirm", headers=auth(tok1)).status_code == 200
    runs = client.get("/api/production/runs", headers=auth(tok1)).json()
    run_id = runs[0]["id"]
    comp_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "PRODUCTION_COMPLETE",
        "title": "完工草稿",
        "payload": {
            "run_id": run_id,
            "qualified_quantity": 5,
            "scrap_quantity": 0,
            "completion_date": date.today().isoformat(),
        },
    }).json()
    assert client.post(f"/api/drafts/{comp_draft['id']}/submit", headers=auth(tok1)).status_code == 201
    with db() as session:
        assert session.get(InventoryItem, prod_id).semi_finished_qty == 5
        assert session.get(ProductionRun, run_id).status == "COMPLETED"
    assert client.post(f"/api/drafts/{comp_draft['id']}/undo", headers=auth(tok1)).status_code == 200
    with db() as session:
        assert session.get(InventoryItem, prod_id).semi_finished_qty == 0
        assert session.get(ProductionRun, run_id).status == "PLANNED"

    # 再次提交完工以便做外协测试
    assert client.post(f"/api/drafts/{comp_draft['id']}/submit", headers=auth(tok1)).status_code == 201

    # 4. EXTERNAL_SEND + EXTERNAL_RETURN（含损耗）草稿->提交->撤回与依赖阻塞
    ext_send_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "EXTERNAL_SEND",
        "title": "外协送出草稿",
        "payload": {
            "product_id": prod_id,
            "quantity": 5,
            "supplier": "表面处理厂",
            "occurred_date": date.today().isoformat(),
            "lead_days": 2,
            "processing_cost": 10.0,
        },
    }).json()
    sub_send = client.post(f"/api/drafts/{ext_send_draft['id']}/submit", headers=auth(tok1))
    assert sub_send.status_code == 201
    batch_id = sub_send.json()["result"]["id"]
    # 完工记录现在被半成品外协占用阻塞撤回
    assert client.post(f"/api/drafts/{comp_draft['id']}/undo", headers=auth(tok1)).status_code == 409

    ext_ret_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "EXTERNAL_RETURN",
        "title": "外协回厂草稿",
        "payload": {
            "batch_id": batch_id,
            "quantity": 4,
            "scrap_quantity": 1,
            "occurred_date": date.today().isoformat(),
        },
    }).json()
    assert client.post(f"/api/drafts/{ext_ret_draft['id']}/submit", headers=auth(tok1)).status_code == 201
    with db() as session:
        assert session.get(InventoryItem, prod_id).stock_qty == 9
        assert session.get(InventoryItem, prod_id).processing_qty == 0
    # 有回厂记录时不能撤回送出
    assert client.post(f"/api/drafts/{ext_send_draft['id']}/undo", headers=auth(tok1)).status_code == 409
    # 先撤回回厂 -> 再撤回送出
    assert client.post(f"/api/drafts/{ext_ret_draft['id']}/undo", headers=auth(tok1)).status_code == 200
    with db() as session:
        assert session.get(InventoryItem, prod_id).stock_qty == 5
        assert session.get(InventoryItem, prod_id).processing_qty == 5
    assert client.post(f"/api/drafts/{ext_send_draft['id']}/undo", headers=auth(tok1)).status_code == 200
    with db() as session:
        assert session.get(InventoryItem, prod_id).semi_finished_qty == 5

    # 5. ORDER_SHIP 草稿->提交->撤回
    ship_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "ORDER_SHIP",
        "title": "整单发货草稿",
        "payload": {"order_id": order["id"], "ship_all": True},
    }).json()
    # 现有库存 5 件，订单需要 10 件：只发 5 件按行发货
    line_id = client.get(f"/api/orders/{order['id']}", headers=auth(tok1)).json()["items"][0]["id"]
    client.put(f"/api/drafts/{ship_draft['id']}", headers=auth(tok1), json={
        "payload": {"order_id": order["id"], "items": [{"order_item_id": line_id, "quantity": 5}]},
    })
    assert client.post(f"/api/drafts/{ship_draft['id']}/submit", headers=auth(tok1)).status_code == 201
    assert client.get(f"/api/orders/{order['id']}", headers=auth(tok1)).json()["items"][0]["shipped_quantity"] == 5
    assert client.post(f"/api/drafts/{ship_draft['id']}/undo", headers=auth(tok1)).status_code == 200
    assert client.get(f"/api/orders/{order['id']}", headers=auth(tok1)).json()["items"][0]["shipped_quantity"] == 0

    # 6. PAYMENT + PAYMENT_ALLOCATE 草稿->提交->撤回依赖顺序
    # 先生成一笔应收
    assert client.post(
        f"/api/orders/{order['id']}/ship",
        headers=auth(tok1),
        json={"items": [{"order_item_id": line_id, "quantity": 5}]},
    ).status_code == 201
    recs = client.get("/api/finance/receivables", headers=auth(tok1)).json()
    rec_id = recs[0]["id"]

    pay_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "PAYMENT",
        "title": "收款草稿",
        "payload": {
            "customer_name": "全流程客户",
            "amount": 100.0,
            "payment_date": date.today().isoformat(),
            "method": "TRANSFER",
        },
    }).json()
    sub_pay = client.post(f"/api/drafts/{pay_draft['id']}/submit", headers=auth(tok1))
    assert sub_pay.status_code == 201
    pay_id = sub_pay.json()["result"]["id"]

    alloc_draft = client.post("/api/drafts", headers=auth(tok1), json={
        "entry_type": "PAYMENT_ALLOCATE",
        "title": "核销草稿",
        "payload": {"payment_id": pay_id, "receivable_id": rec_id, "amount": 100.0},
    }).json()
    assert client.post(f"/api/drafts/{alloc_draft['id']}/submit", headers=auth(tok1)).status_code == 201

    # 已核销时撤回收款应被 409 拦截
    assert client.post(f"/api/drafts/{pay_draft['id']}/undo", headers=auth(tok1)).status_code == 409
    # 他人不能撤回核销
    assert client.post(f"/api/drafts/{alloc_draft['id']}/undo", headers=auth(tok2)).status_code == 403
    # 先撤回核销 -> 再撤回收款
    assert client.post(f"/api/drafts/{alloc_draft['id']}/undo", headers=auth(tok1)).status_code == 200
    assert client.post(f"/api/drafts/{pay_draft['id']}/undo", headers=auth(tok1)).status_code == 200
    assert client.get("/api/finance/payments", headers=auth(tok1)).json() == []


def test_holiday_conflict_returns_to_pending_and_admin_only_backup_restore(db, tmp_path):
    _, op_tok = add_user(db, "holiday_op", "OPERATOR")
    _, admin_tok = add_user(db, "holiday_admin", "ADMIN")
    _, prod_id = setup_part_and_product(db, part_stock=200.0)

    # 设置一个法定节假日异常并确认：若先拖入节假日，用户选择“不保存”则回到待排产
    hol_date = date.today() + timedelta(days=2)
    while hol_date.weekday() >= 5:
        hol_date += timedelta(days=1)
    assert client.post("/api/system/calendar/exceptions", headers=auth(admin_tok), json={
        "exception_date": hol_date.isoformat(),
        "is_working_day": False,
        "note": "测试假日",
    }).status_code in {200, 201}

    order = client.post("/api/orders", headers=auth(op_tok), json={
        "customer_name": "假日排产测试",
        "items": [{"product_id": prod_id, "quantity": 20, "unit_price": 25}],
    }).json()
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth(op_tok))
    run_id = client.get("/api/production/runs", headers=auth(op_tok)).json()[0]["id"]

    # 锁定工位排程后，如果用户取消假日保存，前端调用 DELETE /schedule 回到待排产列表
    assert client.put(
        f"/api/production/runs/{run_id}/schedule",
        headers=auth(op_tok),
        json={
            "line_slot": 1,
            "planned_start_at": datetime.combine(hol_date, time(8, 0)).isoformat(),
            "check_non_working_days": True,
        },
    ).status_code == 409
    unlocked = client.delete(f"/api/production/runs/{run_id}/schedule", headers=auth(op_tok))
    assert unlocked.status_code == 200
    assert unlocked.json()["ok"] is True
    refreshed_runs = client.get("/api/production/runs", headers=auth(op_tok)).json()
    assert any(r["schedule_locked"] is False for r in refreshed_runs)

    # 管理员备份回退校验：非管理员被拒绝，管理员下载后再确认恢复
    assert client.post("/api/backups", headers=auth(op_tok)).status_code == 403
    snap1 = client.post("/api/backups", headers=auth(admin_tok))
    assert snap1.status_code == 201
    fname1 = snap1.json()["filename"]

    # 修改订单备注产生新状态，然后模拟“先生成并下载当前库 -> 确认恢复旧备份”
    client.post("/api/stock/inbound", headers=auth(admin_tok), json={
        "item_id": prod_id,
        "quantity": 10,
        "unit_cost": 5.0,
    })
    snap_cur = client.post("/api/backups", headers=auth(admin_tok))
    assert snap_cur.status_code == 201
    dl = client.get(f"/api/backups/{snap_cur.json()['filename']}/download", headers=auth(admin_tok))
    assert dl.status_code == 200
    assert client.get(f"/api/backups/{fname1}/download", headers=auth(op_tok)).status_code == 403
    assert client.post(
        f"/api/backups/{fname1}/restore",
        headers=auth(op_tok),
        json={"confirm_filename": fname1},
    ).status_code == 403
    assert client.post(
        f"/api/backups/{fname1}/restore",
        headers=auth(admin_tok),
        json={"confirm_filename": "wrong.zip"},
    ).status_code == 400
    restored = client.post(
        f"/api/backups/{fname1}/restore",
        headers=auth(admin_tok),
        json={"confirm_filename": fname1},
    )
    assert restored.status_code == 200
    assert restored.json()["ok"] is True

