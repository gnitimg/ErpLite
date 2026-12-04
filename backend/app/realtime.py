"""实时数据变更通知、数据纪元（data epoch）、全局回退写入闸门与线性化读缓存。"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
import copy
import os
import re
import threading
import time
from typing import Any, AsyncIterator, Callable
import weakref

from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .database import Base
from .models import OperationLog, SystemState, User

DATA_EPOCH_KEY = "data_epoch"
DATA_EPOCH_HEADER = "X-ERP-Data-Epoch"
DATA_EPOCH_CONFLICT_CODE = "DATA_EPOCH_CHANGED"
DATA_EPOCH_CONFLICT_MESSAGE = "管理员刚刚执行了全局数据回退，您页面上的数据已过期，本次登记未保存。请核对刷新后的最新数据再重新登记。"
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
NOTIFY_EXCLUDED_ACTIONS = {"登录", "修改密码", "保存导航偏好", "保存草稿", "编辑草稿", "删除草稿", "创建数据备份"}
_DRAFT_ITEM_PATH = re.compile(r"^/api/drafts/\d+$")

_cache_lock = threading.Lock()
_read_cache: weakref.WeakKeyDictionary[Any, OrderedDict[tuple[Any, ...], tuple[float, Any]]] = weakref.WeakKeyDictionary()
_cache_gen: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()
_global_gen = 0
_dirty_sessions: weakref.WeakSet[Session] = weakref.WeakSet()
_MAX_CACHE_PER_BIND = 128
_READ_CACHE_TTL_DEFAULT = 3.0


def read_cache_enabled() -> bool:
    raw = os.getenv("ERP_READ_CACHE", "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    return os.getenv("VERCEL") != "1"


def _read_cache_ttl() -> float:
    try:
        return max(float(os.getenv("ERP_READ_CACHE_TTL", _READ_CACHE_TTL_DEFAULT)), 0.0)
    except ValueError:
        return _READ_CACHE_TTL_DEFAULT


def _session_bind(db: Session | None) -> Any | None:
    if db is None:
        return None
    try:
        return db.get_bind()
    except Exception:
        return getattr(db, "bind", None)


def invalidate_read_cache(db: Session | None = None) -> None:
    global _global_gen
    bind = _session_bind(db)
    with _cache_lock:
        if bind is not None:
            _cache_gen[bind] = _cache_gen.get(bind, 0) + 1
            _read_cache.pop(bind, None)
            return
        _global_gen += 1
        _read_cache.clear()


def invalidate_epoch_cache(db: Session | None = None) -> None:
    invalidate_read_cache(db)


@event.listens_for(Base.metadata, "after_drop")
def _clear_caches_on_drop(*_args, **_kwargs) -> None:
    invalidate_read_cache()


@event.listens_for(Session, "after_flush")
def _on_session_flush(session: Session, _ctx) -> None:
    if session.new or session.dirty or session.deleted:
        _dirty_sessions.add(session)
        invalidate_read_cache(session)


@event.listens_for(Session, "do_orm_execute")
def _on_orm_execute(execute_state) -> None:
    if execute_state.is_insert or execute_state.is_update or execute_state.is_delete:
        _dirty_sessions.add(execute_state.session)
        invalidate_read_cache(execute_state.session)


@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _on_session_end(session: Session) -> None:
    _dirty_sessions.discard(session)
    invalidate_read_cache(session)


def cached_read(db: Session, key: tuple[Any, ...], loader: Callable[[], Any]) -> Any:
    ttl = _read_cache_ttl()
    if (
        not read_cache_enabled()
        or ttl <= 0
        or write_gate.restoring
        or not hasattr(db, "get")
        or db in _dirty_sessions
        or getattr(db, "new", None)
        or getattr(db, "dirty", None)
        or getattr(db, "deleted", None)
    ):
        return loader()
    bind = _session_bind(db)
    if bind is None:
        return loader()
    epoch = safe_read_data_epoch(db)
    full_key = (epoch, *key)
    with _cache_lock:
        now = time.monotonic()
        gen_before = (_global_gen, _cache_gen.get(bind, 0))
        bucket = _read_cache.get(bind)
        if bucket is not None and full_key in bucket:
            exp, cached_val = bucket[full_key]
            if exp > now:
                bucket.move_to_end(full_key)
                return copy.deepcopy(cached_val)
            bucket.pop(full_key, None)
    val = loader()
    with _cache_lock:
        if (
            not write_gate.restoring
            and db not in _dirty_sessions
            and (_global_gen, _cache_gen.get(bind, 0)) == gen_before
        ):
            bucket = _read_cache.get(bind)
            if bucket is None:
                bucket = OrderedDict()
                _read_cache[bind] = bucket
            bucket[full_key] = (time.monotonic() + ttl, copy.deepcopy(val))
            bucket.move_to_end(full_key)
            while len(bucket) > _MAX_CACHE_PER_BIND:
                bucket.popitem(last=False)
    return val


def read_data_epoch(db: Session) -> int:
    row = db.get(SystemState, DATA_EPOCH_KEY)
    return int(row.int_value or 0) if row else 0


def safe_read_data_epoch(db: Session) -> int | None:
    if not hasattr(db, "get"):
        return None
    try:
        return read_data_epoch(db)
    except SQLAlchemyError:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        return None


def bump_data_epoch(db: Session) -> int:
    q = select(SystemState).where(SystemState.key == DATA_EPOCH_KEY)
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        q = q.with_for_update()
    row = db.scalar(q)
    if row is None:
        row = SystemState(key=DATA_EPOCH_KEY, int_value=0)
        db.add(row)
    row.int_value = int(row.int_value or 0) + 1
    db.flush()
    invalidate_read_cache(db)
    return int(row.int_value)


def is_restore_request(path: str, method: str) -> bool:
    return method == "POST" and path.startswith("/api/backups/") and path.endswith("/restore")


def requires_write_gate(path: str, method: str) -> bool:
    if method not in WRITE_METHODS or not path.startswith("/api/"):
        return False
    return path != "/api/v1/auth/login" and not is_restore_request(path, method)


def requires_epoch_check(path: str, method: str) -> bool:
    if method not in WRITE_METHODS or not path.startswith("/api/") or path.startswith("/api/v1/"):
        return False
    if path == "/api/drafts" and method == "POST":
        return False
    if _DRAFT_ITEM_PATH.match(path) and method in {"PUT", "DELETE"}:
        return False
    return not is_restore_request(path, method)


def parse_client_epoch(raw: str | None) -> int | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


class RestoreBusyError(RuntimeError):
    """在途写请求迟迟未完成，回退放弃执行。"""


class WriteGate:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cond: asyncio.Condition | None = None
        self._active_writes = 0
        self._restoring = False

    def _condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._cond is None or self._loop is not loop:
            self._loop = loop
            self._cond = asyncio.Condition()
            self._active_writes = 0
            self._restoring = False
        return self._cond

    @property
    def active_writes(self) -> int:
        return self._active_writes

    @property
    def restoring(self) -> bool:
        return self._restoring

    @asynccontextmanager
    async def writer(self) -> AsyncIterator[None]:
        cond = self._condition()
        async with cond:
            await cond.wait_for(lambda: not self._restoring)
            self._active_writes += 1
        try:
            yield
        finally:
            async with cond:
                self._active_writes -= 1
                cond.notify_all()

    @asynccontextmanager
    async def restore(self, timeout: float = 60.0) -> AsyncIterator[None]:
        cond = self._condition()
        async with cond:
            await cond.wait_for(lambda: not self._restoring)
            self._restoring = True
            try:
                await asyncio.wait_for(cond.wait_for(lambda: self._active_writes == 0), timeout)
            except (TimeoutError, asyncio.TimeoutError) as error:
                self._restoring = False
                cond.notify_all()
                raise RestoreBusyError("仍有写请求正在提交") from error
        try:
            yield
        finally:
            async with cond:
                self._restoring = False
                cond.notify_all()


write_gate = WriteGate()


def notification_kind(action: str) -> tuple[str, str, str]:
    action = action or ""
    if action == "恢复数据备份":
        return "ROLLBACK", "回退了", "danger"
    if "撤回" in action or "冲销" in action:
        return "UNDO", "撤回了", "warning"
    if action.startswith(("停用", "删除")):
        return "DELETE", "删除了", "warning"
    if action.startswith("取消"):
        return "DELETE", "取消了", "warning"
    if action.startswith(("新建", "创建", "登记", "提交草稿")) or action in {"出入库开单", "收款创建"}:
        return "ADD", "添加了", "success"
    return "UPDATE", "修改了", "primary"


def _clean_summary(log: OperationLog) -> str:
    summary = (log.business_summary or "").strip()
    action = log.action or ""
    if not summary or summary == f"{action}：{log.target}" and str(log.target).startswith("/api/"):
        target = str(log.target or "")
        return "" if target.startswith("/api/") else target
    return summary


def notification_dict(log: OperationLog, display_names: dict[str, str]) -> dict[str, Any]:
    category, verb, level = notification_kind(log.action)
    actor = display_names.get(log.username) or log.username or "系统"
    summary = _clean_summary(log)
    message = f"{actor} {verb}「{log.action}」" + (f"：{summary}" if summary else "")
    return {
        "id": log.id, "username": log.username, "actor": actor, "action": log.action,
        "category": category, "verb": verb, "level": level, "summary": summary,
        "message": message[:600], "created_at": log.created_at.isoformat() if log.created_at else None,
    }


def _notification_query():
    return select(OperationLog).where(
        OperationLog.status == "SUCCESS",
        OperationLog.method.in_(tuple(WRITE_METHODS)),
        OperationLog.action.not_in(tuple(NOTIFY_EXCLUDED_ACTIONS)),
    )


def list_notifications(db: Session, *, after_id: int = 0, limit: int = 30) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    q = _notification_query()
    if after_id > 0:
        rows = list(db.scalars(q.where(OperationLog.id > after_id).order_by(OperationLog.id.asc()).limit(limit)).all())
        rows.reverse()
    else:
        rows = list(db.scalars(q.order_by(OperationLog.id.desc()).limit(limit)).all())
    usernames = {r.username for r in rows if r.username}
    names = {u: d or u for u, d in db.execute(select(User.username, User.display_name).where(User.username.in_(usernames))).all()} if usernames else {}
    latest_id = int(db.scalar(select(func.max(OperationLog.id))) or 0)
    return {"epoch": safe_read_data_epoch(db) or 0, "latest_id": latest_id, "items": [notification_dict(r, names) for r in rows]}


def rolled_back_operations(db: Session, after_log_id: int, limit: int = 50) -> tuple[int, list[dict[str, Any]]]:
    q = _notification_query().where(OperationLog.id > after_log_id)
    total = int(db.scalar(select(func.count()).select_from(q.subquery())) or 0)
    rows = db.scalars(q.order_by(OperationLog.id.asc()).limit(limit)).all()
    return total, [{"id": r.id, "username": r.username, "action": r.action, "summary": _clean_summary(r), "created_at": r.created_at.isoformat() if r.created_at else None} for r in rows]
