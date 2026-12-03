"""验证实时操作通知栏、全局回退 WriteGate 与 DataEpoch 过期写入拦截。"""
import asyncio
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
import app.main as main_module
from app.auth import create_access_token
from app.backup import BackupRestoreError, create_backup_archive, restore_backup_archive
from app.database import Base, get_db
from app.models import InventoryItem, ProductionSetting, SystemState, User
from app.realtime import DATA_EPOCH_CONFLICT_CODE, DATA_EPOCH_HEADER, WriteGate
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


def add_user(factory, username: str, role: str, display_name: str = "") -> tuple[int, str]:
    with factory() as session:
        user = User(
            username=username,
            password_hash=hash_password("Pass-123456"),
            display_name=display_name or username,
            role=role,
            active=True,
            must_change_password=False,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        token = create_access_token(user.id, user.username, user.role, user.display_name)
        return int(user.id), token


def auth(token: str, epoch: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if epoch is not None:
        headers[DATA_EPOCH_HEADER] = epoch
    return headers


def test_realtime_notifications_feed_formatting_and_exclusions(db):
    _, op_tok = add_user(db, "op_alice", "OPERATOR", "张三")
    _, viewer_tok = add_user(db, "viewer_bob", "VIEWER", "李四")

    assert client.get("/api/notifications").status_code == 401

    # 新建零件 -> 添加了
    p1 = client.post("/api/parts", headers=auth(op_tok), json={
        "sku": "RT-P1",
        "name": "铜螺母",
        "kind": "PART",
        "unit": "个",
        "stock_qty": 20,
    })
    assert p1.status_code == 201
    part_id = p1.json()["id"]

    # 编辑零件 -> 修改了
    upd = client.put(f"/api/parts/{part_id}", headers=auth(op_tok), json={
        "sku": "RT-P1",
        "name": "铜螺母-更新",
        "kind": "PART",
        "unit": "个",
        "stock_qty": 20,
    })
    assert upd.status_code == 200

    # 保存草稿（不进通知栏） -> 提交草稿（进了通知栏） -> 撤回至草稿（进了通知栏）
    draft = client.post("/api/drafts", headers=auth(op_tok), json={
        "entry_type": "STOCK_INBOUND",
        "title": "入库5个",
        "payload": {"item_id": part_id, "quantity": 5, "unit_cost": 1.0},
    })
    assert draft.status_code == 201
    draft_id = draft.json()["id"]
    assert client.post(f"/api/drafts/{draft_id}/submit", headers=auth(op_tok)).status_code == 201
    assert client.post(f"/api/drafts/{draft_id}/undo", headers=auth(op_tok)).status_code == 200

    # 停用零件 -> 删除了
    deact = client.delete(f"/api/parts/{part_id}", headers=auth(op_tok))
    assert deact.status_code == 200

    feed = client.get("/api/notifications?limit=30", headers=auth(viewer_tok))
    assert feed.status_code == 200
    payload = feed.json()
    assert payload["epoch"] == 0
    actions = [item["action"] for item in payload["items"]]
    assert "保存草稿" not in actions
    assert {"新建零件", "编辑零件", "提交草稿", "撤回至草稿", "停用零件"}.issubset(set(actions))

    by_action = {item["action"]: item for item in payload["items"]}
    assert by_action["新建零件"]["verb"] == "添加了"
    assert by_action["新建零件"]["actor"] == "张三"
    assert by_action["编辑零件"]["verb"] == "修改了"
    assert by_action["撤回至草稿"]["verb"] == "撤回了"
    assert by_action["停用零件"]["verb"] == "删除了"

    # 增量查询 after_id 只返回更新项
    oldest_id = min(item["id"] for item in payload["items"])
    inc = client.get(f"/api/notifications?after_id={oldest_id}&limit=30", headers=auth(viewer_tok)).json()
    assert all(item["id"] > oldest_id for item in inc["items"])


def test_global_rollback_bumps_epoch_and_blocks_stale_writes_preventing_negative_stock(db):
    _, admin_tok = add_user(db, "admin_boss", "ADMIN", "管理员")
    _, op_tok = add_user(db, "op_worker", "OPERATOR", "库管")

    with db() as session:
        session.add(ProductionSetting(id=1, line_count=1))
        part = InventoryItem(sku="SAFE-P1", name="密封圈", kind="PART", unit="个", stock_qty=10.0)
        session.add(part)
        session.commit()
        part_id = part.id

    # 在库存 10 个时打备份
    snap = client.post("/api/backups", headers=auth(admin_tok))
    assert snap.status_code == 201
    backup_filename = snap.json()["filename"]

    # 库管读取页面数据（epoch=0），再入库 5 个使库存变为 15 个
    op_read = client.get("/api/parts", headers=auth(op_tok))
    assert op_read.status_code == 200
    stale_epoch = op_read.headers[DATA_EPOCH_HEADER]
    assert stale_epoch == "0"

    inbound_res = client.post(
        "/api/stock/inbound",
        headers=auth(op_tok, stale_epoch),
        json={"item_id": part_id, "quantity": 5, "unit_cost": 2.0, "notes": "新到货"},
    )
    assert inbound_res.status_code == 201
    assert inbound_res.headers[DATA_EPOCH_HEADER] == "0"

    # 管理员执行全局回退：恢复至 10 个库存的状态
    restore_res = client.post(
        f"/api/backups/{backup_filename}/restore",
        headers=auth(admin_tok, stale_epoch),
        json={"confirm_filename": backup_filename},
    )
    assert restore_res.status_code == 200
    body = restore_res.json()
    assert body["data_epoch"] == 1
    assert body["rolled_back_count"] >= 1
    assert restore_res.headers[DATA_EPOCH_HEADER] == "1"

    # /api/version 与 /api/notifications 均同步新纪元与回退通知
    ver = client.get("/api/version", headers=auth(op_tok)).json()
    assert ver["epoch"] == 1
    notif_res = client.get("/api/notifications", headers=auth(op_tok)).json()
    assert notif_res["epoch"] == 1
    assert notif_res["items"][0]["category"] == "ROLLBACK"
    assert notif_res["items"][0]["verb"] == "回退了"

    # 库管仍使用回退前页面持有的 stale_epoch="0" 提交出库 12 个：
    # 必须被 409 DATA_EPOCH_CHANGED 拦截，库存保持 10 个（不会被错扣成 0 或负数）
    stale_out = client.post(
        "/api/stock/outbound",
        headers=auth(op_tok, stale_epoch),
        json={"item_id": part_id, "quantity": 12, "notes": "过期页面提交"},
    )
    assert stale_out.status_code == 409
    err_detail = stale_out.json()["detail"]
    assert err_detail["code"] == DATA_EPOCH_CONFLICT_CODE
    assert err_detail["current_epoch"] == 1
    assert stale_out.headers[DATA_EPOCH_HEADER] == "1"
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 10.0

    # 保存草稿本身不修改业务数据，允许在旧页面保留工作草稿
    draft_save = client.post(
        "/api/drafts",
        headers=auth(op_tok, stale_epoch),
        json={
            "entry_type": "STOCK_OUTBOUND",
            "title": "待核对出库草稿",
            "payload": {"item_id": part_id, "quantity": 12},
        },
    )
    assert draft_save.status_code == 201

    # 刷新至新纪元 epoch="1" 后：超出库存 12 仍因真实库存不足被拒绝，合法出库 8 成功
    too_much = client.post(
        "/api/stock/outbound",
        headers=auth(op_tok, "1"),
        json={"item_id": part_id, "quantity": 12},
    )
    assert too_much.status_code == 409
    assert "库存不足" in too_much.json()["detail"]

    ok_out = client.post(
        "/api/stock/outbound",
        headers=auth(op_tok, "1"),
        json={"item_id": part_id, "quantity": 8},
    )
    assert ok_out.status_code == 201
    with db() as session:
        assert float(session.get(InventoryItem, part_id).stock_qty) == 2.0


def test_write_gate_serializes_restore_against_inflight_writers():
    gate = WriteGate()
    timeline: list[str] = []

    async def scenario():
        writer1_entered = asyncio.Event()
        release_writer1 = asyncio.Event()
        restore_entered = asyncio.Event()
        release_restore = asyncio.Event()

        async def writer1():
            async with gate.writer():
                timeline.append("w1_enter")
                writer1_entered.set()
                await release_writer1.wait()
                timeline.append("w1_exit")

        async def do_restore():
            await writer1_entered.wait()
            timeline.append("restore_wait")
            async with gate.restore(timeout=2.0):
                timeline.append("restore_enter")
                restore_entered.set()
                await release_restore.wait()
                timeline.append("restore_exit")

        async def writer2():
            await restore_entered.wait()
            timeline.append("w2_wait")
            async with gate.writer():
                timeline.append("w2_enter")

        t1 = asyncio.create_task(writer1())
        tr = asyncio.create_task(do_restore())
        t2 = asyncio.create_task(writer2())

        await asyncio.sleep(0.03)
        assert "restore_enter" not in timeline
        release_writer1.set()
        await restore_entered.wait()
        await asyncio.sleep(0.03)
        assert "w2_enter" not in timeline
        release_restore.set()
        await asyncio.gather(t1, tr, t2)

    asyncio.run(scenario())
    assert timeline.index("w1_exit") < timeline.index("restore_enter")
    assert timeline.index("restore_exit") < timeline.index("w2_enter")


def test_restore_validation_rejects_negative_stock_archive(db, tmp_path):
    with db() as session:
        item = InventoryItem(sku="NEG-CHK", name="负数检测", kind="PART", stock_qty=5.0)
        session.add(item)
        session.commit()
        meta = create_backup_archive(session)
        zip_path = tmp_path / meta["filename"]

        with ZipFile(zip_path, "r") as zf:
            data = json.loads(zf.read("backup.json").decode("utf-8"))
        data["tables"]["inventory_items"][0]["stock_qty"] = -3.0
        with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("backup.json", json.dumps(data, ensure_ascii=False))

        with pytest.raises(BackupRestoreError):
            restore_backup_archive(session, zip_path)
        assert float(session.scalar(select(InventoryItem.stock_qty).where(InventoryItem.sku == "NEG-CHK"))) == 5.0
        assert session.get(SystemState, "data_epoch") is None
