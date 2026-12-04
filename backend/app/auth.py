import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import User

logger = logging.getLogger("uvicorn.error")
TOKEN_TTL_SECONDS = 3600 * 6
TOKEN_REFRESH_INTERVAL_SECONDS = 300
EMERGENCY_TOKEN_TTL_SECONDS = 3600 * 2
EMERGENCY_ADMIN_MIN_PASSWORD_LENGTH = 12
ROLE_RANK = {"VIEWER": 0, "OPERATOR": 1, "ADMIN": 2}
PUBLIC_API_PATHS = {"/api/v1/auth/login", "/api/v1/auth/change-password", "/api/v1/auth/status", "/api/v1/auth/register", "/api/health", "/api/events"}
AUTH_RATE_LIMIT_WINDOW_SECONDS = 600
AUTH_RATE_LIMIT_MAX_FAILURES = 10
BOT_UA_MARKERS = ("sqlmap", "nikto", "nmap", "masscan", "zgrab", "nuclei", "dirbuster", "gobuster", "hydra", "medusa", "wpscan", "python-requests", "go-http-client", "curl/", "wget/", "libwww", "scrapy", "headlesschrome")
ADMIN_ONLY_PREFIXES = ("/api/users", "/api/backups")
ADMIN_WRITE_PREFIXES = ("/api/system/production-settings", "/api/system/print-settings", "/api/system/document-numbering", "/api/system/calendar/exceptions", "/api/production/plan/recalculate")
MUST_CHANGE_PASSWORD_ALLOWED_PATHS = {"/api/v1/auth/change-password", "/api/v1/users/me", "/api/health", "/api/events", "/api/version"}
SELF_SERVICE_WRITE_PATHS = {"/api/v1/users/me/navigation"}
ANONYMOUS_USERNAME = "未登录"
_ephemeral_secret: bytes | None = None


def _get_secret() -> bytes:
    global _ephemeral_secret
    configured = os.getenv("ERP_JWT_SECRET", "").strip()
    if configured:
        return configured.encode("utf-8")
    if _ephemeral_secret is None:
        _ephemeral_secret = secrets.token_bytes(32)
        logger.warning("ERP_JWT_SECRET 未配置：已生成临时随机密钥，重启后所有登录令牌将失效。生产环境必须设置 ERP_JWT_SECRET。")
    return _ephemeral_secret


def validate_auth_config() -> None:
    if os.getenv("ERP_ENV", "dev").strip().lower() in {"production", "prod"}:
        if not os.getenv("ERP_JWT_SECRET", "").strip():
            raise RuntimeError("生产环境（ERP_ENV=production）必须配置 ERP_JWT_SECRET，拒绝启动。")
        if os.getenv("ERP_ENABLE_EMERGENCY_ADMIN", "").strip() == "1" and emergency_admin_credentials() is None:
            raise RuntimeError("ERP_ENABLE_EMERGENCY_ADMIN=1 但应急管理员用户名/密码未配置或强度不足，拒绝启动。")


def emergency_admin_credentials() -> tuple[str, str] | None:
    if os.getenv("ERP_ENABLE_EMERGENCY_ADMIN", "").strip() != "1":
        return None
    u, p = os.getenv("ERP_EMERGENCY_ADMIN_USER", "").strip(), os.getenv("ERP_EMERGENCY_ADMIN_PASSWORD", "")
    if not u or not p or len(p) < EMERGENCY_ADMIN_MIN_PASSWORD_LENGTH:
        logger.warning("应急管理员凭据未配置或长度不足 %d 位，应急账号未启用。", EMERGENCY_ADMIN_MIN_PASSWORD_LENGTH)
        return None
    return u, p


def matches_emergency_admin(username: str, password: str, credentials: tuple[str, str]) -> bool:
    return hmac.compare_digest(username.encode("utf-8"), credentials[0].encode("utf-8")) and hmac.compare_digest(password.encode("utf-8"), credentials[1].encode("utf-8"))


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("utf-8")


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode((s + "=" * ((4 - len(s) % 4) % 4)).encode("utf-8"))


def create_access_token(user_id: int, username: str, role: str, display_name: str = "", ttl_seconds: int | None = None, token_version: int = 0) -> str:
    now = int(time.time())
    h = _b64url_encode(b'{"alg":"HS256","typ":"JWT"}')
    p = _b64url_encode(json.dumps({"sub": str(user_id), "username": username, "role": role, "display_name": display_name, "tv": int(token_version), "iat": now, "exp": now + (ttl_seconds or TOKEN_TTL_SECONDS)}, separators=(",", ":")).encode("utf-8"))
    s = _b64url_encode(hmac.new(_get_secret(), f"{h}.{p}".encode("utf-8"), hashlib.sha256).digest())
    return f"{h}.{p}.{s}"


def verify_token(token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        raise HTTPException(401, "无效的令牌格式")
    h, p, s = parts
    try:
        header = json.loads(_b64url_decode(h))
        sig = _b64url_decode(s)
        payload_bytes = _b64url_decode(p)
    except Exception as error:
        raise HTTPException(401, "无效的令牌格式") from error
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise HTTPException(401, "令牌签名算法无效")
    if not hmac.compare_digest(sig, hmac.new(_get_secret(), f"{h}.{p}".encode("utf-8"), hashlib.sha256).digest()):
        raise HTTPException(401, "令牌签名无效")
    try:
        payload = json.loads(payload_bytes)
    except Exception as error:
        raise HTTPException(401, "无效的令牌格式") from error
    if not isinstance(payload, dict):
        raise HTTPException(401, "无效的令牌格式")
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp < int(time.time()):
        raise HTTPException(401, "令牌已过期")
    return payload


def extract_token(request: Request) -> str | None:
    auth_header = request.headers.get("authorization", "")
    return auth_header[7:] if auth_header.startswith("Bearer ") else None


def authenticated_username(request: Request) -> str:
    state = getattr(request, "state", None)
    uname = getattr(state, "current_username", None) if state is not None else None
    if uname:
        return str(uname)[:120]
    token = extract_token(request)
    if not token:
        return ANONYMOUS_USERNAME
    try:
        return str(verify_token(token).get("username") or ANONYMOUS_USERNAME)[:120]
    except HTTPException:
        return ANONYMOUS_USERNAME


def emergency_token_still_valid(payload: dict) -> bool:
    creds = emergency_admin_credentials()
    return bool(creds and hmac.compare_digest(str(payload.get("username") or "").encode("utf-8"), creds[0].encode("utf-8")))


def current_user_state_for(payload: dict, db: Session) -> tuple[str | None, bool]:
    try:
        uid = int(payload.get("sub", "0") or 0)
    except (TypeError, ValueError):
        return None, False
    if uid > 0:
        user = db.get(User, uid)
        try:
            tv = int(payload.get("tv", 0) or 0)
        except (TypeError, ValueError):
            return None, False
        if not user or not user.active or tv != int(user.token_version or 0):
            return None, False
        return user.role, bool(user.must_change_password)
    if payload.get("role") == "ADMIN":
        return ("ADMIN" if emergency_token_still_valid(payload) else None), False
    return None, False


def current_role_for(payload: dict, db: Session) -> str | None:
    return current_user_state_for(payload, db)[0]


def require_user(request: Request) -> dict:
    token = extract_token(request)
    if not token:
        raise HTTPException(401, "需要登录后操作")
    return verify_token(token)


def require_admin(request: Request) -> dict:
    state = getattr(request, "state", None)
    role = getattr(state, "current_role", None) if state is not None else None
    if role is not None:
        if role != "ADMIN":
            raise HTTPException(403, "需要管理员权限")
        return dict(getattr(state, "auth_payload", None) or {})
    payload = require_user(request)
    if payload.get("role") != "ADMIN":
        raise HTTPException(403, "需要管理员权限")
    return payload


def required_role_for(path: str, method: str) -> str | None:
    m = method.upper()
    if m == "OPTIONS" or path in PUBLIC_API_PATHS:
        return None
    if path.startswith(ADMIN_ONLY_PREFIXES):
        return "ADMIN"
    if m in {"GET", "HEAD"} or path in SELF_SERVICE_WRITE_PATHS:
        return "VIEWER"
    return "ADMIN" if path.startswith(ADMIN_WRITE_PREFIXES) else "OPERATOR"


def role_allows(role: str | None, required: str | None) -> bool:
    return True if required is None else ROLE_RANK.get(role or "VIEWER", 0) >= ROLE_RANK[required]


def load_user(db: Session, user_id: int) -> User | None:
    user = db.scalar(select(User).where(User.id == user_id))
    return user if user and user.active else None


def should_refresh_token(payload: dict) -> bool:
    try:
        uid, iat = int(payload.get("sub", "0") or 0), int(payload.get("iat", 0) or 0)
    except (TypeError, ValueError):
        return False
    return uid > 0 and iat > 0 and (int(time.time()) - iat) >= TOKEN_REFRESH_INTERVAL_SECONDS


def looks_like_bot(request: Request) -> bool:
    ua = (request.headers.get("user-agent") or "").strip().lower()
    return not ua or any(m in ua for m in BOT_UA_MARKERS)


def auth_rate_limited(db: Session, ip_address: str, action: str = "login") -> bool:
    from datetime import datetime, timedelta
    from sqlalchemy import func
    from .models import AuthAttempt

    ip = (ip_address or "")[:64]
    since = datetime.now() - timedelta(seconds=AUTH_RATE_LIMIT_WINDOW_SECONDS)
    last_ok = db.scalar(select(func.max(AuthAttempt.id)).where(AuthAttempt.ip_address == ip, AuthAttempt.action == action, AuthAttempt.success.is_(True), AuthAttempt.created_at >= since))
    q = select(func.count()).select_from(AuthAttempt).where(AuthAttempt.ip_address == ip, AuthAttempt.action == action, AuthAttempt.success.is_(False), AuthAttempt.created_at >= since)
    if last_ok is not None:
        q = q.where(AuthAttempt.id > last_ok)
    return int(db.scalar(q) or 0) >= AUTH_RATE_LIMIT_MAX_FAILURES


def record_auth_attempt(db: Session, ip_address: str, action: str, username: str, success: bool) -> None:
    from .models import AuthAttempt
    db.add(AuthAttempt(ip_address=(ip_address or "")[:64], action=action[:20], username=(username or "")[:60], success=success))
    db.commit()
