"""实时数据变更通知、数据纪元（data epoch）与全局回退写入闸门。

设计要点：
- /api/events 是公开的 SSE 信号通道，只广播“有变化”，不携带业务数据；
  已登录前端收到信号后再带 Bearer 令牌调用 /api/notifications 拉取
  “谁 添加了/修改了/删除了/回退了 什么”，避免未认证泄露业务信息。
- 数据纪元存放在不进入备份的 system_state 表，管理员每次全局回退都会 +1。
  前端写请求携带 X-ERP-Data-Epoch，若与服务端不一致则拒绝（409），
  防止用户基于回退前的页面数据继续登记，把库存等数量扣成 0 甚至负数。
- WriteGate 在单进程内把“全局回退”与普通写请求互斥：回退等待在途写入
  提交完成后才开始，回退期间新的写请求排队，回退结束后再按新纪元校验。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import re
from typing import Any, AsyncIterator

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .models import OperationLog, SystemState, User

DATA_EPOCH_KEY = "data_epoch"
DATA_EPOCH_HEADER = "X-ERP-Data-Epoch"
DATA_EPOCH_CONFLICT_CODE = "DATA_EPOCH_CHANGED"
DATA_EPOCH_CONFLICT_MESSAGE = (
    "管理员刚刚执行了全局数据回退，您页面上的数据已过期，本次登记未保存。"
    "请核对刷新后的最新数据再重新登记。"
)

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# 不属于业务数据变更、不进入通知栏的操作。
NOTIFY_EXCLUDED_ACTIONS = {
    "登录",
    "修改密码",
    "保存导航偏好",
    "保存草稿",
    "编辑草稿",
    "删除草稿",
    "创建数据备份",
}

_DRAFT_ITEM_PATH = re.compile(r"^/api/drafts/\d+$")


# ─────────────── 数据纪元 ───────────────

def read_data_epoch(db: Session) -> int:
    row = db.get(SystemState, DATA_EPOCH_KEY)
    return int(row.int_value or 0) if row else 0


def safe_read_data_epoch(db: Session) -> int | None:
    """读取失败（如旧库尚未迁移出 system_state 表或测试桩会话）时返回 None，不影响正常请求。"""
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
    query = select(SystemState).where(SystemState.key == DATA_EPOCH_KEY)
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    row = db.scalar(query)
    if row is None:
        row = SystemState(key=DATA_EPOCH_KEY, int_value=0)
        db.add(row)
    row.int_value = int(row.int_value or 0) + 1
    db.flush()
    return int(row.int_value)


def is_restore_request(path: str, method: str) -> bool:
    return method == "POST" and path.startswith("/api/backups/") and path.endswith("/restore")


def requires_epoch_check(path: str, method: str) -> bool:
    """哪些写请求必须与当前数据纪元一致。

    登录/改密/导航偏好等自助接口与业务数据无关；草稿的保存、编辑、删除
    不改变任何业务数据，允许在纪元变化后照常保存，避免用户已录入内容丢失；
    草稿的提交与撤回会改变业务数据，仍需校验。
    """
    if method not in WRITE_METHODS or not path.startswith("/api/"):
        return False
    if path.startswith("/api/v1/"):
        return False
    if path == "/api/drafts" and method == "POST":
        return False
    if _DRAFT_ITEM_PATH.match(path) and method in {"PUT", "DELETE"}:
        return False
    if is_restore_request(path, method):
        return False
    return True


def parse_client_epoch(raw: str | None) -> int | None:
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


# ─────────────── 全局回退写入闸门 ───────────────

class RestoreBusyError(RuntimeError):
    """在途写请求迟迟未完成，回退放弃执行。"""


class WriteGate:
    """单进程内的读写闸门：普通写请求共享进入，全局回退独占进入。"""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cond: asyncio.Condition | None = None
        self._active_writes = 0
        self._restoring = False

    def _condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._cond is None or self._loop is not loop:
            # 测试客户端可能每个请求使用独立事件循环；生产进程内始终是同一个循环。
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


# ─────────────── 通知栏数据 ───────────────

def notification_kind(action: str) -> tuple[str, str, str]:
    """返回 (category, verb, level)。"""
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
    # 默认摘要“动作：/api/xxx”只有路径，没有业务含义，通知中不展示。
    if not summary or summary == f"{action}：{log.target}" and str(log.target).startswith("/api/"):
        target = str(log.target or "")
        return "" if target.startswith("/api/") else target
    return summary


def notification_dict(log: OperationLog, display_names: dict[str, str]) -> dict[str, Any]:
    category, verb, level = notification_kind(log.action)
    actor = display_names.get(log.username) or log.username or "系统"
    summary = _clean_summary(log)
    message = f"{actor} {verb}「{log.action}」"
    if summary:
        message = f"{message}：{summary}"
    return {
        "id": log.id,
        "username": log.username,
        "actor": actor,
        "action": log.action,
        "category": category,
        "verb": verb,
        "level": level,
        "summary": summary,
        "message": message[:600],
        "created_at": log.created_at.isoformat() if log.created_at else None,
    }


def _notification_query():
    return select(OperationLog).where(
        OperationLog.status == "SUCCESS",
        OperationLog.method.in_(tuple(WRITE_METHODS)),
        OperationLog.action.not_in(tuple(NOTIFY_EXCLUDED_ACTIONS)),
    )


def list_notifications(db: Session, *, after_id: int = 0, limit: int = 30) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    query = _notification_query()
    if after_id > 0:
        rows = list(db.scalars(query.where(OperationLog.id > after_id).order_by(OperationLog.id.asc()).limit(limit)).all())
        rows.reverse()
    else:
        rows = list(db.scalars(query.order_by(OperationLog.id.desc()).limit(limit)).all())
    usernames = {row.username for row in rows if row.username}
    display_names: dict[str, str] = {}
    if usernames:
        for username, display_name in db.execute(
            select(User.username, User.display_name).where(User.username.in_(usernames))
        ).all():
            display_names[username] = display_name or username
    latest_id = int(db.scalar(select(func.max(OperationLog.id))) or 0)
    return {
        "epoch": safe_read_data_epoch(db) or 0,
        "latest_id": latest_id,
        "items": [notification_dict(row, display_names) for row in rows],
    }


def rolled_back_operations(db: Session, after_log_id: int, limit: int = 50) -> tuple[int, list[dict[str, Any]]]:
    """回退前统计：备份之后成功提交、将被本次回退撤销的业务操作。"""
    query = _notification_query().where(OperationLog.id > after_log_id)
    total = int(db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = db.scalars(query.order_by(OperationLog.id.asc()).limit(limit)).all()
    return total, [
        {
            "id": row.id,
            "username": row.username,
            "action": row.action,
            "summary": _clean_summary(row),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]
