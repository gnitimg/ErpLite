"""验证安全加固项：改密/重置立即踢出旧令牌、alg 校验、代理 IP、注册开关与频控、SSE 上限、草稿体积上限、日志 IP 脱敏、CSP 与备份 v25。"""
import base64
import hashlib
import hmac
import json
from pathlib import Path
import sys
import time
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import app.auth as auth_module
import app.backup as backup_module
import app.main as main_module
from app.auth import create_access_token, verify_token
from app.backup import create_backup_archive, restore_backup_archive
from app.database import Base, get_db
from app.models import EntryDraft, User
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


def add_user(factory, username: str, role: str, password: str = "Pass-123456") -> tuple[int, str]:
    with factory() as session:
        user = User(
            username=username,
            password_hash=hash_password(password),
            display_name=username,
            role=role,
            active=True,
            must_change_password=False,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        token = create_access_token(
            user.id, user.username, user.role, user.display_name, token_version=int(user.token_version or 0)
        )
        return int(user.id), token


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_password_change_and_admin_reset_revoke_old_tokens(db):
    uid, tok = add_user(db, "sec_user", "OPERATOR", "Pass-123456")
    _, admin_tok = add_user(db, "sec_admin", "ADMIN", "Pass-123456")

    assert client.get("/api/parts", headers=auth(tok)).status_code == 200

    # 用户改密后旧令牌立即返回 401，新令牌可继续访问
    cp = client.post(
        "/api/v1/auth/change-password",
        headers=auth(tok),
        json={"old_password": "Pass-123456", "new_password": "NewPass-123456"},
    )
    assert cp.status_code == 200
    new_tok = cp.json()["data"]["token"]
    assert new_tok and cp.headers.get("X-Refreshed-Token") == new_tok
    assert client.get("/api/parts", headers=auth(tok)).status_code == 401
    assert client.get("/api/parts", headers=auth(new_tok)).status_code == 200

    # 管理员重置密码后，目标用户的当前令牌立即返回 401
    rst = client.put(
        f"/api/users/{uid}",
        headers=auth(admin_tok),
        json={"display_name": "sec_user", "role": "OPERATOR", "active": True, "password": "ResetPass-789"},
    )
    assert rst.status_code == 200
    assert client.get("/api/parts", headers=auth(new_tok)).status_code == 401


def test_verify_token_rejects_non_hs256_alg():
    def b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("utf-8")

    h = b64u(json.dumps({"alg": "none", "typ": "JWT"}).encode("utf-8"))
    p = b64u(json.dumps({"sub": "1", "exp": int(time.time()) + 300}).encode("utf-8"))
    sig = b64u(hmac.new(auth_module._get_secret(), f"{h}.{p}".encode("utf-8"), hashlib.sha256).digest())
    with pytest.raises(HTTPException) as exc:
        verify_token(f"{h}.{p}.{sig}")
    assert exc.value.status_code == 401


def test_client_ip_ignores_spoofed_forwarded_for_unless_proxy_trusted(db, monkeypatch):
    add_user(db, "ip_victim", "OPERATOR", "Pass-123456")
    monkeypatch.delenv("ERP_TRUST_PROXY", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)

    # 未开启 ERP_TRUST_PROXY 时，即便每次更换 X-Forwarded-For，第 11 次失败仍触发同源 IP 限流
    for idx in range(10):
        res = client.post(
            "/api/v1/auth/login",
            headers={"X-Forwarded-For": f"203.0.113.{idx + 1}"},
            json={"username": "ip_victim", "password": "wrong"},
        )
        assert res.status_code == 401
    blocked = client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-For": "203.0.113.99"},
        json={"username": "ip_victim", "password": "wrong"},
    )
    assert blocked.status_code == 429

    # 开启 ERP_TRUST_PROXY 后以 X-Real-IP（或最右侧追加 IP）识别代理后客户端
    monkeypatch.setenv("ERP_TRUST_PROXY", "1")
    ok = client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-For": "198.51.100.1, 198.51.100.55"},
        json={"username": "ip_victim", "password": "Pass-123456"},
    )
    assert ok.status_code == 200


def test_registration_rate_limit_default_role_and_close_switch(db, monkeypatch):
    # 首个管理员注册不受公共开关关闭限制，之后按配置拦截或赋权
    monkeypatch.setenv("ERP_DEFAULT_REGISTER_ROLE", "VIEWER")
    first = client.post("/api/v1/auth/register", json={"username": "init_admin", "password": "Pass123456"})
    assert first.status_code == 201
    assert first.json()["data"]["role"] == "ADMIN"

    # 连续注册默认得到 VIEWER，且超过每小时 5 次成功注册（含首个管理员共 5 次）被 429 拦截
    for idx in range(4):
        r = client.post("/api/v1/auth/register", json={"username": f"pub_v_{idx}", "password": "Pass123456"})
        assert r.status_code == 201
        assert r.json()["data"]["role"] == "VIEWER"
    sixth = client.post("/api/v1/auth/register", json={"username": "pub_v_6", "password": "Pass123456"})
    assert sixth.status_code == 429

    # 关闭公开注册后，auth/status 返回 registration_open=False 且注册接口返回 403
    monkeypatch.setenv("ERP_ALLOW_PUBLIC_REGISTER", "0")
    st = client.get("/api/v1/auth/status").json()["data"]
    assert st["initialized"] is True
    assert st["registration_open"] is False
    # 清除限流历史模拟新 IP
    monkeypatch.setenv("ERP_TRUST_PROXY", "1")
    denied = client.post(
        "/api/v1/auth/register",
        headers={"X-Real-IP": "192.0.2.77"},
        json={"username": "blocked_reg", "password": "Pass123456"},
    )
    assert denied.status_code == 403


def test_sse_connection_caps_enforced():
    hub = main_module.ChangeEventHub()
    queues = []
    try:
        for _ in range(hub.MAX_CONNECTIONS_PER_IP):
            queues.append(hub.subscribe("10.0.0.1"))
        with pytest.raises(HTTPException) as per_ip_exc:
            hub.subscribe("10.0.0.1")
        assert per_ip_exc.value.status_code == 429

        # 不同 IP 直至全局上限 200 也应拦截
        for i in range(hub.MAX_TOTAL_CONNECTIONS - hub.MAX_CONNECTIONS_PER_IP):
            queues.append(hub.subscribe(f"10.1.{i // 200}.{i % 200}"))
        with pytest.raises(HTTPException) as total_exc:
            hub.subscribe("10.9.9.9")
        assert total_exc.value.status_code == 429
    finally:
        for q in queues:
            hub.unsubscribe(q)


def test_draft_limits_audit_log_ip_redaction_and_csp(db):
    uid, op_tok = add_user(db, "sec_op", "OPERATOR")
    _, admin_tok = add_user(db, "sec_adm2", "ADMIN")

    # 1. CSP 响应头检查
    res_hdr = client.get("/api/parts", headers=auth(op_tok))
    assert "Content-Security-Policy" in res_hdr.headers
    assert "object-src 'none'" in res_hdr.headers["Content-Security-Policy"]

    # 2. 草稿 > 64KB 被 422 拦截
    huge = client.post("/api/drafts", headers=auth(op_tok), json={
        "entry_type": "STOCK_INBOUND",
        "title": "超大草稿",
        "payload": {"blob": "x" * 70000},
    })
    assert huge.status_code == 422

    # 3. 单用户未提交草稿超过 100 条被 409 拦截
    with db() as session:
        for i in range(100):
            session.add(EntryDraft(
                entry_type="STOCK_INBOUND",
                status="DRAFT",
                title=f"d-{i}",
                payload_json="{}",
                created_by_user_id=uid,
                created_by_username="sec_op",
            ))
        session.commit()
    over_limit = client.post("/api/drafts", headers=auth(op_tok), json={
        "entry_type": "STOCK_INBOUND",
        "title": "第101条",
        "payload": {"item_id": 1, "quantity": 1},
    })
    assert over_limit.status_code == 409

    # 4. 非 ADMIN 查询系统操作日志时 ip_address 脱敏，ADMIN 可见
    client.post("/api/parts", headers=auth(op_tok), json={
        "sku": "LOG-P1",
        "name": "日志测试件",
        "kind": "PART",
        "unit": "个",
    })
    op_logs = client.get("/api/operation-logs", headers=auth(op_tok)).json()
    assert len(op_logs) >= 1
    assert all(row["ip_address"] == "" for row in op_logs)
    adm_logs = client.get("/api/operation-logs", headers=auth(admin_tok)).json()
    assert any(row["ip_address"] != "" for row in adm_logs)


def test_backup_schema25_roundtrip_and_v24_compat(db, tmp_path):
    add_user(db, "b25_user", "OPERATOR")
    with db() as session:
        meta = create_backup_archive(session)
        zip_path = tmp_path / meta["filename"]
        with ZipFile(zip_path, "r") as zf:
            payload = json.loads(zf.read("backup.json").decode("utf-8"))
        assert payload["schema_version"] == 25
        payload["schema_version"] = 24
        for row in payload["tables"]["users"]:
            row.pop("token_version", None)
        with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as zf:
            zf.writestr("backup.json", json.dumps(payload, ensure_ascii=False))
        restored = restore_backup_archive(session, zip_path)
        assert restored["ok"] is True
