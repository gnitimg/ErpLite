from contextlib import asynccontextmanager
import asyncio
from datetime import date, datetime, time, timedelta
import json
import logging
from math import floor as _floor
import os
from pathlib import Path
import sys
from typing import Literal

os.environ["TZ"] = "Asia/Shanghai"
try:
    import time as _time
    _time.tzset()
except Exception:
    pass

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "app"

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.attributes import set_committed_value
from starlette.middleware.base import BaseHTTPMiddleware

from .backup import (
    BackupError,
    BackupRestoreError,
    auto_backup_enabled,
    backup_storage_mode,
    create_auto_backup_archive,
    create_backup_archive,
    list_backup_archives,
    read_backup_bytes,
    resolve_backup_file,
    restore_backup_archive,
)
from .database import SessionLocal, engine, get_db, run_migrations
from .drafts import (
    SUPPORTED_ENTRY_TYPES,
    draft_dict,
    record_submitted_draft,
    revert_order_to_draft,
    submit_draft,
    undo_draft,
)
from .models import (
    AuthAttempt,
    CustomerCredit,
    DocumentNumberRule,
    EntryDraft,
    ExternalProcessingBatch,
    InventoryItem,
    OperationLog,
    OrderReturn,
    OrderShipmentAllocation,
    Payment,
    PaymentAllocation,
    ProductBomItem,
    ProductionAllocation,
    ProductionCalendarException,
    ProductionRun,
    ProductionSetting,
    PurchaseCommitment,
    Receivable,
    SalesOrder,
    SalesOrderItem,
    StockReservation,
    StockTransaction,
    StockTransactionItem,
    User,
)
from .schemas import (
    BackupRestorePayload,
    CalendarExceptionPayload,
    ChangePasswordPayload,
    CreditSettlementPayload,
    DocumentNumberSettingsPayload,
    EntryDraftPayload,
    EntryDraftUpdatePayload,
    ExternalProcessingReturnPayload,
    ExternalProcessingSendPayload,
    LoginPayload,
    ManualProductionRunPayload,
    NavigationSettingsPayload,
    OrderCancelPayload,
    OrderPayload,
    OrderReturnPayload,
    OrderShipmentPayload,
    OrderStockPayload,
    PartPayload,
    PaymentAllocationPayload,
    PaymentPayload,
    PrintSettingsPayload,
    ProductPayload,
    ProductionCompletionPayload,
    ProductionRunSchedulePayload,
    ProductionRunStatusPayload,
    ProductionSettingsPayload,
    PurchaseCommitmentPayload,
    PurchaseCommitmentStatusPayload,
    RegisterPayload,
    SamplePayload,
    StockDocumentPayload,
    StockPayload,
    StockReconciliationPayload,
    StocktakePayload,
    UserPayload,
    UserUpdatePayload,
)
from .planning import (
    WorkingCalendar,
    acquire_planner_lock,
    calculate_production_end,
    list_production_runs,
    load_production_run_dict,
    production_demand_summary,
    purchase_requirement_summary,
    recalculate_production_plan,
)
from .realtime import (
    DATA_EPOCH_CONFLICT_CODE,
    DATA_EPOCH_CONFLICT_MESSAGE,
    DATA_EPOCH_HEADER,
    RestoreBusyError,
    cached_read,
    is_restore_request,
    list_notifications,
    parse_client_epoch,
    requires_epoch_check,
    requires_write_gate,
    safe_read_data_epoch,
    write_gate,
)
from .services import (
    client_ip,
    create_transaction,
    effective_line_demand,
    ensure_default_admin,
    ensure_sku_available,
    hash_password,
    item_dict,
    latest_semi_finished_unit_cost,
    load_order,
    next_available_document_number,
    operation_log_dict,
    order_dict,
    order_workflow_dict,
    order_workflows_batch,
    password_strength_ok,
    production_run_issue_unit_costs,
    production_run_net_material_cost,
    rebalance_product_reservations,
    release_order_reservations,
    reserved_product_quantities,
    reserved_product_quantity,
    seed_demo,
    serial,
    transaction_dict,
    verify_password,
)
from .auth import (
    EMERGENCY_TOKEN_TTL_SECONDS,
    MUST_CHANGE_PASSWORD_ALLOWED_PATHS,
    auth_rate_limited,
    authenticated_username,
    create_access_token,
    current_user_state_for,
    emergency_admin_credentials,
    emergency_token_still_valid,
    extract_token,
    load_user,
    looks_like_bot,
    matches_emergency_admin,
    record_auth_attempt,
    require_admin,
    require_user,
    required_role_for,
    role_allows,
    should_refresh_token,
    validate_auth_config,
    verify_token,
)

StockStatus = Literal["LOW", "NORMAL"]
BomStatus = Literal["CONFIGURED", "EMPTY"]
DEFAULT_DOCUMENT_RULES = {
    "SO": ("客户订单", "SO"), "ST": ("库存单据", "ST"), "PR": ("生产批次", "PR"), "EP": ("外协单", "EP"),
    "RT": ("退货单", "RT"), "AR": ("应收单", "AR"), "PAY": ("收款单", "PAY"), "CR": ("客户抵扣", "CR"),
}
_LOGGER = logging.getLogger("uvicorn.error")


def _for_update(query, db: Session):
    return query.with_for_update() if (db.bind and db.bind.dialect.name != "sqlite") else query


def _uid_from(request: Request | None) -> int:
    return int(getattr(getattr(request, "state", None), "current_user_id", 0) or 0) if request is not None else 0


def _set_audit(request: Request | None, target: str | None = None, summary: str | None = None, detail: str | None = None) -> None:
    st = getattr(request, "state", None) if request is not None else None
    if st is None:
        return
    if target is not None:
        st.audit_target = target
    if summary is not None:
        st.audit_summary = summary
    if detail is not None:
        st.audit_detail = detail


def _load_tx_full(db: Session, tx_id: int) -> StockTransaction | None:
    return db.scalar(
        select(StockTransaction)
        .where(StockTransaction.id == tx_id)
        .options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item), selectinload(StockTransaction.related_order))
    )


def _kw_filter(keyword: str, *cols):
    token = f"%{keyword.strip()}%"
    return or_(*(c.ilike(token) for c in cols))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_auth_config()
    try:
        if os.getenv("ERP_RUN_MIGRATIONS", "1").strip().lower() in {"0", "false", "no"}:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
            _app.state.database_ready = True
            yield
            return
        run_migrations()
        with SessionLocal() as db:
            if os.getenv("ERP_DISABLE_DEFAULT_ADMIN", "").strip() != "1":
                ensure_default_admin(db)
            if os.getenv("ERP_SEED_DEMO", "0").strip().lower() in {"1", "true", "yes"}:
                seed_demo(db)
            recalculate_production_plan(db)
            db.commit()
        _app.state.database_ready = True
    except SQLAlchemyError as error:
        _app.state.database_ready = False
        _LOGGER.warning("MySQL is not ready; ERP data APIs are temporarily unavailable: %s", error)
    yield


_is_prod_env = os.getenv("ERP_ENV", "dev").strip().lower() in {"production", "prod"}
app = FastAPI(
    title="轻量 ERP API", version="1.0.0", lifespan=lifespan,
    docs_url=None if _is_prod_env else "/docs",
    redoc_url=None if _is_prod_env else "/redoc",
    openapi_url=None if _is_prod_env else "/openapi.json",
)


async def enforce_rbac(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/"):
        return await call_next(request)
    required = required_role_for(path, request.method)
    if required is None:
        return await call_next(request)
    token = extract_token(request)
    if not token:
        return JSONResponse(status_code=401, content={"detail": "需要登录后操作"})
    try:
        payload = verify_token(token)
    except HTTPException as error:
        return JSONResponse(status_code=error.status_code, content={"detail": error.detail})
    with SessionLocal() as session:
        role, must_change = current_user_state_for(payload, session)
    if role is None:
        return JSONResponse(status_code=401, content={"detail": "登录状态无效，请重新登录"})
    try:
        user_id = int(payload.get("sub", "0") or 0)
    except (TypeError, ValueError):
        user_id = 0
    request.state.auth_payload = payload
    request.state.current_role = role
    request.state.current_user_id = user_id
    request.state.current_username = str(payload.get("username") or "")[:120]
    if must_change and path not in MUST_CHANGE_PASSWORD_ALLOWED_PATHS:
        _record_write_audit_log(request, 403)
        return JSONResponse(status_code=403, content={"detail": "首次登录请先修改密码"})
    if not role_allows(role, required):
        _record_write_audit_log(request, 403)
        return JSONResponse(status_code=403, content={"detail": f"当前角色（{role}）无权执行该操作"})
    response = await call_next(request)
    if (
        response.status_code < 400 and user_id > 0
        and path not in {"/api/version", "/api/events", "/api/v1/auth/change-password"}
        and not (path.startswith("/api/users/") and request.method in {"PUT", "DELETE"})
        and should_refresh_token(payload)
    ):
        response.headers["X-Refreshed-Token"] = create_access_token(
            user_id, str(payload.get("username") or ""), role, str(payload.get("display_name") or ""),
            token_version=int(payload.get("tv", 0) or 0),
        )
    return response


class ChangeEventHub:
    MAX_TOTAL_CONNECTIONS = 200
    MAX_CONNECTIONS_PER_IP = 10

    def __init__(self) -> None:
        self._queues: dict[asyncio.Queue[str], str] = {}
        self._sequence = 0

    def subscribe(self, ip: str = "") -> asyncio.Queue[str]:
        if len(self._queues) >= self.MAX_TOTAL_CONNECTIONS:
            raise HTTPException(429, "实时通知连接数已达上限，请稍后再试")
        nip = (ip or "").strip()[:64]
        if nip and sum(1 for addr in self._queues.values() if addr == nip) >= self.MAX_CONNECTIONS_PER_IP:
            raise HTTPException(429, "同一来源实时连接过多，请关闭多余标签页后重试")
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=20)
        self._queues[q] = nip
        return q

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        self._queues.pop(queue, None)

    def publish(self, *, source: str) -> None:
        self._sequence += 1
        payload = json.dumps({"id": self._sequence, "source": source, "occurred_at": datetime.now().isoformat()}, ensure_ascii=False)
        for q in tuple(self._queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(payload)


change_events = ChangeEventHub()


def should_auto_backup(path: str) -> bool:
    return (
        auto_backup_enabled()
        and path.startswith("/api/")
        and not path.startswith(("/api/backups", "/api/operation-logs", "/api/v1/auth/"))
        and not (path.startswith("/api/drafts") and not path.endswith(("/submit", "/undo")))
        and path != "/api/v1/users/me/navigation"
    )


def _record_write_audit_log(request: Request, status_code: int) -> None:
    if not (request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/") and not request.url.path.startswith("/api/operation-logs")):
        return
    action = operation_action(request.url.path, request.method)
    target = str(getattr(request.state, "audit_target", request.url.path))[:255]
    summary = str(getattr(request.state, "audit_summary", f"{action}：{target}"))[:500]
    try:
        with SessionLocal() as audit_db:
            audit_db.add(OperationLog(
                username=authenticated_username(request), action=action, target=target,
                method=request.method, path=request.url.path[:255], ip_address=client_ip(request)[:64],
                status="SUCCESS" if status_code < 400 else "FAILED",
                detail=str(getattr(request.state, "audit_detail", f"HTTP {status_code}")),
                business_summary=summary,
            ))
            audit_db.commit()
            if status_code < 400 and should_auto_backup(request.url.path):
                try:
                    create_auto_backup_archive(audit_db, summary)
                except Exception as backup_error:
                    _LOGGER.warning("自动创建操作备份失败: %s", backup_error)
    except Exception as audit_error:
        _LOGGER.warning("记录操作日志失败: %s", audit_error)


def _current_data_epoch() -> int | None:
    try:
        with SessionLocal() as epoch_db:
            return safe_read_data_epoch(epoch_db)
    except Exception:
        return None


async def broadcast_successful_writes(request: Request, call_next):
    path, method = request.url.path, request.method
    is_write = method in {"POST", "PUT", "PATCH", "DELETE"}
    is_api = path.startswith("/api/")
    is_restore = is_restore_request(path, method)
    needs_gate, needs_epoch = requires_write_gate(path, method), requires_epoch_check(path, method)
    response = error = None
    cached_epoch: int | None = None
    try:
        if is_restore:
            try:
                async with write_gate.restore(timeout=60.0):
                    response = await call_next(request)
            except RestoreBusyError:
                response = JSONResponse(status_code=503, content={"detail": "当前有其他用户正在提交数据，请稍后再试"})
        elif needs_gate:
            async with write_gate.writer():
                ce = parse_client_epoch(request.headers.get(DATA_EPOCH_HEADER)) if needs_epoch else None
                if ce is not None:
                    cached_epoch = _current_data_epoch()
                    if cached_epoch is not None and ce != cached_epoch:
                        _set_audit(request, summary="管理员已执行全局回退，拦截过期页面提交", detail=f"HTTP 409; code={DATA_EPOCH_CONFLICT_CODE}; client_epoch={ce}; server_epoch={cached_epoch}")
                        response = JSONResponse(
                            status_code=409,
                            content={"detail": {"code": DATA_EPOCH_CONFLICT_CODE, "message": DATA_EPOCH_CONFLICT_MESSAGE, "current_epoch": cached_epoch, "client_epoch": ce}},
                            headers={DATA_EPOCH_HEADER: str(cached_epoch)},
                        )
                if response is None:
                    response = await call_next(request)
        else:
            response = await call_next(request)
    except Exception as caught:
        error = caught
    if is_write and is_api and not path.startswith("/api/operation-logs"):
        sc = response.status_code if response else 500
        _record_write_audit_log(request, sc)
        if sc < 400 and path != "/api/v1/auth/login":
            change_events.publish(source=request.headers.get("x-erp-client-id", ""))
    if response is not None and is_api and path not in {"/api/events", "/api/health"} and DATA_EPOCH_HEADER not in response.headers:
        ev = cached_epoch if (cached_epoch is not None and not is_restore) else _current_data_epoch()
        if ev is not None:
            response.headers[DATA_EPOCH_HEADER] = str(ev)
    if error:
        raise error
    return response


_EXACT_ACTIONS = {
    "/api/v1/auth/login": "登录", "/api/v1/auth/change-password": "修改密码",
    "/api/v1/users/me/navigation": "保存导航偏好", "/api/stock/inbound": "物料入库",
    "/api/stock/outbound": "物料出库", "/api/stock/reconcile": "库存盘点",
    "/api/stock/stocktake": "库存盘点", "/api/stock/documents": "出入库开单",
}


def operation_action(path: str, method: str) -> str:
    if path in _EXACT_ACTIONS:
        return _EXACT_ACTIONS[path]
    if path.startswith("/api/drafts"):
        return "提交草稿" if path.endswith("/submit") else ("撤回至草稿" if path.endswith("/undo") else {"POST": "保存草稿", "PUT": "编辑草稿", "DELETE": "删除草稿"}.get(method, "草稿操作"))
    if path.startswith("/api/orders"):
        for suf, lbl in (("/confirm", "确认客单"), ("/revert-draft", "撤回客单至草稿"), ("/prepare", "客单备货"), ("/receive-materials", "客单补料"), ("/returns", "客单退货"), ("/cancel", "取消客单")):
            if path.endswith(suf):
                return lbl
        return "客单出库" if path.endswith(("/ship", "/ship-all", "/fulfill")) else ("编辑客单" if method == "PUT" else "新建客单")
    if path.startswith("/api/external-processing"):
        return "外协回厂" if path.endswith("/return") else "外协送出"
    if path.startswith("/api/parts"):
        return {"POST": "新建零件", "PUT": "编辑零件", "DELETE": "停用零件"}.get(method, "零件目录")
    if path.startswith("/api/products"):
        return {"POST": "新建产品", "PUT": "编辑产品", "DELETE": "停用产品"}.get(method, "产品目录")
    if path.startswith("/api/samples"):
        return "调整样品库存"
    if path.startswith("/api/purchase"):
        return "登记采购到货" if path.endswith("/commitments") else "采购需求"
    if path.startswith("/api/production/plan"):
        return "重算生产计划"
    if path.startswith("/api/production/runs"):
        for suf, lbl in (("/complete", "生产完工"), ("/status", "生产开工/终止"), ("/schedule", "调整订单排产")):
            if path.endswith(suf):
                return lbl
        return "更新生产批次"
    if path.startswith("/api/system/"):
        for pfx, lbl in (("/api/system/production-settings", "修改生产设置"), ("/api/system/print-settings", "修改打印设置"), ("/api/system/document-numbering", "修改单据编号规则"), ("/api/system/calendar/exceptions", "维护生产日历")):
            if path.startswith(pfx):
                return lbl
    if path.startswith("/api/finance"):
        return "应收核销" if path.endswith("/allocate") else ("客户退款登记" if path.endswith("/settle") else ("收款创建" if "/payments" in path else "财务操作"))
    if path.startswith("/api/stock/transactions") and path.endswith("/reverse"):
        return "库存流水冲销"
    if path.startswith("/api/users"):
        return {"POST": "新建用户", "PUT": "编辑用户", "DELETE": "停用用户"}.get(method, "用户管理")
    if path.startswith("/api/backups"):
        return "恢复数据备份" if path.endswith("/restore") else "创建数据备份"
    return f"{method} 操作"


@app.get("/api/operation-logs")
def operation_logs(
    keyword: str = "", username: str = "", action: str = "", status: str = "",
    start_date: date | None = None, end_date: date | None = None,
    limit: int = Query(200, ge=1, le=1000), request: Request = None, db: Session = Depends(get_db),
):
    q = select(OperationLog)
    if keyword.strip():
        q = q.where(_kw_filter(keyword, OperationLog.action, OperationLog.target, OperationLog.detail, OperationLog.path))
    for col, val in ((OperationLog.username, username), (OperationLog.action, action), (OperationLog.status, status)):
        if val.strip():
            q = q.where(col == val.strip())
    if start_date:
        q = q.where(OperationLog.created_at >= datetime.combine(start_date, time.min))
    if end_date:
        q = q.where(OperationLog.created_at <= datetime.combine(end_date, time.max))
    rows = db.scalars(q.order_by(OperationLog.created_at.desc(), OperationLog.id.desc()).limit(limit)).all()
    is_admin = getattr(getattr(request, "state", None), "current_role", None) == "ADMIN"
    items = [operation_log_dict(row) for row in rows]
    if not is_admin:
        for item in items:
            item["ip_address"] = ""
    return items


@app.get("/api/operation-logs/actions")
def operation_log_actions(db: Session = Depends(get_db)):
    return list(db.scalars(select(OperationLog.action).where(OperationLog.action != "").distinct().order_by(OperationLog.action)).all())


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(_request, _error):
    return JSONResponse(status_code=503, content={"detail": "MySQL 数据库尚未就绪，请先启动本机数据库"})


def find_item(db: Session, item_id: int, kind: str | None = None) -> InventoryItem:
    item = db.get(InventoryItem, item_id)
    if not item or not item.active or (kind and item.kind != kind):
        raise HTTPException(404, "物料不存在")
    return item


def lock_active_item(db: Session, item_id: int, kind: str | None = None) -> InventoryItem:
    q = select(InventoryItem).where(InventoryItem.id == item_id)
    if kind:
        q = q.where(InventoryItem.kind == kind)
    item = db.scalar(_for_update(q, db))
    if not item or not item.active or (kind and item.kind != kind):
        raise HTTPException(404, "物料不存在")
    return item


def lock_active_items(db: Session, item_ids: list[int], kind: str | None = None) -> dict[int, InventoryItem]:
    uids = sorted(set(item_ids))
    if not uids:
        return {}
    q = select(InventoryItem).where(InventoryItem.id.in_(uids))
    if kind:
        q = q.where(InventoryItem.kind == kind)
    items = {i.id: i for i in db.scalars(_for_update(q.order_by(InventoryItem.id), db)).all()}
    if len(items) != len(uids) or any(not i.active for i in items.values()):
        raise HTTPException(400, "物料不存在或已停用")
    return items


def list_items(
    db: Session, kind: str, keyword: str = "", include_bom: bool = False,
    stock_status: StockStatus | None = None, bom_status: BomStatus | None = None,
    supply_mode: Literal["STOCK", "BUY_TO_ORDER"] | None = None,
) -> list[dict]:
    q = select(InventoryItem).where(InventoryItem.kind == kind, InventoryItem.active.is_(True))
    if keyword.strip():
        q = q.where(_kw_filter(keyword, InventoryItem.sku, InventoryItem.name, InventoryItem.spec))
    if stock_status == "LOW":
        q = q.where(InventoryItem.stock_qty < InventoryItem.min_stock)
    elif stock_status == "NORMAL":
        q = q.where(InventoryItem.stock_qty >= InventoryItem.min_stock)
    if bom_status in {"CONFIGURED", "EMPTY"}:
        q = q.where(InventoryItem.bom_components.any() if bom_status == "CONFIGURED" else ~InventoryItem.bom_components.any())
    if kind == "PART" and supply_mode:
        q = q.where(InventoryItem.supply_mode == supply_mode)
    if include_bom:
        q = q.options(selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part))
    items = db.scalars(q.order_by(InventoryItem.id.desc())).all()
    pids = [i.id for i in items if i.kind == "PRODUCT"]
    rmap = reserved_product_quantities(db, pids) if pids else {}
    return [{**item_dict(i, include_bom), "reserved_qty": r, "available_qty": max(float(i.stock_qty) - r, 0)} for i in items for r in (rmap.get(i.id, 0) if i.kind == "PRODUCT" else 0,)]


@app.get("/api/health")
def health():
    ready = bool(getattr(app.state, "database_ready", False))
    if ready:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError:
            ready = False
            app.state.database_ready = False
    payload = {"status": "ok" if ready else "degraded", "service": "lite-erp", "database": "ready" if ready else "unavailable"}
    return payload if ready else JSONResponse(status_code=503, content=payload)


@app.get("/api/events")
async def data_change_events(request: Request):
    queue = change_events.subscribe(client_ip(request))
    async def stream():
        try:
            yield "retry: 3000\n\n"
            while not await request.is_disconnected():
                try:
                    yield f"event: data-change\ndata: {await asyncio.wait_for(queue.get(), timeout=20)}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            change_events.unsubscribe(queue)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/version")
def data_version(db: Session = Depends(get_db)):
    return {"version": int(db.scalar(select(func.max(OperationLog.id))) or 0), "epoch": safe_read_data_epoch(db) or 0}


@app.get("/api/notifications")
def list_realtime_notifications(after_id: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100), db: Session = Depends(get_db)):
    return list_notifications(db, after_id=after_id, limit=limit)


REGISTER_MAX_SUCCESS_PER_HOUR = 5


def _public_register_allowed() -> bool:
    return os.getenv("ERP_ALLOW_PUBLIC_REGISTER", "1").strip().lower() not in {"0", "false", "no"}


def _default_register_role() -> str:
    return "VIEWER" if os.getenv("ERP_DEFAULT_REGISTER_ROLE", "OPERATOR").strip().upper() == "VIEWER" else "OPERATOR"


@app.get("/api/v1/auth/status")
def auth_status(db: Session = Depends(get_db)):
    cnt = db.scalar(select(func.count()).select_from(User)) or 0
    return {"code": 0, "data": {"initialized": cnt > 0, "registration_open": (cnt == 0) or _public_register_allowed()}, "message": "success"}


@app.post("/api/v1/auth/register", status_code=201)
def register(payload: RegisterPayload, request: Request, db: Session = Depends(get_db)):
    if looks_like_bot(request) or payload.website.strip():
        raise HTTPException(403, "请求被拒绝")
    if not password_strength_ok(payload.password):
        raise HTTPException(400, "密码强度不足：需 8 位以上且同时包含字母与数字")
    ip = client_ip(request)[:64]
    recent = db.scalar(select(func.count()).select_from(AuthAttempt).where(
        AuthAttempt.ip_address == ip, AuthAttempt.action == "register",
        AuthAttempt.success.is_(True), AuthAttempt.created_at >= datetime.now() - timedelta(hours=1),
    )) or 0
    if int(recent) >= REGISTER_MAX_SUCCESS_PER_HOUR:
        raise HTTPException(429, "同一来源注册账号过于频繁，请稍后再试")
    uname = payload.username.strip()
    locked = bool(db.scalar(text("SELECT GET_LOCK('erp_register', 5)"))) if (db.bind is not None and db.bind.dialect.name == "mysql") else False
    try:
        cnt = db.scalar(select(func.count()).select_from(User)) or 0
        if cnt > 0 and not _public_register_allowed():
            raise HTTPException(403, "公开注册已关闭，请联系管理员创建账号")
        role = "ADMIN" if cnt == 0 else _default_register_role()
        if db.scalar(select(User.id).where(User.username == uname)):
            raise HTTPException(409, "用户名已被注册")
        user = User(username=uname, password_hash=hash_password(payload.password), display_name=payload.display_name.strip() or uname, role=role, active=True, must_change_password=False)
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "用户名已被注册")
        db.refresh(user)
    finally:
        if locked:
            db.execute(text("SELECT RELEASE_LOCK('erp_register')"))
            db.commit()
    record_auth_attempt(db, ip, "register", user.username, True)
    tok = create_access_token(user.id, user.username, user.role, user.display_name or user.username, token_version=int(user.token_version or 0))
    return {"code": 0, "data": {"token": tok, "username": user.username, "display_name": user.display_name, "role": user.role, "is_first_admin": role == "ADMIN"}, "message": "success"}


@app.post("/api/v1/auth/login")
def login(payload: LoginPayload, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    if looks_like_bot(request):
        record_auth_attempt(db, ip, "login", payload.username, False)
        raise HTTPException(403, "请求被拒绝")
    if auth_rate_limited(db, ip, "login"):
        raise HTTPException(429, "尝试次数过多，请稍后再试")
    user = db.scalar(select(User).where(User.username == payload.username.strip(), User.active.is_(True)))
    if user and verify_password(payload.password, user.password_hash):
        if not password_strength_ok(payload.password) and not user.must_change_password:
            user.must_change_password = True
            db.commit()
        record_auth_attempt(db, ip, "login", user.username, True)
        tok = create_access_token(user.id, user.username, user.role, user.display_name or user.username, token_version=int(user.token_version or 0))
        return {"code": 0, "data": {"token": tok, "username": user.username, "display_name": user.display_name or user.username, "role": user.role, "must_change_password": bool(user.must_change_password)}, "message": "success"}
    creds = emergency_admin_credentials()
    if creds and matches_emergency_admin(payload.username, payload.password, creds):
        db.add(OperationLog(username=creds[0][:120], action="应急管理员登录", target="/api/v1/auth/login", method="POST", path="/api/v1/auth/login", ip_address=ip[:64], status="SUCCESS", detail="Break-glass 应急管理员通过环境变量凭据登录"))
        db.commit()
        record_auth_attempt(db, ip, "login", creds[0], True)
        tok = create_access_token(0, creds[0], "ADMIN", "应急管理员", ttl_seconds=EMERGENCY_TOKEN_TTL_SECONDS)
        return {"code": 0, "data": {"token": tok, "username": creds[0], "display_name": "应急管理员", "role": "ADMIN"}, "message": "success"}
    record_auth_attempt(db, ip, "login", payload.username, False)
    raise HTTPException(401, "用户名或密码错误")


@app.post("/api/v1/auth/change-password")
def change_password(payload: ChangePasswordPayload, request: Request, db: Session = Depends(get_db)):
    tp = require_user(request)
    uid = int(tp.get("sub", "0") or 0)
    if uid <= 0:
        raise HTTPException(403, "应急管理员请通过环境变量配置凭据，不支持在线改密")
    user = db.get(User, uid)
    if not user or not user.active:
        raise HTTPException(401, "登录状态无效，请重新登录")
    try:
        tv = int(tp.get("tv", 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(401, "登录状态无效，请重新登录")
    if tv != int(user.token_version or 0):
        raise HTTPException(401, "登录状态已失效，请重新登录")
    if not verify_password(payload.old_password, user.password_hash):
        raise HTTPException(400, "原密码错误")
    if not password_strength_ok(payload.new_password):
        raise HTTPException(400, "新密码强度不足：需 8 位以上且同时包含字母与数字")
    if payload.old_password == payload.new_password:
        raise HTTPException(400, "新密码不能与原密码相同")
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    user.token_version = int(user.token_version or 0) + 1
    db.commit()
    new_tok = create_access_token(user.id, user.username, user.role, user.display_name or user.username, token_version=int(user.token_version or 0))
    _set_audit(request, target=user.username, summary="用户修改自身登录密码并使旧会话失效")
    return JSONResponse(content={"code": 0, "data": {"ok": True, "token": new_tok}, "message": "success"}, headers={"X-Refreshed-Token": new_tok})


def navigation_config_dict(user: User) -> dict:
    try:
        v = json.loads(user.navigation_config or "{}")
    except (TypeError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}


def permissions_for_role(role: str) -> list[str]:
    p = ["business:read"]
    if role in {"OPERATOR", "ADMIN"}:
        p.append("business:write")
    if role == "ADMIN":
        p.append("system:admin")
    return p


@app.get("/api/v1/users/me")
def current_user(request: Request, db: Session = Depends(get_db)):
    tok = extract_token(request)
    if not tok:
        raise HTTPException(401, "未登录")
    try:
        payload = verify_token(tok)
    except HTTPException as error:
        raise HTTPException(401, "登录状态无效，请重新登录") from error
    uid = int(payload.get("sub", "0"))
    if uid > 0:
        user = load_user(db, uid)
        if user:
            return {"code": 0, "data": {"username": user.username, "display_name": user.display_name or user.username, "role": user.role, "roles": [user.role], "permissions": permissions_for_role(user.role), "must_change_password": bool(user.must_change_password), "navigation_config": navigation_config_dict(user)}, "message": "success"}
        raise HTTPException(401, "登录状态无效，请重新登录")
    if payload.get("role") == "ADMIN" and emergency_token_still_valid(payload):
        return {"code": 0, "data": {"username": payload.get("username", ""), "display_name": payload.get("display_name", ""), "role": "ADMIN", "roles": ["ADMIN"], "permissions": permissions_for_role("ADMIN"), "must_change_password": False, "navigation_config": {}}, "message": "success"}
    raise HTTPException(401, "登录状态无效，请重新登录")


@app.put("/api/v1/users/me/navigation")
def update_my_navigation(payload: NavigationSettingsPayload, request: Request, db: Session = Depends(get_db)):
    tok = require_user(request)
    uid = int(tok.get("sub", "0") or 0)
    if uid <= 0:
        raise HTTPException(403, "应急管理员不保存个人导航设置")
    user = db.get(User, uid)
    if user is None or not user.active:
        raise HTTPException(401, "登录状态无效，请重新登录")
    cfg = payload.model_dump()
    enc = json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))
    if len(enc) > 3800:
        raise HTTPException(422, "导航设置过大，请减少自定义项目")
    user.navigation_config = enc
    db.commit()
    _set_audit(request, target=user.username, summary="用户更新个人侧栏顺序与显示项")
    return {"ok": True, "navigation_config": cfg}


@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db)):
    def _compute():
        active, reg = InventoryItem.active.is_(True), InventoryItem.kind.in_(["PART", "PRODUCT"])
        part_c, prod_c, low_c, inv_val = db.execute(select(
            func.coalesce(func.sum(case((InventoryItem.kind == "PART", 1), else_=0)), 0),
            func.coalesce(func.sum(case((InventoryItem.kind == "PRODUCT", 1), else_=0)), 0),
            func.coalesce(func.sum(case((InventoryItem.stock_qty < InventoryItem.min_stock, 1), else_=0)), 0),
            func.coalesce(func.sum(InventoryItem.stock_qty * InventoryItem.cost_price), 0),
        ).where(active, reg)).one()
        pending_orders = db.scalar(select(func.count()).select_from(SalesOrder).where(SalesOrder.status.in_(["DRAFT", "CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP", "PARTIALLY_SHIPPED"]))) or 0
        recent_txs = db.scalars(select(StockTransaction).options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item), selectinload(StockTransaction.related_order), selectinload(StockTransaction.related_production_run)).order_by(StockTransaction.occurred_at.desc()).limit(6)).all()
        low_items = db.scalars(select(InventoryItem).where(active, reg, InventoryItem.stock_qty < InventoryItem.min_stock).order_by(InventoryItem.stock_qty).limit(8)).all()
        pending_rows = db.scalars(select(SalesOrder).where(SalesOrder.status.in_(["CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP", "PARTIALLY_SHIPPED"])).options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)).order_by(SalesOrder.required_date, SalesOrder.order_date, SalesOrder.id)).all()
        prod_todos = production_demand_summary(db)
        purch_todos = purchase_requirement_summary(db, demands=prod_todos)
        wfs = order_workflows_batch(db, pending_rows)
        ship_todos = [{"order_id": o.id, "order_no": o.order_no, "customer_name": o.customer_name, "required_date": (o.required_date or o.order_date).isoformat(), "lines": wf["product_lines"]} for o in pending_rows for wf in (wfs[o.id],) if wf["ready_to_ship"] and any(r["remaining_quantity"] > 0 for r in wf["product_lines"])]
        return {
            "metrics": {"parts": part_c, "products": prod_c, "low_stock": low_c, "pending_orders": pending_orders, "inventory_value": inv_val},
            "recent_transactions": [transaction_dict(tx) for tx in recent_txs],
            "low_stock_items": [item_dict(i) for i in low_items[:8]],
            "todos": {"purchase": purch_todos, "production": prod_todos, "shipping": ship_todos},
        }
    return cached_read(db, ("dashboard",), _compute)


@app.get("/api/parts")
def parts(keyword: str = "", stock_status: StockStatus | None = None, supply_mode: Literal["STOCK", "BUY_TO_ORDER"] | None = None, db: Session = Depends(get_db)):
    return list_items(db, "PART", keyword, stock_status=stock_status, supply_mode=supply_mode)


@app.post("/api/parts", status_code=201)
def create_part(payload: PartPayload, db: Session = Depends(get_db)):
    ensure_sku_available(db, payload.sku)
    item = InventoryItem(kind="PART", sale_price=0, stock_qty=0, **payload.model_dump())
    item.sku = item.sku.upper()
    db.add(item); db.commit(); db.refresh(item)
    return item_dict(item)


@app.put("/api/parts/{item_id}")
def update_part(item_id: int, payload: PartPayload, db: Session = Depends(get_db)):
    item = find_item(db, item_id, "PART")
    ensure_sku_available(db, payload.sku, item_id)
    for k, v in payload.model_dump().items():
        setattr(item, k, v)
    item.sku = item.sku.upper()
    db.commit()
    return item_dict(item)


@app.delete("/api/parts/{item_id}")
def delete_part(item_id: int, db: Session = Depends(get_db)):
    item = lock_active_item(db, item_id, "PART")
    if db.scalar(select(ProductBomItem.id).join(InventoryItem, InventoryItem.id == ProductBomItem.product_id).where(ProductBomItem.part_id == item_id, InventoryItem.active.is_(True)).limit(1)):
        raise HTTPException(409, "该零件已用于产品 BOM，不能停用")
    if float(item.stock_qty or 0) != 0:
        raise HTTPException(409, f"该零件库存余量为 {float(item.stock_qty)}，不能停用")
    if (db.scalar(select(func.count(PurchaseCommitment.id)).where(PurchaseCommitment.part_id == item_id, PurchaseCommitment.status == "PLANNED")) or 0) > 0:
        raise HTTPException(409, "该零件有未到货的采购预计，不能停用")
    item.active = False; db.commit()
    return {"ok": True}


@app.get("/api/samples")
def samples(keyword: str = "", db: Session = Depends(get_db)):
    q = select(InventoryItem).where(InventoryItem.kind == "PRODUCT", InventoryItem.active.is_(True))
    if keyword.strip():
        q = q.where(_kw_filter(keyword, InventoryItem.sku, InventoryItem.name, InventoryItem.spec))
    return [item_dict(p) for p in db.scalars(q.order_by(InventoryItem.sku)).all()]


@app.put("/api/samples/{item_id}")
def update_sample(item_id: int, payload: SamplePayload, db: Session = Depends(get_db)):
    product = lock_active_item(db, item_id, "PRODUCT")
    delta = payload.stock_qty - int(product.sample_stock_qty or 0)
    product.sample_stock_qty = payload.stock_qty
    if delta:
        tx = StockTransaction(transaction_no=serial("ST", db), transaction_type="SAMPLE_ADJUST", notes=f"{product.name} 样品库存调整为 {payload.stock_qty} {product.unit}")
        db.add(tx); db.flush()
        db.add(StockTransactionItem(transaction_id=tx.id, item_id=product.id, quantity_change=delta, unit_cost=0, inventory_bucket="SAMPLE", affects_primary_stock=False))
    db.commit(); db.refresh(product)
    return item_dict(product)


@app.get("/api/products")
def products(keyword: str = "", stock_status: StockStatus | None = None, bom_status: BomStatus | None = None, db: Session = Depends(get_db)):
    return list_items(db, "PRODUCT", keyword, True, stock_status, bom_status)


def save_product(db: Session, payload: ProductPayload, product: InventoryItem | None = None) -> InventoryItem:
    acquire_planner_lock(db)
    ensure_sku_available(db, payload.sku, product.id if product else None)
    if product and product.requires_external_processing and not payload.requires_external_processing and (int(product.semi_finished_qty or 0) + int(product.processing_qty or 0) > 0):
        raise HTTPException(409, "该产品仍有半成品或外协在途，不能关闭外协工序")
    pids = [l.part_id for l in payload.components]
    if product and product.id in pids:
        raise HTTPException(400, "BOM 中不能包含产品自身作为零件")
    if product:
        old_bom = sorted((int(c.part_id), round(float(c.quantity), 6)) for c in product.bom_components)
        new_bom = sorted((int(c.part_id), round(float(c.quantity), 6)) for c in payload.components)
        if old_bom != new_bom and db.scalar(select(ProductionRun.id).where(ProductionRun.product_id == product.id, ProductionRun.status == "RUNNING").limit(1)):
            raise HTTPException(409, "该产品有正在生产中的批次，不能修改 BOM")
    pq = _for_update(select(InventoryItem).where(InventoryItem.id.in_(pids), InventoryItem.kind == "PART", InventoryItem.active.is_(True)).order_by(InventoryItem.id), db)
    parts_map = {p.id: p for p in db.scalars(pq).all()} if pids else {}
    if len(parts_map) != len(pids):
        raise HTTPException(400, "BOM 中包含无效零件")
    vals = payload.model_dump(exclude={"components"})
    if not payload.requires_external_processing:
        vals["external_process_name"] = ""
    if product is None:
        product = InventoryItem(kind="PRODUCT", stock_qty=0, **vals)
        db.add(product); db.flush()
    else:
        for k, v in vals.items():
            setattr(product, k, v)
        product.bom_components.clear(); db.flush()
    product.sku = product.sku.upper()
    product.bom_components = [ProductBomItem(part_id=l.part_id, quantity=l.quantity) for l in payload.components]
    db.flush(); recalculate_production_plan(db); db.commit()
    return db.scalar(select(InventoryItem).where(InventoryItem.id == product.id).options(selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)))


@app.post("/api/products", status_code=201)
def create_product(payload: ProductPayload, db: Session = Depends(get_db)):
    try:
        return item_dict(save_product(db, payload), True)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "产品数据冲突")


@app.put("/api/products/{item_id}")
def update_product(item_id: int, payload: ProductPayload, db: Session = Depends(get_db)):
    p = db.scalar(select(InventoryItem).where(InventoryItem.id == item_id).options(selectinload(InventoryItem.bom_components)))
    if not p or p.kind != "PRODUCT" or not p.active:
        raise HTTPException(404, "产品不存在")
    return item_dict(save_product(db, payload, p), True)


@app.delete("/api/products/{item_id}")
def delete_product(item_id: int, db: Session = Depends(get_db)):
    p = lock_active_item(db, item_id, "PRODUCT")
    if db.scalar(select(SalesOrderItem.id).where(SalesOrderItem.product_id == item_id).limit(1)):
        raise HTTPException(409, "该产品已有客单记录，不能停用")
    nz = {k: v for k, v in (("库存", float(p.stock_qty or 0)), ("半成品", float(p.semi_finished_qty or 0)), ("外协在制", float(p.processing_qty or 0)), ("样品库存", float(p.sample_stock_qty or 0))) if abs(v) > 1e-9}
    if nz:
        raise HTTPException(409, f"该产品仍有库存（{', '.join(f'{k}={v}' for k, v in nz.items())}），不能停用")
    if (db.scalar(select(func.count(ProductionRun.id)).where(ProductionRun.product_id == item_id, ProductionRun.status.in_(["PLANNED", "RUNNING"]))) or 0) > 0:
        raise HTTPException(409, "该产品有未完成的生产工单，不能停用")
    if (db.scalar(select(func.count(ExternalProcessingBatch.id)).where(ExternalProcessingBatch.product_id == item_id, ExternalProcessingBatch.status.in_(["SENT", "PARTIALLY_RETURNED"]))) or 0) > 0:
        raise HTTPException(409, "该产品有未回厂的外协批次，不能停用")
    p.active = False; db.commit()
    return {"ok": True}


def document_number_rule_dict(r: DocumentNumberRule) -> dict:
    return {"document_type": r.document_type, "label": DEFAULT_DOCUMENT_RULES[r.document_type][0], "prefix": r.prefix, "next_number": r.next_number, "digits": r.digits, "preview": f"{r.prefix}{int(r.next_number):0{int(r.digits)}d}", "updated_at": r.updated_at.isoformat()}


def ensure_document_number_rules(db: Session) -> list[DocumentNumberRule]:
    rows = {r.document_type: r for r in db.scalars(select(DocumentNumberRule)).all()}
    created = False
    for dt, (_, pfx) in DEFAULT_DOCUMENT_RULES.items():
        if dt not in rows:
            row = DocumentNumberRule(document_type=dt, prefix=pfx, next_number=1, digits=6)
            db.add(row); rows[dt] = row; created = True
    if created:
        db.commit()
    return [rows[k] for k in DEFAULT_DOCUMENT_RULES]


@app.get("/api/system/document-numbering")
def document_numbering_settings(db: Session = Depends(get_db)):
    return [document_number_rule_dict(r) for r in ensure_document_number_rules(db)]


@app.put("/api/system/document-numbering")
def update_document_numbering_settings(payload: DocumentNumberSettingsPayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    rows = {r.document_type: r for r in db.scalars(select(DocumentNumberRule).with_for_update()).all()}
    for inc in payload.rules:
        r = rows.get(inc.document_type)
        if r is None:
            r = DocumentNumberRule(document_type=inc.document_type)
            db.add(r); rows[inc.document_type] = r
        avail, _ = next_available_document_number(db, inc.document_type, inc.prefix, inc.next_number, inc.digits)
        r.prefix, r.next_number, r.digits = inc.prefix, avail, inc.digits
    db.commit()
    _set_audit(request, target="单据编号", summary="管理员更新业务单号前缀、位数与待用号码")
    return [document_number_rule_dict(rows[k]) for k in DEFAULT_DOCUMENT_RULES]


@app.get("/api/system/role-permissions")
def role_permissions():
    return [
        {"role": "VIEWER", "label": "只读", "read": True, "business_write": False, "system_admin": False, "description": "查看业务数据、报表、单据和日志；不能新增、修改或审核。"},
        {"role": "OPERATOR", "label": "操作员", "read": True, "business_write": True, "system_admin": False, "description": "执行接单、采购、排产、出入库、完工与收款；不能管理用户、备份和系统级规则。"},
        {"role": "ADMIN", "label": "管理员", "read": True, "business_write": True, "system_admin": True, "description": "拥有全部业务权限，并可管理用户、备份、编号规则和全局参数。"},
    ]


def _get_or_create_setting(db: Session, line_count: int | None = None) -> tuple[ProductionSetting, bool]:
    row = db.get(ProductionSetting, 1)
    if row is None:
        row = ProductionSetting(id=1, **({"line_count": line_count} if line_count is not None else {}))
        db.add(row)
        return row, True
    return row, False


def production_settings_dict(s: ProductionSetting) -> dict:
    return {"line_count": s.line_count, "schedule_auto_snap": s.schedule_auto_snap, "working_weekdays": s.working_weekdays or "1,2,3,4,5", "updated_at": s.updated_at.isoformat()}


@app.get("/api/system/production-settings")
def production_settings(db: Session = Depends(get_db)):
    row, created = _get_or_create_setting(db, line_count=1)
    if created:
        db.commit(); db.refresh(row)
    return production_settings_dict(row)


@app.put("/api/system/production-settings")
def update_production_settings(payload: ProductionSettingsPayload, db: Session = Depends(get_db)):
    row, _ = _get_or_create_setting(db)
    row.line_count, row.schedule_auto_snap, row.working_weekdays = payload.line_count, payload.schedule_auto_snap, (payload.working_weekdays.strip() or "1,2,3,4,5")
    db.flush(); recalculate_production_plan(db); db.commit(); db.refresh(row)
    return production_settings_dict(row)


def print_settings_dict(s: ProductionSetting) -> dict:
    return {"paper_preset": s.print_paper_preset, "width_mm": s.print_width_mm, "height_mm": s.print_height_mm, "header_mode": s.print_header_mode or "none", "company_name": s.print_company_name or "", "logo": s.print_logo or "", "updated_at": s.updated_at.isoformat()}


@app.get("/api/system/print-settings")
def print_settings(db: Session = Depends(get_db)):
    row, created = _get_or_create_setting(db)
    if created:
        db.commit(); db.refresh(row)
    return print_settings_dict(row)


@app.put("/api/system/print-settings")
def update_print_settings(payload: PrintSettingsPayload, db: Session = Depends(get_db)):
    row, _ = _get_or_create_setting(db)
    logo = payload.logo.strip()
    if logo and not logo.lower().startswith(("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/jpg;base64,", "data:image/webp;base64,", "data:image/gif;base64,")):
        raise HTTPException(400, "仅支持 PNG/JPEG/WebP/GIF 格式的图片 Logo")
    row.print_paper_preset, row.print_width_mm, row.print_height_mm = payload.paper_preset, round(payload.width_mm, 1), round(payload.height_mm, 1)
    row.print_header_mode, row.print_company_name, row.print_logo = payload.header_mode, payload.company_name.strip(), logo
    db.commit(); db.refresh(row)
    return print_settings_dict(row)


def calendar_exception_dict(r: ProductionCalendarException) -> dict:
    return {"id": r.id, "exception_date": r.exception_date.isoformat(), "is_working_day": r.is_working_day, "note": r.note, "created_at": r.created_at.isoformat()}


@app.get("/api/system/calendar/exceptions")
def list_calendar_exceptions(db: Session = Depends(get_db)):
    return [calendar_exception_dict(r) for r in db.scalars(select(ProductionCalendarException).order_by(ProductionCalendarException.exception_date)).all()]


@app.post("/api/system/calendar/exceptions", status_code=201)
def create_calendar_exception(payload: CalendarExceptionPayload, request: Request = None, db: Session = Depends(get_db)):
    if request is not None:
        require_admin(request)
    acquire_planner_lock(db)
    if db.scalar(select(ProductionCalendarException).where(ProductionCalendarException.exception_date == payload.exception_date)):
        raise HTTPException(409, "该日期已有日历例外设置")
    row = ProductionCalendarException(exception_date=payload.exception_date, is_working_day=payload.is_working_day, note=payload.note.strip())
    db.add(row); db.flush(); recalculate_production_plan(db); db.commit(); db.refresh(row)
    return calendar_exception_dict(row)


@app.delete("/api/system/calendar/exceptions/{exception_id}")
def delete_calendar_exception(exception_id: int, request: Request = None, db: Session = Depends(get_db)):
    if request is not None:
        require_admin(request)
    acquire_planner_lock(db)
    row = db.get(ProductionCalendarException, exception_id)
    if not row:
        raise HTTPException(404, "日历例外不存在")
    db.delete(row); db.flush(); recalculate_production_plan(db); db.commit()
    return {"ok": True}


@app.get("/api/production/runs")
def production_runs(status: str | None = None, db: Session = Depends(get_db)):
    return list_production_runs(db, status)


@app.post("/api/production/plan/recalculate")
def recalculate_plan(request: Request = None, db: Session = Depends(get_db)):
    if request is not None:
        require_admin(request)
    acquire_planner_lock(db)
    res = recalculate_production_plan(db)
    db.commit()
    return res


def _active_schedule_condition():
    return or_(ProductionRun.status == "RUNNING", and_(ProductionRun.status == "PLANNED", ProductionRun.schedule_locked.is_(True)))


def _load_run_for_update(db: Session, run_id: int, with_bom: bool = True) -> ProductionRun:
    opts = [selectinload(ProductionRun.allocations)]
    if with_bom:
        opts += [selectinload(ProductionRun.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part), selectinload(ProductionRun.material_reservations)]
    run = db.scalar(_for_update(select(ProductionRun).where(ProductionRun.id == run_id).options(*opts), db))
    if not run:
        raise HTTPException(404, "生产批次不存在")
    return run


def _check_schedule_slots(
    db: Session, product_id: int, line_slot: int, p_start: datetime, p_end: datetime, mold_count: int,
    exclude_run_id: int | None = None, preferred_mold: int | None = None,
    line_msg: str = "该生产位在所选时间段已有确认排期", mold_msg: str = "该产品在所选时间段没有可用模具",
) -> int:
    excl = [ProductionRun.id != exclude_run_id] if exclude_run_id is not None else []
    overlap = [*excl, _active_schedule_condition(), ProductionRun.planned_start_at < p_end, ProductionRun.planned_end_at > p_start]
    if db.scalar(select(ProductionRun.id).where(*overlap, ProductionRun.line_slot == line_slot).limit(1)):
        raise HTTPException(409, line_msg)
    busy = set(db.scalars(select(ProductionRun.mold_slot).where(*overlap, ProductionRun.product_id == product_id)).all())
    mc = max(int(mold_count or 1), 1)
    order = ([preferred_mold] if preferred_mold is not None else []) + [s for s in range(1, mc + 1) if s != preferred_mold]
    chosen = next((s for s in order if s not in busy), None)
    if chosen is None:
        raise HTTPException(409, mold_msg)
    return chosen


def _settle_run_output(db: Session, run: ProductionRun, qualified: int, scrap: int, unit_cost: float, occurred_at: datetime, notes: str) -> StockTransaction | None:
    ext = bool(run.product.requires_external_processing)
    tx = None
    if qualified > 0:
        tx = create_transaction(db, "SEMI_FINISHED_IN" if ext else "ASSEMBLY_IN", [(run.product, qualified, round(unit_cost, 2))], notes, related_production_run_id=run.id, occurred_at=occurred_at, apply_inventory=not ext)
        if ext:
            run.product.semi_finished_qty = int(run.product.semi_finished_qty or 0) + qualified
    run.produced_quantity, run.scrap_quantity, run.actual_end_at = qualified, scrap, occurred_at
    rem = qualified
    for a in sorted(run.allocations, key=lambda r: r.sequence):
        f = min(int(a.quantity), rem)
        if f <= 0:
            db.delete(a); continue
        a.quantity, a.estimated_completion_at = f, occurred_at
        rem -= f
    if not ext:
        rebalance_product_reservations(db, {run.product_id})
    return tx


@app.post("/api/production/runs/manual", status_code=201)
def create_manual_production_run(payload: ManualProductionRunPayload, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    product = lock_active_item(db, payload.product_id, "PRODUCT")
    cap = int(product.daily_capacity or 0)
    if cap <= 0:
        raise HTTPException(409, "该产品未配置单机日产能，请先在产品目录中设置")
    if not product.bom_components:
        raise HTTPException(409, "该产品未配置 BOM，不能创建生产计划")
    settings = db.get(ProductionSetting, 1)
    if payload.line_slot > max(int(settings.line_count if settings else 1), 1):
        raise HTTPException(400, "生产位超出系统设置的可用范围")
    today = date.today()
    if payload.planned_start_date < today:
        raise HTTPException(400, "计划开始日期不能早于今天")
    cal = WorkingCalendar(db)
    p_start = cal.snap_to_working(datetime.now().replace(second=0, microsecond=0) if payload.planned_start_date == today else datetime.combine(payload.planned_start_date, time.min))
    p_end = max(calculate_production_end(db, p_start, payload.planned_quantity, cap, calendar=cal), p_start + timedelta(seconds=60))
    mold_slot = _check_schedule_slots(db, product.id, payload.line_slot, p_start, p_end, product.mold_count, line_msg="该生产位在所选日期已有确认排期", mold_msg="该产品在所选日期没有可用模具")
    run = ProductionRun(
        run_no=serial("PR", db), product_id=product.id, line_slot=payload.line_slot, mold_slot=mold_slot,
        planned_quantity=payload.planned_quantity, produced_quantity=0, planned_start_at=p_start, planned_end_at=p_end,
        effective_daily_capacity=cap, schedule_locked=True, source_type="REPLENISHMENT", notes=payload.notes.strip(),
        status="PLANNED", workflow_version=2,
    )
    db.add(run); db.flush(); recalculate_production_plan(db); db.commit()
    return load_production_run_dict(db, run.id)


@app.put("/api/production/runs/{run_id}/status")
def update_production_run_status(run_id: int, payload: ProductionRunStatusPayload, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    run = _load_run_for_update(db, run_id, with_bom=True)
    cons_tx = in_tx = None
    if payload.status == "RUNNING":
        if run.status != "PLANNED":
            raise HTTPException(409, "只有待生产批次可以开始生产")
        if not run.product.bom_components:
            raise HTTPException(409, "产品未配置 BOM，不能开始生产")
        rmap = {r.part_id: float(r.quantity) for r in run.material_reservations if r.status == "ACTIVE"}
        for c in run.product.bom_components:
            req, res = float(c.quantity) * int(run.planned_quantity), rmap.get(c.part_id, 0.0)
            if res + 1e-9 < req:
                raise HTTPException(409, f"物料 {c.part.sku} {c.part.name} 预留不足：需要 {req:g}，已预留 {res:g}，缺口 {req - res:g}")
        cons_tx = create_transaction(db, "PRODUCTION_OUT", [(c.part, -float(c.quantity) * int(run.planned_quantity), c.part.cost_price) for c in run.product.bom_components], f"生产批次 {run.run_no} 开工领料，BOM 自动出库", related_production_run_id=run.id, occurred_at=datetime.now())
        run.status, run.schedule_locked, run.actual_start_at = "RUNNING", True, datetime.now()
        if run.workflow_version < 2:
            run.workflow_version = 2
        for r in run.material_reservations:
            if r.status == "ACTIVE":
                r.status = "CONSUMED"
    elif payload.status == "CANCELLED":
        if run.status != "PLANNED":
            raise HTTPException(409, "已开工批次请使用终止生产；未开工批次才能直接取消")
        run.status = "CANCELLED"
        for r in run.material_reservations:
            if r.status == "ACTIVE":
                r.status = "RELEASED"
    elif payload.status == "TERMINATED":
        if run.status != "RUNNING":
            raise HTTPException(409, "只有生产中批次可以终止生产")
        if payload.qualified_quantity is None:
            raise HTTPException(400, "终止生产必须填写合格数量")
        qual, scrap = int(payload.qualified_quantity), int(payload.scrap_quantity)
        if qual < 0 or scrap < 0:
            raise HTTPException(400, "合格数量和报废数量不能为负")
        if qual + scrap > int(run.planned_quantity):
            raise HTTPException(400, "合格数量与报废数量之和不能超过计划数量")
        unprod = int(run.planned_quantity) - qual - scrap
        if unprod > 0:
            ic = production_run_issue_unit_costs(db, run.id)
            create_transaction(db, "PRODUCTION_RETURN", [(c.part, float(c.quantity) * unprod, ic.get(c.part_id, c.part.cost_price) or c.part.cost_price) for c in run.product.bom_components], payload.termination_reason or f"生产批次 {run.run_no} 终止退料，未生产 {unprod} 套", related_production_run_id=run.id, occurred_at=datetime.now())
        uc = production_run_net_material_cost(db, run.id) / qual if qual > 0 else float(run.product.cost_price)
        now = datetime.now()
        run.status, run.terminated_at, run.termination_reason = "TERMINATED", now, payload.termination_reason.strip()
        in_tx = _settle_run_output(db, run, qual, scrap, uc, now, f"生产批次 {run.run_no} 终止入库，合格 {qual}、报废 {scrap}")
    recalculate_production_plan(db); db.commit()
    return {"ok": True, "run_id": run_id, "status": run.status, "consumption_transaction_id": cons_tx.id if cons_tx else None, "inbound_transaction_id": in_tx.id if in_tx else None}


@app.get("/api/production/demands")
def production_demands(db: Session = Depends(get_db)):
    return production_demand_summary(db)


@app.get("/api/purchase/requirements")
def purchase_requirements(db: Session = Depends(get_db)):
    return purchase_requirement_summary(db)


def purchase_commitment_dict(r: PurchaseCommitment) -> dict:
    return {"id": r.id, "part_id": r.part_id, "part_sku": r.part.sku, "part_name": r.part.name, "unit": r.part.unit, "quantity": r.quantity, "expected_arrival_at": r.expected_arrival_at.isoformat(), "status": r.status, "supplier_text": r.supplier_text, "notes": r.notes, "created_at": r.created_at.isoformat(), "updated_at": r.updated_at.isoformat()}


@app.get("/api/purchase/commitments")
def list_purchase_commitments(status: str | None = None, db: Session = Depends(get_db)):
    q = select(PurchaseCommitment).options(selectinload(PurchaseCommitment.part))
    if status and status.strip():
        q = q.where(PurchaseCommitment.status == status.strip().upper())
    return [purchase_commitment_dict(r) for r in db.scalars(q.order_by(PurchaseCommitment.expected_arrival_at, PurchaseCommitment.id)).all()]


@app.post("/api/purchase/commitments", status_code=201)
def create_purchase_commitment(payload: PurchaseCommitmentPayload, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    part = lock_active_item(db, payload.part_id, "PART")
    c = PurchaseCommitment(part_id=part.id, quantity=payload.quantity, expected_arrival_at=datetime.combine(payload.expected_arrival_date, time.min), status="PLANNED", supplier_text=payload.supplier_text.strip(), notes=payload.notes.strip())
    db.add(c); db.flush(); recalculate_production_plan(db); db.commit(); db.refresh(c)
    c.part = part
    return purchase_commitment_dict(c)


@app.put("/api/purchase/commitments/{commitment_id}/status")
def update_purchase_commitment_status(commitment_id: int, payload: PurchaseCommitmentStatusPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    c = db.scalar(select(PurchaseCommitment).where(PurchaseCommitment.id == commitment_id).options(selectinload(PurchaseCommitment.part)))
    if not c:
        raise HTTPException(404, "采购到货记录不存在")
    if payload.status not in ({"PLANNED": {"ARRIVED", "CANCELLED"}}.get(c.status, set())):
        raise HTTPException(409, f"采购记录当前状态为 {c.status}，不能变更为 {payload.status}；ARRIVED 和 CANCELLED 为终态")
    if payload.status == "ARRIVED" and payload.receive_stock:
        part = lock_active_item(db, c.part_id, "PART")
        uc = payload.unit_cost if payload.unit_cost is not None else float(part.cost_price or 0)
        tx = create_transaction(db, "PURCHASE_IN", [(part, float(c.quantity), uc)], c.notes or f"采购到货 #{c.id} 自动入库", occurred_at=datetime.now(), counterparty_name=c.supplier_text)
        c.related_transaction_id = tx.id
    c.status = payload.status
    db.flush(); recalculate_production_plan(db)
    if payload.status == "ARRIVED":
        record_submitted_draft(db, request=request, entry_type="PURCHASE_ARRIVAL", title=f"采购到货 #{c.id}（{c.part.name if c.part else ''}）", payload={"commitment_id": c.id, **payload.model_dump(mode="json")}, target_entity_type="PurchaseCommitment", target_entity_id=c.id, undo_snapshot={"commitment_id": c.id, "related_transaction_id": c.related_transaction_id})
    db.commit()
    return purchase_commitment_dict(c)


@app.delete("/api/purchase/commitments/{commitment_id}")
def delete_purchase_commitment(commitment_id: int, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    c = db.get(PurchaseCommitment, commitment_id)
    if not c:
        raise HTTPException(404, "采购到货记录不存在")
    if c.status == "ARRIVED":
        raise HTTPException(409, "已到货的记录不能删除")
    db.delete(c); recalculate_production_plan(db); db.commit()
    return {"ok": True}


@app.post("/api/production/runs/{run_id}/complete", status_code=201)
def complete_production_run(run_id: int, payload: ProductionCompletionPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    run = _load_run_for_update(db, run_id, with_bom=True)
    if run.status not in {"PLANNED", "RUNNING"}:
        raise HTTPException(409, "只有待完工批次可以办理生产入库")
    if not run.product.bom_components:
        raise HTTPException(409, "产品未配置 BOM，不能办理生产入库")
    qual, scrap = int(payload.qualified_quantity), int(payload.scrap_quantity)
    if qual <= 0:
        raise HTTPException(400, "合格数量必须大于 0")
    if scrap < 0:
        raise HTTPException(400, "报废数量不能为负")
    tot = qual + scrap
    occ = datetime.combine(payload.completion_date, time.min)
    direct, prev_st = run.status == "PLANNED", run.status
    prev_allocs = [{"order_item_id": a.order_item_id, "quantity": int(a.quantity), "sequence": int(a.sequence), "estimated_completion_at": a.estimated_completion_at.isoformat() if a.estimated_completion_at else None} for a in run.allocations]
    old_tx_ids = set(db.scalars(select(StockTransaction.id).where(StockTransaction.related_production_run_id == run.id)).all())
    cons_tx = db.scalar(select(StockTransaction).where(StockTransaction.related_production_run_id == run.id, StockTransaction.transaction_type == "PRODUCTION_OUT", StockTransaction.status != "REVERSED").order_by(StockTransaction.id.desc()))
    if cons_tx is None:
        cons_tx = create_transaction(db, "PRODUCTION_OUT", [(c.part, -float(c.quantity) * tot, c.part.cost_price) for c in run.product.bom_components], payload.notes or (f"生产批次 {run.run_no} 完工倒冲" if direct else f"生产批次 {run.run_no} 历史开工领料补记"), related_production_run_id=run.id, occurred_at=occ if direct else (run.actual_start_at or occ))
    elif tot != int(run.planned_quantity):
        var = tot - int(run.planned_quantity)
        ic = production_run_issue_unit_costs(db, run.id) if var < 0 else {}
        create_transaction(db, "PRODUCTION_OUT" if var > 0 else "PRODUCTION_RETURN", [(c.part, -float(c.quantity) * var, c.part.cost_price if var > 0 else (ic.get(c.part_id, c.part.cost_price) or c.part.cost_price)) for c in run.product.bom_components], payload.notes or (f"生产批次 {run.run_no} 超产补领" if var > 0 else f"生产批次 {run.run_no} 少产退料"), related_production_run_id=run.id, occurred_at=occ)
    if direct:
        c_by_p = {c.part_id: float(c.quantity) * tot for c in run.product.bom_components}
        for r in run.material_reservations:
            if r.status == "ACTIVE":
                r.quantity, r.status = c_by_p.get(r.part_id, 0.0), "CONSUMED"
        run.actual_start_at = occ
    ext = bool(run.product.requires_external_processing)
    net_mc = production_run_net_material_cost(db, run.id)
    unit_c = net_mc / qual if qual > 0 else float(run.product.cost_price)
    run.status = "COMPLETED"
    in_tx = _settle_run_output(db, run, qual, scrap, unit_c, occ, payload.notes or (f"生产批次 {run.run_no} 半成品入库，待{run.product.external_process_name}" if ext else f"生产批次 {run.run_no} 完工入库"))
    plan = recalculate_production_plan(db)
    db.flush()
    new_txs = [int(i) for i in db.scalars(select(StockTransaction.id).where(StockTransaction.related_production_run_id == run.id).order_by(StockTransaction.id.desc())).all() if i not in old_tx_ids]
    record_submitted_draft(db, request=request, entry_type="PRODUCTION_COMPLETE", title=f"生产完工 {run.run_no}（{run.product.name}）", payload={"run_id": run.id, **payload.model_dump(mode="json")}, target_entity_type="ProductionRun", target_entity_id=run.id, undo_snapshot={"run_id": run.id, "created_transaction_ids": new_txs, "prev_status": prev_st, "prev_allocations": prev_allocs})
    db.commit()
    return {"transaction_id": in_tx.id, "consumption_transaction_id": cons_tx.id, "run_id": run.id, "planned_quantity": run.planned_quantity, "qualified_quantity": qual, "scrap_quantity": scrap, "excess_quantity": max(tot - int(run.planned_quantity), 0), "net_material_cost": round(net_mc, 2), "finished_unit_cost": round(unit_c, 2), "inventory_bucket": "SEMI_FINISHED" if ext else "FINISHED", "plan": plan}


def external_batch_dict(b: ExternalProcessingBatch) -> dict:
    scrap = int(getattr(b, "scrap_quantity", 0) or 0)
    return {"id": b.id, "batch_no": b.batch_no, "product_id": b.product_id, "product_sku": b.product.sku, "product_name": b.product.name, "unit": b.product.unit, "process_name": b.process_name_snapshot, "supplier": b.supplier, "quantity": b.quantity, "returned_quantity": b.returned_quantity, "scrap_quantity": scrap, "remaining_quantity": max(b.quantity - b.returned_quantity - scrap, 0), "status": b.status, "notes": b.notes, "sent_at": b.sent_at.isoformat(), "expected_return_at": b.expected_return_at.isoformat() if b.expected_return_at else None, "processing_cost": float(b.processing_cost or 0), "returned_at": b.returned_at.isoformat() if b.returned_at else None}


@app.get("/api/external-processing")
def external_processing(db: Session = Depends(get_db)):
    prods = db.scalars(select(InventoryItem).where(InventoryItem.kind == "PRODUCT", InventoryItem.active.is_(True), InventoryItem.requires_external_processing.is_(True)).order_by(InventoryItem.sku)).all()
    batches = db.scalars(select(ExternalProcessingBatch).options(selectinload(ExternalProcessingBatch.product)).order_by(ExternalProcessingBatch.sent_at.desc(), ExternalProcessingBatch.id.desc())).all()
    return {"products": [item_dict(p) for p in prods], "batches": [external_batch_dict(b) for b in batches]}


@app.post("/api/external-processing/send", status_code=201)
def send_external_processing(payload: ExternalProcessingSendPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    product = lock_active_item(db, payload.product_id, "PRODUCT")
    if not product.requires_external_processing or not product.external_process_name:
        raise HTTPException(409, "该产品未配置外协工序")
    if int(product.semi_finished_qty or 0) < payload.quantity:
        raise HTTPException(409, f"{product.name} 半成品不足，当前 {int(product.semi_finished_qty or 0)} {product.unit}")
    occ = datetime.combine(payload.occurred_date, time.min)
    ld = int(payload.lead_days or 0) or int(product.default_external_lead_days or 0)
    if payload.expected_return_at is not None:
        exp = payload.expected_return_at.astimezone().replace(tzinfo=None) if payload.expected_return_at.tzinfo else payload.expected_return_at
    else:
        exp = occ + timedelta(days=ld) if ld > 0 else None
    out_tx = create_transaction(db, "PROCESS_OUT", [(product, -payload.quantity, latest_semi_finished_unit_cost(db, product.id, product.cost_price))], payload.notes or f"{product.external_process_name}外协送出", occurred_at=occ, counterparty_name=payload.supplier, apply_inventory=False)
    product.semi_finished_qty = int(product.semi_finished_qty or 0) - payload.quantity
    product.processing_qty = int(product.processing_qty or 0) + payload.quantity
    batch = ExternalProcessingBatch(batch_no=serial("EP", db), product_id=product.id, process_name_snapshot=product.external_process_name, supplier=payload.supplier.strip(), quantity=payload.quantity, outbound_transaction_id=out_tx.id, notes=payload.notes.strip(), sent_at=occ, expected_return_at=exp, processing_cost=round(float(payload.processing_cost or 0), 2))
    db.add(batch); db.flush(); plan = recalculate_production_plan(db)
    record_submitted_draft(db, request=request, entry_type="EXTERNAL_SEND", title=f"外协送出 {batch.batch_no}（{product.name}）", payload=payload.model_dump(mode="json"), target_entity_type="ExternalProcessingBatch", target_entity_id=batch.id, undo_snapshot={"batch_id": batch.id})
    db.commit(); db.refresh(batch); batch.product = product
    return {**external_batch_dict(batch), "plan": plan}


@app.post("/api/external-processing/{batch_id}/return", status_code=201)
def return_external_processing(batch_id: int, payload: ExternalProcessingReturnPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    batch = db.scalar(_for_update(select(ExternalProcessingBatch).where(ExternalProcessingBatch.id == batch_id).options(selectinload(ExternalProcessingBatch.product)), db))
    if not batch:
        raise HTTPException(404, "外协批次不存在")
    lock_active_item(db, batch.product_id, "PRODUCT")
    gq, sq = int(payload.quantity or 0), int(payload.scrap_quantity or 0)
    tot = gq + sq
    rem = max(batch.quantity - batch.returned_quantity - int(batch.scrap_quantity or 0), 0)
    if tot > rem:
        raise HTTPException(409, f"本批次最多还能处理 {rem} {batch.product.unit}")
    if int(batch.product.processing_qty or 0) < tot:
        raise HTTPException(409, "产品外协在途数量异常，请刷新后重试")
    occ = datetime.combine(payload.occurred_date, time.min)
    in_tx = None
    if gq > 0:
        ol = db.scalar(select(StockTransactionItem).where(StockTransactionItem.transaction_id == batch.outbound_transaction_id).limit(1))
        semi_uc = float(ol.unit_cost) if (ol and ol.unit_cost is not None) else float(batch.product.cost_price)
        per_proc = float(batch.processing_cost or 0) / max(int(batch.quantity), 1)
        ret_uc = round((tot * (semi_uc + per_proc)) / gq, 2)
        in_tx = create_transaction(db, "PROCESS_RETURN_IN", [(batch.product, gq, ret_uc)], payload.notes or f"{batch.process_name_snapshot}外协回厂", occurred_at=occ, counterparty_name=batch.supplier)
    prev_st, prev_ra = batch.status, batch.returned_at.isoformat() if batch.returned_at else None
    batch.product.processing_qty = int(batch.product.processing_qty or 0) - tot
    batch.returned_quantity += gq
    batch.scrap_quantity = int(batch.scrap_quantity or 0) + sq
    batch.status = "RETURNED" if (batch.returned_quantity + int(batch.scrap_quantity or 0)) >= batch.quantity else "PARTIALLY_RETURNED"
    batch.returned_at = occ
    if gq > 0:
        rebalance_product_reservations(db, {batch.product_id})
    plan = recalculate_production_plan(db)
    record_submitted_draft(db, request=request, entry_type="EXTERNAL_RETURN", title=f"外协回厂 {batch.batch_no}（合格 {gq}/损耗 {sq}）", payload={"batch_id": batch.id, **payload.model_dump(mode="json")}, target_entity_type="ExternalProcessingBatch", target_entity_id=batch.id, undo_snapshot={"batch_id": batch.id, "good_qty": gq, "scrap_qty": sq, "transaction_id": in_tx.id if in_tx else None, "prev_status": prev_st, "prev_returned_at": prev_ra})
    db.commit()
    return {"batch": external_batch_dict(batch), "transaction_id": in_tx.id if in_tx else None, "plan": plan}


@app.put("/api/production/runs/{run_id}/schedule")
def update_production_run_schedule(run_id: int, payload: ProductionRunSchedulePayload, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    run = _load_run_for_update(db, run_id, with_bom=False)
    if run.status != "PLANNED":
        raise HTTPException(409, "只有待生产批次可以调整排期")
    settings = db.get(ProductionSetting, 1)
    if payload.line_slot > max(int(settings.line_count if settings else 1), 1):
        raise HTTPException(400, "生产位超出系统设置的可用范围")
    ps = payload.planned_start_at.astimezone().replace(tzinfo=None) if payload.planned_start_at.tzinfo else payload.planned_start_at
    if ps < datetime.now() - timedelta(minutes=1):
        raise HTTPException(400, "排产开始时间不能早于当前时间")
    cal = WorkingCalendar(db)
    rate = max(float(run.effective_daily_capacity or 0), 1e-6)
    def _calc_end(qty: float) -> datetime:
        raw = ps + timedelta(days=qty / rate) if payload.allow_non_working_days else calculate_production_end(db, ps, qty, run.effective_daily_capacity if qty == run.planned_quantity else rate, calendar=cal)
        return max(raw, ps + timedelta(seconds=60))
    pe = _calc_end(run.planned_quantity)
    if not payload.allow_non_working_days and payload.check_non_working_days:
        nw = cal.non_working_dates_in_span(ps, pe)
        if nw:
            raise HTTPException(409, detail={"code": "NON_WORKING_DAY_CONFLICT", "message": f"该排期占用节假日/周末时间（{', '.join(nw[:5])}），是否保存？", "dates": nw})
    run.mold_slot = _check_schedule_slots(db, run.product_id, payload.line_slot, ps, pe, run.product.mold_count, exclude_run_id=run.id, preferred_mold=run.mold_slot)
    run.line_slot, run.planned_start_at, run.planned_end_at, run.schedule_locked = payload.line_slot, ps, pe, True
    cum = 0
    for a in sorted(run.allocations, key=lambda r: r.sequence):
        cum += int(a.quantity or 0)
        a.estimated_completion_at = _calc_end(cum)
    db.flush(); recalculate_production_plan(db); db.commit()
    return load_production_run_dict(db, run_id)


@app.delete("/api/production/runs/{run_id}/schedule")
def unlock_production_run_schedule(run_id: int, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    run = db.get(ProductionRun, run_id)
    if not run:
        raise HTTPException(404, "生产批次不存在")
    if run.status != "PLANNED":
        raise HTTPException(409, "只有待生产批次可以恢复自动排期")
    if run.source_type == "REPLENISHMENT":
        raise HTTPException(409, "自主补库存计划不存在自动排产来源，不能恢复为系统建议")
    run.schedule_locked = False
    recalculate_production_plan(db); db.commit()
    return {"ok": True}


@app.get("/api/inventory")
def inventory(kind: str | None = None, low_stock: bool = False, stock_status: StockStatus | None = None, keyword: str = "", db: Session = Depends(get_db), include_inactive: bool = False):
    def _compute():
        q = select(InventoryItem).where(InventoryItem.kind.in_(["PART", "PRODUCT"]))
        if not include_inactive:
            q = q.where(InventoryItem.active.is_(True))
        if kind in {"PART", "PRODUCT"}:
            q = q.where(InventoryItem.kind == kind)
        if stock_status == "LOW" or (stock_status is None and low_stock):
            q = q.where(InventoryItem.stock_qty < InventoryItem.min_stock)
        elif stock_status == "NORMAL":
            q = q.where(InventoryItem.stock_qty >= InventoryItem.min_stock)
        if keyword.strip():
            q = q.where(_kw_filter(keyword, InventoryItem.sku, InventoryItem.name, InventoryItem.spec))
        items = db.scalars(q.order_by(InventoryItem.kind, InventoryItem.sku)).all()
        d_list = production_demand_summary(db)
        p_dems = {r["product_id"]: r for r in d_list}
        part_reqs = {r["part_id"]: r for r in purchase_requirement_summary(db, shortages_only=False, demands=d_list)}
        pids = [i.id for i in items if i.kind == "PRODUCT"]
        rmap = reserved_product_quantities(db, pids) if pids else {}
        rows = []
        for i in items:
            rd, is_p = item_dict(i), i.kind == "PRODUCT"
            res = rmap.get(i.id, 0) if is_p else 0
            req = p_dems.get(i.id, {}) if is_p else part_reqs.get(i.id, {})
            rq = req.get("total_production_required", 0) if is_p else req.get("total_required", 0)
            sq = rq if is_p else req.get("shortage_quantity", 0)
            rd.update({"reserved_qty": res, "available_qty": max(float(i.stock_qty) - res, 0), "order_required_qty": rq, "shortage_qty": sq, "gap_qty": -sq if sq > 0 else 0})
            rows.append(rd)
        return rows
    if keyword.strip():
        return _compute()
    return cached_read(db, ("inventory", kind, low_stock, stock_status, include_inactive), _compute)


@app.get("/api/stock/transactions")
def stock_transactions(limit: int = Query(100, ge=1, le=500), keyword: str = "", transaction_type: str | None = None, start_date: date | None = None, end_date: date | None = None, db: Session = Depends(get_db)):
    q = select(StockTransaction).options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item), selectinload(StockTransaction.related_order))
    if keyword.strip():
        q = q.where(or_(_kw_filter(keyword, StockTransaction.transaction_no, StockTransaction.notes), StockTransaction.lines.any(StockTransactionItem.item.has(_kw_filter(keyword, InventoryItem.sku, InventoryItem.name)))))
    if transaction_type and transaction_type.strip():
        q = q.where(StockTransaction.transaction_type == transaction_type.strip().upper())
    if start_date:
        q = q.where(StockTransaction.occurred_at >= datetime.combine(start_date, time.min))
    if end_date:
        q = q.where(StockTransaction.occurred_at <= datetime.combine(end_date, time.max))
    return [transaction_dict(tx) for tx in db.scalars(q.order_by(StockTransaction.occurred_at.desc()).limit(limit)).all()]


def _document_rows(db: Session, direction: Literal["INBOUND", "OUTBOUND"], scope: Literal["PART", "PRODUCT"] | None = None, keyword: str = "", item_id: int | None = None, transaction_type: str | None = None, start_date: date | None = None, end_date: date | None = None):
    is_in = direction == "INBOUND"
    types = ("PURCHASE_IN", "ASSEMBLY_IN", "SEMI_FINISHED_IN", "PROCESS_RETURN_IN", "SALE_RETURN_IN", "PRODUCTION_RETURN", "MANUAL_IN", "GENERAL_IN", "OPENING") if is_in else ("SALE_OUT", "PROCESS_OUT", "MANUAL_OUT", "GENERAL_OUT", "PRODUCTION_OUT", "ASSEMBLY_IN")
    lf = StockTransactionItem.quantity_change > 0 if is_in else StockTransactionItem.quantity_change < 0
    if scope:
        lf = and_(lf, StockTransactionItem.item.has(InventoryItem.kind == scope))
    if item_id is not None:
        lf = and_(lf, StockTransactionItem.item_id == item_id)
    q = select(StockTransaction).where(StockTransaction.transaction_type.in_(types), StockTransaction.lines.any(lf)).options(
        selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item),
        selectinload(StockTransaction.related_order), selectinload(StockTransaction.related_production_run),
        selectinload(StockTransaction.shipment_allocations).selectinload(OrderShipmentAllocation.order_item),
    )
    if keyword.strip():
        ik = or_(_kw_filter(keyword, StockTransactionItem.sku_snapshot, StockTransactionItem.name_snapshot, StockTransactionItem.spec_snapshot), StockTransactionItem.item.has(_kw_filter(keyword, InventoryItem.sku, InventoryItem.name, InventoryItem.spec)))
        q = q.where(or_(_kw_filter(keyword, StockTransaction.transaction_no, StockTransaction.order_no_snapshot, StockTransaction.counterparty_name_snapshot, StockTransaction.notes), StockTransaction.lines.any(ik)))
    if transaction_type and transaction_type.strip():
        q = q.where(StockTransaction.transaction_type == transaction_type.strip().upper())
    if start_date:
        q = q.where(StockTransaction.occurred_at >= datetime.combine(start_date, time.min))
    if end_date:
        q = q.where(StockTransaction.occurred_at <= datetime.combine(end_date, time.max))
    res = []
    for tx in db.scalars(q.order_by(StockTransaction.occurred_at.desc()).limit(500)).all():
        d = transaction_dict(tx)
        d["lines"] = [l for l in d["lines"] if (l["quantity_change"] > 0) == is_in and (scope is None or l["kind"] == scope) and (item_id is None or l["item_id"] == item_id)]
        if d["lines"]:
            res.append(d)
    return res


@app.get("/api/documents/inbound")
def inbound_documents(scope: Literal["PART", "PRODUCT"] | None = None, keyword: str = "", item_id: int | None = None, transaction_type: str | None = None, start_date: date | None = None, end_date: date | None = None, db: Session = Depends(get_db)):
    return _document_rows(db, "INBOUND", scope, keyword, item_id, transaction_type, start_date, end_date)


@app.get("/api/documents/outbound")
def outbound_documents(scope: Literal["PART", "PRODUCT"] | None = None, keyword: str = "", item_id: int | None = None, transaction_type: str | None = None, start_date: date | None = None, end_date: date | None = None, db: Session = Depends(get_db)):
    return _document_rows(db, "OUTBOUND", scope, keyword, item_id, transaction_type, start_date, end_date)


@app.post("/api/stock/inbound", status_code=201)
def inbound(payload: StockPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    item = find_item(db, payload.item_id)
    if item.kind == "PRODUCT" and not float(payload.quantity).is_integer():
        raise HTTPException(422, "产品入库数量必须为正整数")
    if payload.production_run_id is not None:
        raise HTTPException(410, "生产批次请从“生产入库”页面办理完工入库")
    if item.kind == "PRODUCT" and payload.consume_bom:
        raise HTTPException(410, 'BOM 生产入库请从"生产入库"页面办理完工入库')
    tx = create_transaction(db, "PURCHASE_IN" if item.kind == "PART" else "MANUAL_IN", [(item, payload.quantity, payload.unit_cost or item.cost_price)], payload.notes)
    if item.kind == "PRODUCT":
        rebalance_product_reservations(db, {item.id})
    recalculate_production_plan(db)
    record_submitted_draft(db, request=request, entry_type="STOCK_INBOUND", title=f"快捷入库 {tx.transaction_no}（{item.name}）", payload=payload.model_dump(mode="json"), target_entity_type="StockTransaction", target_entity_id=tx.id, undo_snapshot={"transaction_id": tx.id})
    db.commit()
    return transaction_dict(_load_tx_full(db, tx.id))


@app.post("/api/stock/outbound", status_code=201)
def outbound(payload: StockPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    item = lock_active_item(db, payload.item_id)
    if item.kind == "PRODUCT":
        if not float(payload.quantity).is_integer():
            raise HTTPException(422, "产品出库数量必须为正整数")
        res = reserved_product_quantity(db, item.id)
        if payload.quantity > max(float(item.stock_qty) - res, 0) + 1e-9:
            raise HTTPException(409, f"{item.name} 可用库存不足；当前有 {res:g} {item.unit} 已被客单预留")
    tx = create_transaction(db, "MANUAL_OUT", [(item, -payload.quantity, item.cost_price)], payload.notes)
    recalculate_production_plan(db)
    record_submitted_draft(db, request=request, entry_type="STOCK_OUTBOUND", title=f"快捷出库 {tx.transaction_no}（{item.name}）", payload=payload.model_dump(mode="json"), target_entity_type="StockTransaction", target_entity_id=tx.id, undo_snapshot={"transaction_id": tx.id})
    db.commit()
    return transaction_dict(_load_tx_full(db, tx.id))


@app.post("/api/stock/documents", status_code=201)
def create_stock_document(payload: StockDocumentPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    ids = sorted({l.item_id for l in payload.items})
    items = {i.id: i for i in db.scalars(_for_update(select(InventoryItem).where(InventoryItem.id.in_(ids), InventoryItem.active.is_(True), InventoryItem.kind.in_(("PART", "PRODUCT"))).order_by(InventoryItem.id), db)).all()}
    if len(items) != len(ids):
        raise HTTPException(404, "单据中有物料不存在或已停用")
    out, changes, psnaps, aff = payload.direction == "OUTBOUND", [], {}, set()
    for l in payload.items:
        item, qty = items[l.item_id], float(l.quantity)
        if item.kind == "PRODUCT" and not qty.is_integer():
            raise HTTPException(422, f"{item.name} 的产品数量必须为正整数")
        if out and item.kind == "PRODUCT":
            res = reserved_product_quantity(db, item.id)
            if qty > max(float(item.stock_qty) - res, 0) + 1e-9:
                raise HTTPException(409, f"{item.name} 可用库存不足；当前有 {res:g} {item.unit} 已被客单预留")
        changes.append((item, -qty if out else qty, item.cost_price if out else (l.unit_price or item.cost_price)))
        psnaps[item.id] = (float(l.unit_price), round(float(l.unit_price) * qty, 2))
        if item.kind == "PRODUCT":
            aff.add(item.id)
    tx = create_transaction(db, "GENERAL_OUT" if out else "GENERAL_IN", changes, payload.notes, occurred_at=datetime.combine(payload.occurred_date, time.min), operator=payload.operator, price_snapshots=psnaps, counterparty_name=payload.counterparty_name, counterparty_phone=payload.counterparty_phone, counterparty_address=payload.counterparty_address)
    if aff:
        rebalance_product_reservations(db, aff)
    recalculate_production_plan(db)
    record_submitted_draft(db, request=request, entry_type="STOCK_DOCUMENT", title=f"{'出库单' if out else '入库单'} {tx.transaction_no}", payload=payload.model_dump(mode="json"), target_entity_type="StockTransaction", target_entity_id=tx.id, undo_snapshot={"transaction_id": tx.id})
    db.commit()
    return transaction_dict(_load_tx_full(db, tx.id))


@app.get("/api/orders")
def orders(status: str | None = None, keyword: str = "", start_date: date | None = None, end_date: date | None = None, db: Session = Depends(get_db)):
    q = select(SalesOrder).options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product))
    if status:
        q = q.where(SalesOrder.status == status)
    if keyword.strip():
        q = q.where(_kw_filter(keyword, SalesOrder.order_no, SalesOrder.customer_name, SalesOrder.customer_phone))
    if start_date:
        q = q.where(SalesOrder.order_date >= start_date)
    if end_date:
        q = q.where(SalesOrder.order_date <= end_date)
    return [order_dict(o) for o in db.scalars(q.order_by(SalesOrder.required_date.asc(), SalesOrder.order_date.desc(), SalesOrder.id.desc())).all()]


@app.get("/api/orders/{order_id}")
def get_order(order_id: int, db: Session = Depends(get_db)):
    return order_dict(load_order(db, order_id))


def _build_order_items(payload: OrderPayload, prods: dict[int, InventoryItem]) -> tuple[list[SalesOrderItem], float]:
    items = [SalesOrderItem(product_id=l.product_id, quantity=l.quantity, reference_price=prods[l.product_id].sale_price, unit_price=l.unit_price, line_total=round(l.quantity * l.unit_price, 2)) for l in payload.items]
    return items, round(sum(l.line_total for l in items), 2)


@app.post("/api/orders", status_code=201)
def create_order(payload: OrderPayload, db: Session = Depends(get_db), request: Request = None):
    prods = lock_active_items(db, [l.product_id for l in payload.items], "PRODUCT")
    uid = _uid_from(request)
    items, total = _build_order_items(payload, prods)
    order = SalesOrder(
        order_no=serial("SO", db), customer_name=payload.customer_name, customer_phone=payload.customer_phone,
        customer_address=payload.customer_address, order_date=payload.order_date,
        required_date=payload.required_date or payload.order_date, notes=payload.notes, status="DRAFT",
        created_by_user_id=uid if uid > 0 else None, items=items, total_amount=total,
    )
    db.add(order); db.commit()
    return order_dict(load_order(db, order.id))


@app.put("/api/orders/{order_id}")
def update_order(order_id: int, payload: OrderPayload, db: Session = Depends(get_db)):
    order = load_order_for_update(db, order_id)
    if any(int(l.shipped_quantity or 0) > 0 for l in order.items):
        raise HTTPException(409, "订单已经发生出库，客户、产品、数量和价格已冻结")
    if order.status != "DRAFT":
        raise HTTPException(409, "只有草稿订单可以编辑")
    prods = lock_active_items(db, [l.product_id for l in payload.items], "PRODUCT")
    order.customer_name, order.customer_phone, order.customer_address = payload.customer_name, payload.customer_phone, payload.customer_address
    order.order_date, order.required_date, order.notes = payload.order_date, payload.required_date or payload.order_date, payload.notes
    order.items, order.total_amount = _build_order_items(payload, prods)
    db.commit()
    return order_dict(load_order(db, order.id))


def load_order_for_update(db: Session, order_id: int) -> SalesOrder:
    locked = db.scalar(select(SalesOrder).where(SalesOrder.id == order_id).with_for_update().execution_options(populate_existing=True))
    if not locked:
        raise HTTPException(404, "客单不存在")
    lines = db.scalars(select(SalesOrderItem).where(SalesOrderItem.order_id == order_id).order_by(SalesOrderItem.id).with_for_update().options(selectinload(SalesOrderItem.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)).execution_options(populate_existing=True)).all()
    set_committed_value(locked, "items", lines)
    return locked


@app.post("/api/orders/{order_id}/confirm")
def confirm_order(order_id: int, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    order = load_order_for_update(db, order_id)
    if order.status != "DRAFT":
        raise HTTPException(409, "只有草稿客单可以确认")
    order.status = "CONFIRMED"
    uid = _uid_from(request)
    if uid > 0:
        order.submitted_by_user_id, order.submitted_at = uid, datetime.now()
    db.flush(); rebalance_product_reservations(db, {l.product_id for l in order.items})
    plan = recalculate_production_plan(db)
    record_submitted_draft(db, request=request, entry_type="SALES_ORDER_CONFIRM", title=f"确认客单 {order.order_no}", payload={"order_id": order.id}, target_entity_type="SalesOrder", target_entity_id=order.id, undo_snapshot={"order_id": order.id})
    db.commit()
    ref = load_order(db, order.id)
    return {"order": order_dict(ref), "workflow": order_workflow_dict(db, ref), "plan": plan}


@app.get("/api/orders/{order_id}/availability")
def order_availability(order_id: int, db: Session = Depends(get_db)):
    return order_workflow_dict(db, load_order(db, order_id))


def order_return_dict(r: OrderReturn) -> dict:
    rup = float(r.refund_unit_price_snapshot) if r.refund_unit_price_snapshot is not None else None
    ruc = float(r.return_unit_cost_snapshot) if r.return_unit_cost_snapshot is not None else None
    return {
        "id": r.id, "return_no": r.return_no, "order_id": r.order_id, "order_item_id": r.order_item_id,
        "product_id": r.product_id, "product_sku": r.product.sku, "product_name": r.product.name, "unit": r.product.unit,
        "quantity": r.quantity, "restocked": r.restocked, "resolution": r.resolution or "REFUND",
        "refund_unit_price_snapshot": rup, "refund_total": round(rup * int(r.quantity), 2) if rup is not None else None,
        "return_unit_cost_snapshot": ruc, "return_cost_total": round(ruc * int(r.quantity), 2) if ruc is not None else None,
        "transaction_id": r.transaction_id, "notes": r.notes, "occurred_at": r.occurred_at.isoformat(),
    }


@app.get("/api/orders/{order_id}/returns")
def order_returns(order_id: int, db: Session = Depends(get_db)):
    if not db.get(SalesOrder, order_id):
        raise HTTPException(404, "客单不存在")
    return [order_return_dict(r) for r in db.scalars(select(OrderReturn).where(OrderReturn.order_id == order_id).options(selectinload(OrderReturn.product)).order_by(OrderReturn.occurred_at.desc(), OrderReturn.id.desc())).all()]


def _receivable_credit_offset(db: Session, rec_id: int) -> float:
    return round(float(db.execute(select(func.coalesce(func.sum(CustomerCredit.amount), 0)).where(CustomerCredit.receivable_id == rec_id, CustomerCredit.kind == "OFFSET_RECEIVABLE")).scalar() or 0), 2)


def _sum_pool(rows, priors, default_unit: float) -> tuple[float, float, int]:
    tq, tv = 0, 0.0
    for q, u in rows:
        if q and u is not None:
            tq += q; tv += float(q) * float(u)
    for q, s in priors:
        if q and s is not None:
            tq -= q; tv -= float(q) * float(s)
    tv = max(tv, 0.0)
    return (max(round(tv / tq, 2), 0.0) if tq > 0 else max(float(default_unit), 0.0)), tv, max(tq, 0)


def _order_item_refund_pool(db: Session, oi: SalesOrderItem) -> tuple[float, float, int]:
    rows = db.execute(select(OrderShipmentAllocation.quantity, OrderShipmentAllocation.unit_price_snapshot).join(StockTransaction, StockTransaction.id == OrderShipmentAllocation.stock_transaction_id).where(OrderShipmentAllocation.order_item_id == oi.id, OrderShipmentAllocation.fulfillment_type == "ORIGINAL", StockTransaction.status != "REVERSED")).all()
    priors = db.execute(select(OrderReturn.quantity, OrderReturn.refund_unit_price_snapshot).where(OrderReturn.order_item_id == oi.id, OrderReturn.resolution == "REFUND")).all()
    return _sum_pool(rows, priors, float(oi.unit_price))


def _order_item_refund_unit_price(db: Session, oi: SalesOrderItem) -> float:
    return _order_item_refund_pool(db, oi)[0]


def _order_item_return_unit_cost(db: Session, oi: SalesOrderItem) -> float:
    rows = db.execute(select(OrderShipmentAllocation.quantity, StockTransactionItem.unit_cost).join(StockTransaction, StockTransaction.id == OrderShipmentAllocation.stock_transaction_id).join(StockTransactionItem, and_(StockTransactionItem.transaction_id == StockTransaction.id, StockTransactionItem.item_id == oi.product_id)).where(OrderShipmentAllocation.order_item_id == oi.id, StockTransaction.transaction_type == "SALE_OUT", StockTransaction.status != "REVERSED")).all()
    priors = db.execute(select(OrderReturn.quantity, OrderReturn.return_unit_cost_snapshot).where(OrderReturn.order_item_id == oi.id)).all()
    return _sum_pool(rows, priors, float(oi.product.cost_price))[0]


def _receivable_net_remaining(rec: Receivable, credit_offset: float) -> float:
    return float(rec.amount) - float(rec.settled_amount or 0) - credit_offset


def _receivable_status_from_net(rec: Receivable, credit_offset: float) -> str:
    if _receivable_net_remaining(rec, credit_offset) <= 1e-9:
        return "SETTLED"
    return "PARTIAL" if (float(rec.settled_amount or 0) > 0 or credit_offset > 0) else "OPEN"


def _apply_refund_credit(db: Session, order: SalesOrder, order_returns: list[OrderReturn], refund_amount: float, notes: str = "") -> list[CustomerCredit]:
    recs = db.scalars(_for_update(select(Receivable).where(Receivable.order_id == order.id, Receivable.status != "CANCELLED").order_by(Receivable.id.asc()), db)).all()
    credits, rem, fid = [], round(refund_amount, 2), (order_returns[0].id if order_returns else None)
    for rec in recs:
        if rem <= 1e-9:
            break
        off = _receivable_credit_offset(db, rec.id)
        net = _receivable_net_remaining(rec, off)
        if net <= 1e-9:
            continue
        amt = round(min(net, rem), 2)
        if amt <= 0:
            continue
        rec.status = _receivable_status_from_net(rec, off + amt)
        credits.append(CustomerCredit(credit_no=serial("CR", db), order_id=order.id, order_return_id=fid, receivable_id=rec.id, customer_name=order.customer_name, amount=amt, settled_amount=amt, kind="OFFSET_RECEIVABLE", status="SETTLED", notes=notes))
        rem = round(rem - amt, 2)
    if rem > 1e-9:
        credits.append(CustomerCredit(credit_no=serial("CR", db), order_id=order.id, order_return_id=fid, receivable_id=None, customer_name=order.customer_name, amount=rem, settled_amount=0, kind="REFUND_DUE", status="OPEN", notes=notes))
    db.add_all(credits)
    return credits


@app.post("/api/orders/{order_id}/returns", status_code=201)
def create_order_return(order_id: int, payload: OrderReturnPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    order = db.scalar(_for_update(select(SalesOrder).where(SalesOrder.id == order_id).options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)), db))
    if not order:
        raise HTTPException(404, "客单不存在")
    lmap = {l.id: l for l in order.items}
    if any(r.order_item_id not in lmap for r in payload.items):
        raise HTTPException(400, "退货明细不属于该客单")
    prev_st, ret_no, occ = order.status, serial("RT", db), datetime.combine(payload.occurred_date, time.min)
    snaps, totals, restock, r_psnaps = {}, {}, [], {}
    for req in payload.items:
        l = lmap[req.order_item_id]
        ret_able = max(int(l.shipped_quantity or 0) + int(l.replacement_shipped_quantity or 0) - int(l.returned_quantity or 0), 0)
        if req.quantity > ret_able:
            raise HTTPException(409, f"{l.product.name} 最多可退 {ret_able} {l.product.unit}")
        rp, rem_v, rem_q = _order_item_refund_pool(db, l)
        if payload.resolution == "REFUND" and rem_q > 0 and round(rp * req.quantity, 2) > round(rem_v, 2) + 1e-9:
            capped = round(rem_v, 2)
            rp = _floor((capped / req.quantity) * 100 + 1e-9) / 100.0
            totals[req.order_item_id] = capped
        else:
            totals[req.order_item_id] = round(rp * req.quantity, 2)
        rc = _order_item_return_unit_cost(db, l)
        snaps[req.order_item_id] = (rp, rc)
        if req.restock:
            restock.append((l.product, req.quantity, rc))
            up = round(rp, 2)
            r_psnaps[l.product_id] = (up, round(up * req.quantity, 2))
    tx = create_transaction(db, "SALE_RETURN_IN", restock, payload.notes or f"客单 {order.order_no} 退货入库（{'退款' if payload.resolution == 'REFUND' else '换货'}）", related_order_id=order.id, occurred_at=occ, price_snapshots=r_psnaps) if restock else None
    created, aff = [], set()
    for req in payload.items:
        l = lmap[req.order_item_id]
        l.returned_quantity = int(l.returned_quantity or 0) + req.quantity
        if payload.resolution == "REPLACE":
            l.replacement_pending_quantity = int(l.replacement_pending_quantity or 0) + req.quantity
        rp, rc = snaps[req.order_item_id]
        row = OrderReturn(return_no=ret_no, order_id=order.id, order_item_id=l.id, product_id=l.product_id, quantity=req.quantity, restocked=req.restock, resolution=payload.resolution, transaction_id=tx.id if req.restock and tx else None, notes=payload.notes.strip(), occurred_at=occ, refund_unit_price_snapshot=round(rp, 2), return_unit_cost_snapshot=round(rc, 2))
        db.add(row); created.append(row)
        if req.restock or payload.resolution == "REPLACE":
            aff.add(l.product_id)
    if payload.resolution == "REPLACE" and order.status == "FULFILLED":
        order.status = "PARTIALLY_SHIPPED"
    if payload.resolution == "REFUND":
        ref_amt = round(sum(totals[r.order_item_id] for r in payload.items), 2)
        if ref_amt > 0:
            db.flush(); _apply_refund_credit(db, order=order, order_returns=created, refund_amount=ref_amt, notes=payload.notes.strip())
    if aff:
        db.flush(); rebalance_product_reservations(db, aff); recalculate_production_plan(db)
    db.commit()
    for r in created:
        r.product = lmap[r.order_item_id].product
    record_submitted_draft(db, request=request, entry_type="ORDER_RETURN", title=f"客单 {order.order_no} 退货 {ret_no}", payload={"order_id": order.id, **payload.model_dump(mode="json")}, target_entity_type="OrderReturn", target_entity_id=created[0].id if created else None, undo_snapshot={"order_id": order.id, "return_ids": [int(r.id) for r in created], "transaction_id": tx.id if tx else None, "previous_order_status": prev_st})
    db.commit()
    return {"return_no": ret_no, "resolution": payload.resolution, "transaction_id": tx.id if tx else None, "items": [order_return_dict(r) for r in created], "order": order_dict(load_order(db, order.id))}


@app.post("/api/orders/{order_id}/prepare", deprecated=True)
def prepare_order(order_id: int, db: Session = Depends(get_db)):
    raise HTTPException(410, "订单级备货已停用；系统会自动聚合待购买和待生产需求")


@app.post("/api/orders/{order_id}/receive-materials", deprecated=True)
def receive_order_materials(order_id: int, payload: OrderStockPayload, db: Session = Depends(get_db)):
    raise HTTPException(410, "订单级补料已停用；请按待购买汇总在出入库页面办理采购入库")


def _ship_order(
    db: Session, order_id: int, requested: dict[int, int] | None, notes: str = "",
    price_overrides: dict[int, float] | None = None, occurred_at: datetime | None = None,
    operator: str | None = None, counterparty_name: str | None = None,
    counterparty_phone: str | None = None, counterparty_address: str | None = None,
) -> dict:
    acquire_planner_lock(db)
    order = db.scalar(_for_update(select(SalesOrder).where(SalesOrder.id == order_id).options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product)), db))
    if not order:
        raise HTTPException(404, "客单不存在")
    if order.status not in {"CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP", "PARTIALLY_SHIPPED"}:
        raise HTTPException(409, "该客单当前不能出库")
    lines = sorted(order.items, key=lambda l: l.id)
    lmap = {l.id: l for l in lines}
    if requested is None:
        requested = {l.id: effective_line_demand(l) for l in lines}
    if not requested or any(lid not in lmap for lid in requested):
        raise HTTPException(400, "出库明细不属于该客单")
    res_map = {r.order_item_id: r for r in db.scalars(select(StockReservation).where(StockReservation.order_item_id.in_(sorted(requested))).order_by(StockReservation.order_item_id).with_for_update()).all()}
    changes, psnaps, plan_rows = [], {}, []
    for lid, qty in requested.items():
        l = lmap[lid]
        orig_rem, rep_rem = max(int(l.quantity) - int(l.shipped_quantity or 0), 0), int(l.replacement_pending_quantity or 0)
        eff_rem, res = orig_rem + rep_rem, int(res_map[lid].quantity if lid in res_map else 0)
        if qty <= 0:
            raise HTTPException(422, "出库数量必须为正整数")
        if qty > eff_rem:
            raise HTTPException(409, f"{l.product.name} 本次出库超过剩余数量 {eff_rem}" + (f"（含待补换货 {rep_rem}）" if rep_rem else ""))
        if qty > res:
            raise HTTPException(409, f"{l.product.name} 当前仅为本单预留 {res} {l.product.unit}")
        oq = min(qty, orig_rem)
        up = round(float((price_overrides or {}).get(lid, l.unit_price)), 2)
        changes.append((l.product, -qty, l.product.cost_price))
        psnaps[l.product_id] = (up, round(up * oq, 2))
        plan_rows.append((l, oq, qty - oq, up))
    tx = create_transaction(db, "SALE_OUT", changes, notes or f"客单 {order.order_no} 出库", related_order_id=order.id, occurred_at=occurred_at, operator=operator, price_snapshots=psnaps, counterparty_name=counterparty_name, counterparty_phone=counterparty_phone, counterparty_address=counterparty_address)
    aff, orig_tot = set(), 0.0
    for l, oq, rq, up in plan_rows:
        if oq > 0:
            l.shipped_quantity = int(l.shipped_quantity or 0) + oq
            orig_tot += up * oq
            db.add(OrderShipmentAllocation(order_item_id=l.id, stock_transaction_id=tx.id, fulfillment_type="ORIGINAL", quantity=oq, unit_price_snapshot=round(up, 2)))
        if rq > 0:
            l.replacement_pending_quantity = max(int(l.replacement_pending_quantity or 0) - rq, 0)
            l.replacement_shipped_quantity = int(l.replacement_shipped_quantity or 0) + rq
            db.add(OrderShipmentAllocation(order_item_id=l.id, stock_transaction_id=tx.id, fulfillment_type="REPLACEMENT", quantity=rq, unit_price_snapshot=round(up, 2)))
        aff.add(l.product_id)
    db.flush()
    if orig_tot > 0:
        db.add(Receivable(receivable_no=serial("AR", db), order_id=order.id, related_stock_transaction_id=tx.id, customer_name=order.customer_name, amount=round(orig_tot, 2), status="OPEN", notes=f"客单 {order.order_no} 出库应收"))
    rebalance_product_reservations(db, aff); recalculate_production_plan(db); db.commit()
    return {"order": order_dict(load_order(db, order.id)), "transaction_id": tx.id, "transaction_no": tx.transaction_no}


def _record_ship_draft(db: Session, request: Request | None, oid: int, res: dict, title: str, payload_data: dict) -> dict:
    record_submitted_draft(db, request=request, entry_type="ORDER_SHIP", title=title, payload={"order_id": oid, **payload_data}, target_entity_type="StockTransaction", target_entity_id=int(res["transaction_id"]), undo_snapshot={"transaction_id": int(res["transaction_id"]), "order_id": oid})
    db.commit()
    return res


@app.post("/api/orders/{order_id}/ship", status_code=201)
def ship_order_lines(order_id: int, payload: OrderShipmentPayload, db: Session = Depends(get_db), request: Request = None):
    res = _ship_order(db, order_id, {l.order_item_id: l.quantity for l in payload.items}, payload.notes, {l.order_item_id: l.unit_price for l in payload.items if l.unit_price is not None}, datetime.combine(payload.occurred_date, time.min), payload.operator, payload.counterparty_name or None, payload.counterparty_phone or None, payload.counterparty_address or None)
    return _record_ship_draft(db, request, order_id, res, f"客单出库 {res['transaction_no']}", payload.model_dump(mode="json"))


@app.post("/api/orders/{order_id}/ship-all", status_code=201)
def ship_order_all(order_id: int, db: Session = Depends(get_db), request: Request = None):
    res = _ship_order(db, order_id, None)
    return _record_ship_draft(db, request, order_id, res, f"客单整单出库 {res['transaction_no']}", {"ship_all": True})


@app.post("/api/orders/{order_id}/fulfill", deprecated=True)
def fulfill_order(order_id: int, db: Session = Depends(get_db)):
    return _ship_order(db, order_id, None)


@app.post("/api/orders/{order_id}/cancel")
def cancel_order(order_id: int, payload: OrderCancelPayload | None = None, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    order = load_order_for_update(db, order_id)
    if order.status in {"FULFILLED", "CANCELLED"}:
        raise HTTPException(409, "已完结客单不能取消")
    if any(int(l.shipped_quantity or 0) > 0 for l in order.items):
        raise HTTPException(409, "订单已经发生出库，不能取消；请继续处理剩余数量")
    lids = [l.id for l in order.items]
    allocs = db.scalars(select(ProductionAllocation).where(ProductionAllocation.order_item_id.in_(lids)).options(selectinload(ProductionAllocation.production_run))).all() if lids else []
    locked_runs, running_runs = [], []
    for a in allocs:
        r = a.production_run
        if r.status == "PLANNED" and r.schedule_locked and r not in locked_runs:
            locked_runs.append(r)
        elif r.status == "RUNNING" and r not in running_runs:
            running_runs.append(r)
    if (locked_runs or running_runs) and (payload is None or payload.disposition is None):
        raise HTTPException(409, {
            "message": "订单取消后，已有人工排定或生产中计划仍存在",
            "locked_planned_runs": [{"id": r.id, "run_no": r.run_no, "planned_quantity": r.planned_quantity} for r in locked_runs],
            "running_runs": [{"id": r.id, "run_no": r.run_no, "planned_quantity": r.planned_quantity} for r in running_runs],
            "options": [{"value": "cancel_runs", "label": "同时取消未开工生产计划"}, {"value": "convert_to_replenishment", "label": "保留计划并转为自主补库存"}, {"value": "keep_runs", "label": "保留计划，仅解除订单关联"}],
        })
    disp, shrink = payload.disposition if payload else None, {}
    for a in allocs:
        r = a.production_run
        if r.status == "PLANNED" and r.schedule_locked and disp == "cancel_runs" and (r.source_type or "ORDER") != "REPLENISHMENT":
            if not db.scalars(select(ProductionAllocation).where(ProductionAllocation.production_run_id == r.id, ProductionAllocation.id != a.id)).all():
                r.status = "CANCELLED"
                for res in r.material_reservations:
                    if res.status == "ACTIVE":
                        res.status = "RELEASED"
            else:
                shrink[r.id] = r
        elif r.status == "PLANNED" and r.schedule_locked and disp == "convert_to_replenishment":
            r.source_type = "REPLENISHMENT"
        db.delete(a)
    db.flush()
    for r in shrink.values():
        rq = sum(int(a.quantity) for a in r.allocations)
        if 0 < rq < int(r.planned_quantity):
            r.planned_quantity = rq
            r.planned_end_at = max(calculate_production_end(db, r.planned_start_at, rq, r.effective_daily_capacity), r.planned_start_at + timedelta(seconds=60))
    pids = {l.product_id for l in order.items}
    release_order_reservations(db, order)
    order.status = "CANCELLED"
    db.flush(); rebalance_product_reservations(db, pids); recalculate_production_plan(db); db.commit()
    return order_dict(order)


def _sale_out_reversal_deltas(db: Session, orig: StockTransaction) -> dict[int, dict[str, int]]:
    deltas: dict[int, dict[str, int]] = {}
    allocs = db.scalars(select(OrderShipmentAllocation).where(OrderShipmentAllocation.stock_transaction_id == orig.id)).all()
    if allocs:
        for a in allocs:
            e = deltas.setdefault(a.order_item_id, {"original": 0, "replacement": 0})
            e["replacement" if a.fulfillment_type == "REPLACEMENT" else "original"] += int(a.quantity)
        return deltas
    if orig.related_order_id:
        for l in orig.lines:
            if l.quantity_change < 0:
                oi = db.scalar(select(SalesOrderItem).where(SalesOrderItem.product_id == l.item_id, SalesOrderItem.order_id == orig.related_order_id))
                if oi:
                    deltas.setdefault(oi.id, {"original": 0, "replacement": 0})["original"] += -int(l.quantity_change)
    return deltas


@app.post("/api/stock/transactions/{transaction_id}/reverse", status_code=201)
def reverse_stock_transaction(transaction_id: int, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    orig = db.scalar(select(StockTransaction).where(StockTransaction.id == transaction_id).with_for_update().options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item)))
    if not orig:
        raise HTTPException(404, "库存流水不存在")
    if orig.status == "REVERSED":
        raise HTTPException(409, "该流水已被冲销，不能再次冲销")
    if orig.transaction_type == "REVERSAL":
        raise HTTPException(409, "冲销单不能再次冲销")
    if orig.transaction_type not in {"GENERAL_IN", "GENERAL_OUT", "MANUAL_IN", "MANUAL_OUT", "PURCHASE_IN", "SALE_OUT"}:
        raise HTTPException(409, f"{orig.transaction_type} 流水不支持通用冲销；生产/外协业务请使用专属逆操作")
    locked_so, deltas = None, {}
    if orig.transaction_type == "SALE_OUT" and orig.related_order_id:
        locked_so = load_order_for_update(db, orig.related_order_id)
        deltas = _sale_out_reversal_deltas(db, orig)
    if orig.transaction_type in {"GENERAL_IN", "MANUAL_IN", "PURCHASE_IN"}:
        for l in orig.lines:
            if l.quantity_change > 0 and float(l.item.stock_qty) + 1e-9 < float(l.quantity_change):
                raise HTTPException(409, f"{l.sku_snapshot or l.item.sku} 该批入库库存已被后续业务消耗，不能直接冲销。")
    if orig.transaction_type == "SALE_OUT":
        if not deltas:
            deltas = _sale_out_reversal_deltas(db, orig)
        if deltas:
            dids = list(deltas)
            by_id = {r.id: r for r in db.scalars(select(SalesOrderItem).where(SalesOrderItem.id.in_(dids)).options(selectinload(SalesOrderItem.product))).all()}
            ret_iid = db.scalar(select(OrderReturn.order_item_id).where(OrderReturn.order_item_id.in_(dids)).limit(1))
            if ret_iid is not None:
                oi = by_id.get(ret_iid)
                raise HTTPException(409, f"{oi.product.sku if oi else '该产品'}该订单行已发生退货并锁定退款/成本快照，不能直接冲销历史销售出库。")
            for oiid, d in deltas.items():
                oi = by_id.get(oiid)
                if oi and (int(oi.shipped_quantity or 0) - d["original"] + int(oi.replacement_shipped_quantity or 0) - d["replacement"] < int(oi.returned_quantity or 0)):
                    raise HTTPException(409, f"{oi.product.sku} 已发生退货 {int(oi.returned_quantity or 0)} 件；直接冲销会使已退数量超过累计发货，请先处理退货记录")
        rec = db.scalar(select(Receivable).where(Receivable.related_stock_transaction_id == orig.id).with_for_update())
        if rec:
            alloc = float(rec.settled_amount or 0)
            if alloc > 1e-9:
                raise HTTPException(409, f"该出库已关联应收 {rec.receivable_no}，已核销 {alloc:.2f}；请先处理财务核销再冲销库存")
            if db.scalar(select(CustomerCredit).where(CustomerCredit.receivable_id == rec.id).order_by(CustomerCredit.id).with_for_update()):
                raise HTTPException(409, f"该出库的应收 {rec.receivable_no} 已关联客户贷项，请先处理退款贷项再冲销库存")
            rec.status, rec.notes = "CANCELLED", (rec.notes or "") + f"；因冲销 {orig.transaction_no} 而取消"
    rev = create_transaction(db, "REVERSAL", [(l.item, -l.quantity_change, l.unit_cost) for l in orig.lines], f"冲销 {orig.transaction_no}", related_order_id=orig.related_order_id, related_production_run_id=orig.related_production_run_id, occurred_at=datetime.now())
    rev.reversal_of_transaction_id, orig.reversed_by_transaction_id, orig.status = orig.id, rev.id, "REVERSED"
    if orig.transaction_type == "SALE_OUT" and orig.related_order_id:
        order = locked_so or db.get(SalesOrder, orig.related_order_id)
        for oiid, d in deltas.items():
            oi = db.get(SalesOrderItem, oiid)
            if oi:
                db.execute(update(SalesOrderItem).where(SalesOrderItem.id == oiid).values(
                    shipped_quantity=case((SalesOrderItem.shipped_quantity - d["original"] < 0, 0), else_=SalesOrderItem.shipped_quantity - d["original"]),
                    replacement_shipped_quantity=case((SalesOrderItem.replacement_shipped_quantity - d["replacement"] < 0, 0), else_=SalesOrderItem.replacement_shipped_quantity - d["replacement"]),
                    replacement_pending_quantity=SalesOrderItem.replacement_pending_quantity + d["replacement"],
                ))
                db.expire(oi)
        db.flush()
        cur_lines = db.scalars(select(SalesOrderItem).where(SalesOrderItem.order_id == orig.related_order_id).order_by(SalesOrderItem.id).with_for_update().execution_options(populate_existing=True)).all()
        if order and any(int(l.shipped_quantity or 0) < int(l.quantity) or int(l.replacement_pending_quantity or 0) > 0 for l in cur_lines):
            db.execute(update(SalesOrder).where(SalesOrder.id == order.id, SalesOrder.status == "FULFILLED").values(status="PARTIALLY_SHIPPED"))
            db.expire(order)
    aff = {l.item_id for l in orig.lines if l.item.kind == "PRODUCT"}
    if aff:
        rebalance_product_reservations(db, aff)
    recalculate_production_plan(db); db.commit()
    _set_audit(request, target=orig.transaction_no, summary=f"{orig.transaction_type} 流水 {orig.transaction_no} 已冲销，冲销流水 {rev.transaction_no}")
    return transaction_dict(rev)


def _apply_stocktake(payload: StocktakePayload, db: Session) -> dict:
    acquire_planner_lock(db)
    iids = [l.item_id for l in payload.items]
    items = {i.id: i for i in db.scalars(_for_update(select(InventoryItem).where(InventoryItem.id.in_(iids), InventoryItem.kind.in_(("PART", "PRODUCT"))).order_by(InventoryItem.id), db)).all()}
    if len(items) != len(iids):
        raise HTTPException(404, "盘点中有物料不存在")
    inactive = [i for i in items.values() if not i.active]
    if inactive:
        raise HTTPException(409, f"{inactive[0].sku} 已停用，不能盘点；请先在系统库存对账中处理或重新启用")
    disc, in_c, out_c = [], [], []
    for req in payload.items:
        it = items[req.item_id]
        if it.kind == "PRODUCT" and not float(req.physical_count).is_integer():
            raise HTTPException(422, f"{it.name} 的成品盘点数量必须为整数")
        sys_q, phy_q = float(it.stock_qty), float(req.physical_count)
        diff = round(phy_q - sys_q, 6)
        if abs(diff) > 1e-9:
            disc.append({"item_id": it.id, "sku": it.sku, "name": it.name, "unit": it.unit, "system_quantity": sys_q, "physical_quantity": phy_q, "difference": diff})
            (in_c if diff > 0 else out_c).append((it, diff, it.cost_price))
    txs = []
    if in_c:
        txs.append(create_transaction(db, "MANUAL_IN", in_c, payload.notes or "库存盘点盘盈调整", occurred_at=datetime.now()))
    if out_c:
        txs.append(create_transaction(db, "MANUAL_OUT", out_c, payload.notes or "库存盘点盘亏调整", occurred_at=datetime.now()))
    aff = {iid for iid in iids if items[iid].kind == "PRODUCT"}
    if aff:
        rebalance_product_reservations(db, aff)
    recalculate_production_plan(db); db.commit()
    return {
        "stocktake_count": len(payload.items), "reconciled_count": len(payload.items),
        "discrepancy_count": len(disc), "discrepancies": disc,
        "transactions": [{"id": t.id, "transaction_no": t.transaction_no, "transaction_type": t.transaction_type} for t in txs],
        "transaction_id": txs[0].id if txs else None, "transaction_no": txs[0].transaction_no if txs else None,
    }


@app.post("/api/stock/stocktake", status_code=201)
def stocktake(payload: StocktakePayload, db: Session = Depends(get_db), request: Request = None):
    res = _apply_stocktake(payload, db)
    tids = [int(t["id"]) for t in res.get("transactions", [])]
    if tids:
        record_submitted_draft(db, request=request, entry_type="STOCKTAKE", title=f"库存盘点（{res['discrepancy_count']} 项差异）", payload=payload.model_dump(mode="json"), target_entity_type="StockTransaction", target_entity_id=tids[0], undo_snapshot={"transaction_ids": tids})
        db.commit()
    return res


@app.post("/api/stock/reconcile", status_code=201, deprecated=True)
def reconcile_stock(payload: StockReconciliationPayload, db: Session = Depends(get_db)):
    return _apply_stocktake(payload, db)


@app.get("/api/stock/audit")
def audit_primary_stock(db: Session = Depends(get_db)):
    items = db.scalars(select(InventoryItem).where(InventoryItem.kind.in_(("PART", "PRODUCT"))).order_by(InventoryItem.sku, InventoryItem.id)).all()
    l_by_i = {iid: (float(q or 0), int(c or 0)) for iid, q, c in db.execute(select(StockTransactionItem.item_id, func.coalesce(func.sum(StockTransactionItem.quantity_change), 0), func.count(StockTransactionItem.id)).join(StockTransaction, StockTransaction.id == StockTransactionItem.transaction_id).where(StockTransactionItem.affects_primary_stock.is_(True), StockTransaction.transaction_type != "SAMPLE_ADJUST", StockTransaction.status.in_(("POSTED", "REVERSED"))).group_by(StockTransactionItem.item_id)).all()}
    res = []
    for i in items:
        st = float(i.stock_qty or 0)
        lg, lc = l_by_i.get(i.id, (st, 0))
        diff = round(st - lg, 6)
        res.append({"item_id": i.id, "sku": i.sku, "name": i.name, "kind": i.kind, "active": bool(i.active), "stored_stock": st, "ledger_stock": round(lg, 6), "difference": diff, "ok": abs(diff) <= 1e-9, "audit_note": "无历史流水，使用当前库存作为基准" if lc == 0 else None})
    return res


@app.get("/api/backups")
def backups(request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    return list_backup_archives(db)


def receivable_dict(r: Receivable) -> dict:
    return {"id": r.id, "receivable_no": r.receivable_no, "order_id": r.order_id, "order_no": r.order.order_no if r.order else "", "related_stock_transaction_id": r.related_stock_transaction_id, "customer_name": r.customer_name, "amount": float(r.amount), "settled_amount": float(r.settled_amount or 0), "remaining_amount": round(float(r.amount) - float(r.settled_amount or 0), 2), "status": r.status, "notes": r.notes, "created_at": r.created_at.isoformat(), "updated_at": r.updated_at.isoformat()}


@app.get("/api/finance/receivables")
def list_receivables(status: str | None = None, keyword: str = "", db: Session = Depends(get_db)):
    ns, nkw = (status or "").strip().upper(), keyword.strip().lower()
    def _compute():
        q = select(Receivable).options(selectinload(Receivable.order))
        if ns:
            q = q.where(Receivable.status == ns)
        if nkw:
            tok = f"%{keyword.strip()}%"
            q = q.where(or_(Receivable.receivable_no.ilike(tok), Receivable.customer_name.ilike(tok), Receivable.order.has(SalesOrder.order_no.ilike(tok))))
        rows = db.scalars(q.order_by(Receivable.created_at.desc())).all()
        rids = [r.id for r in rows]
        offs = {rid: round(float(t or 0), 2) for rid, t in db.execute(select(CustomerCredit.receivable_id, func.coalesce(func.sum(CustomerCredit.amount), 0)).where(CustomerCredit.receivable_id.in_(rids), CustomerCredit.kind == "OFFSET_RECEIVABLE").group_by(CustomerCredit.receivable_id)).all()} if rids else {}
        return [{**receivable_dict(r), "credit_offset_amount": offs.get(r.id, 0.0), "remaining_amount": round(float(r.amount) - float(r.settled_amount or 0) - offs.get(r.id, 0.0), 2)} for r in rows]
    if nkw:
        return _compute()
    return cached_read(db, ("receivables", ns), _compute)


def payment_dict(r: Payment) -> dict:
    return {"id": r.id, "payment_no": r.payment_no, "customer_name": r.customer_name, "amount": float(r.amount), "allocated_amount": float(r.allocated_amount or 0), "remaining_amount": round(float(r.amount) - float(r.allocated_amount or 0), 2), "payment_date": r.payment_date.isoformat(), "method": r.method, "notes": r.notes, "created_at": r.created_at.isoformat(), "allocations": [{"id": a.id, "receivable_id": a.receivable_id, "amount": float(a.amount)} for a in r.allocations]}


@app.get("/api/finance/payments")
def list_payments(keyword: str = "", start_date: date | None = None, end_date: date | None = None, db: Session = Depends(get_db)):
    q = select(Payment).options(selectinload(Payment.allocations))
    if keyword.strip():
        q = q.where(_kw_filter(keyword, Payment.payment_no, Payment.customer_name))
    if start_date:
        q = q.where(Payment.payment_date >= start_date)
    if end_date:
        q = q.where(Payment.payment_date <= end_date)
    return [payment_dict(r) for r in db.scalars(q.order_by(Payment.payment_date.desc(), Payment.id.desc())).all()]


@app.post("/api/finance/payments", status_code=201)
def create_payment(payload: PaymentPayload, db: Session = Depends(get_db), request: Request = None):
    amt = round(float(payload.amount), 2)
    if amt <= 0:
        raise HTTPException(400, "收款金额必须大于 0.00")
    p = Payment(payment_no=serial("PAY", db), customer_name=payload.customer_name.strip(), amount=amt, payment_date=payload.payment_date, method=payload.method, notes=payload.notes.strip())
    db.add(p); db.flush()
    record_submitted_draft(db, request=request, entry_type="PAYMENT", title=f"收款登记 {p.payment_no}（{p.customer_name}）", payload=payload.model_dump(mode="json"), target_entity_type="Payment", target_entity_id=p.id, undo_snapshot={"payment_id": p.id})
    db.commit(); db.refresh(p)
    return payment_dict(p)


@app.post("/api/finance/payments/{payment_id}/allocate", status_code=201)
def allocate_payment(payment_id: int, payload: PaymentAllocationPayload, db: Session = Depends(get_db), request: Request = None):
    amt = round(float(payload.amount), 2)
    if amt <= 0:
        raise HTTPException(400, "核销金额必须大于 0.00")
    pay = db.scalar(_for_update(select(Payment).where(Payment.id == payment_id), db))
    if not pay:
        raise HTTPException(404, "付款记录不存在")
    rec = db.scalar(_for_update(select(Receivable).where(Receivable.id == payload.receivable_id), db))
    if not rec:
        raise HTTPException(404, "应收记录不存在")
    if rec.status in {"CANCELLED", "SETTLED"}:
        raise HTTPException(409, "已结清或已取消的应收不能再核销")
    if (pay.customer_name or "").strip() != (rec.customer_name or "").strip():
        raise HTTPException(409, f"收款客户 {pay.customer_name} 与应收客户 {rec.customer_name} 不一致，不能核销")
    off = round(sum(float(c.amount or 0) for c in db.scalars(_for_update(select(CustomerCredit).where(CustomerCredit.receivable_id == rec.id, CustomerCredit.kind == "OFFSET_RECEIVABLE"), db)).all()), 2)
    p_rem, r_rem = round(float(pay.amount) - float(pay.allocated_amount or 0), 2), _receivable_net_remaining(rec, off)
    if amt > p_rem + 1e-9:
        raise HTTPException(409, f"付款剩余可分配 {p_rem:.2f}，不足以分配 {amt:.2f}")
    if amt > r_rem + 1e-9:
        raise HTTPException(409, f"应收剩余可核销 {r_rem:.2f}，不足以核销 {amt:.2f}")
    alloc = db.scalar(select(PaymentAllocation).where(PaymentAllocation.payment_id == pay.id, PaymentAllocation.receivable_id == rec.id))
    if alloc is None:
        db.add(PaymentAllocation(payment_id=pay.id, receivable_id=rec.id, amount=amt))
    else:
        alloc.amount = round(float(alloc.amount) + amt, 2)
    pay.allocated_amount = round(float(pay.allocated_amount or 0) + amt, 2)
    rec.settled_amount = round(float(rec.settled_amount or 0) + amt, 2)
    rec.status = _receivable_status_from_net(rec, off)
    record_submitted_draft(db, request=request, entry_type="PAYMENT_ALLOCATE", title=f"应收核销 {pay.payment_no} → {rec.receivable_no}", payload={"payment_id": pay.id, **payload.model_dump(mode="json")}, target_entity_type="Payment", target_entity_id=pay.id, undo_snapshot={"payment_id": pay.id, "receivable_id": rec.id, "amount": amt})
    db.commit(); db.refresh(pay)
    return payment_dict(pay)


def customer_credit_dict(r: CustomerCredit) -> dict:
    return {"id": r.id, "credit_no": r.credit_no, "order_id": r.order_id, "order_return_id": r.order_return_id, "receivable_id": r.receivable_id, "customer_name": r.customer_name, "amount": float(r.amount), "settled_amount": float(r.settled_amount or 0), "remaining_amount": round(float(r.amount) - float(r.settled_amount or 0), 2), "kind": r.kind, "status": r.status, "notes": r.notes, "created_at": r.created_at.isoformat(), "updated_at": r.updated_at.isoformat()}


@app.get("/api/finance/credits")
def list_customer_credits(status: str | None = None, keyword: str = "", db: Session = Depends(get_db)):
    q = select(CustomerCredit)
    if status and status.strip():
        q = q.where(CustomerCredit.status == status.strip().upper())
    if keyword.strip():
        q = q.where(_kw_filter(keyword, CustomerCredit.credit_no, CustomerCredit.customer_name))
    return [customer_credit_dict(r) for r in db.scalars(q.order_by(CustomerCredit.created_at.desc())).all()]


@app.post("/api/finance/credits/{credit_id}/settle", status_code=200)
def settle_customer_credit(credit_id: int, payload: CreditSettlementPayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    c = db.scalar(_for_update(select(CustomerCredit).where(CustomerCredit.id == credit_id), db))
    if not c:
        raise HTTPException(404, "客户贷项不存在")
    if c.status == "SETTLED":
        raise HTTPException(409, "该贷项已结清")
    sa = round(float(payload.settled_amount), 2)
    if sa <= 0:
        raise HTTPException(400, "退款金额必须大于 0.00")
    rem = round(float(c.amount) - float(c.settled_amount or 0), 2)
    if sa > rem + 1e-9:
        raise HTTPException(409, f"贷项剩余 {rem:.2f}，不足以登记 {sa:.2f}")
    c.settled_amount = round(float(c.settled_amount or 0) + sa, 2)
    if float(c.settled_amount) >= float(c.amount) - 1e-9:
        c.status = "SETTLED"
    if payload.notes.strip():
        c.notes = (c.notes + "\n" if c.notes else "") + payload.notes.strip()
    db.commit(); db.refresh(c)
    return customer_credit_dict(c)


@app.get("/api/users")
def list_users(request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    return [{"id": r.id, "username": r.username, "display_name": r.display_name, "role": r.role, "active": r.active, "created_at": r.created_at.isoformat()} for r in db.scalars(select(User).order_by(User.id)).all()]


def _guard_last_active_admin(db: Session, user: User, *, new_role: str, new_active: bool) -> None:
    if not (user.active and user.role == "ADMIN") or (new_active and new_role == "ADMIN"):
        return
    if len(db.scalars(_for_update(select(User.id).where(User.active.is_(True), User.role == "ADMIN").order_by(User.id), db)).all()) <= 1:
        raise HTTPException(409, "系统必须至少保留一个启用的管理员账号。")


@app.post("/api/users", status_code=201)
def create_user(payload: UserPayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    uname = payload.username.strip()
    if db.scalar(select(User).where(User.username == uname)):
        raise HTTPException(409, "用户名已存在")
    u = User(username=uname, password_hash=hash_password(payload.password), display_name=payload.display_name.strip(), role=payload.role)
    db.add(u); db.commit(); db.refresh(u)
    return {"id": u.id, "username": u.username, "display_name": u.display_name, "role": u.role}


@app.put("/api/users/{user_id}")
def update_user(user_id: int, payload: UserUpdatePayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "用户不存在")
    prev_r, prev_a = u.role, bool(u.active)
    _guard_last_active_admin(db, u, new_role=payload.role, new_active=payload.active)
    u.display_name, u.role, u.active = payload.display_name.strip(), payload.role, payload.active
    if payload.password:
        u.password_hash, u.token_version = hash_password(payload.password), int(u.token_version or 0) + 1
    db.commit()
    _set_audit(request, target=u.username, summary=f"用户 {u.username} 状态 {('启用' if prev_a else '停用')}→{('启用' if u.active else '停用')}，角色 {prev_r}→{u.role}")
    return {"ok": True}


@app.delete("/api/users/{user_id}")
def delete_user(user_id: int, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "用户不存在")
    _guard_last_active_admin(db, u, new_role=u.role, new_active=False)
    u.active = False; db.commit()
    _set_audit(request, target=u.username, summary=f"用户 {u.username} 已停用（账号保留用于审计）")
    return {"ok": True}


@app.post("/api/backups", status_code=201)
def create_backup(request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    return create_backup_archive(db)


@app.get("/api/backups/{filename}/download")
def download_backup(filename: str, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    try:
        if backup_storage_mode() == "db":
            return Response(content=read_backup_bytes(db, filename), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{filename}"'})
        path = resolve_backup_file(filename)
        return FileResponse(path, media_type="application/zip", filename=path.name)
    except BackupError as error:
        raise HTTPException(400, str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(404, "备份文件不存在") from error


@app.post("/api/backups/{filename}/restore")
def restore_backup(filename: str, payload: BackupRestorePayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    if payload.confirm_filename != filename:
        raise HTTPException(400, "确认文件名与待恢复备份不一致")
    try:
        target = filename if backup_storage_mode() == "db" else resolve_backup_file(filename)
        res = restore_backup_archive(db, target)
        rb = int(res.get("rolled_back_count") or 0)
        _set_audit(request, target=filename, detail=f"backup={filename}; stage=COMPLETED; rolled_back={rb}", summary=f"回退至 {filename}（覆盖 {rb} 条较新操作），请及时检查数据" if rb > 0 else f"回退至 {filename}，请及时检查数据")
        return res
    except BackupError as error:
        raise HTTPException(400, str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(404, "备份文件不存在") from error
    except BackupRestoreError as error:
        _set_audit(request, target=filename, detail=f"backup={filename}; stage={error.stage}; {error}", summary=f"备份 {filename} 恢复失败（{error.stage}）")
        raise HTTPException(500, str(error)) from error


async def security_headers(request: Request, call_next):
    res = await call_next(request)
    for k, v in (
        ("X-Robots-Tag", "noindex, nofollow, noarchive"), ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"), ("Referrer-Policy", "same-origin"),
        ("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; font-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"),
    ):
        res.headers.setdefault(k, v)
    return res


app.add_middleware(BaseHTTPMiddleware, dispatch=broadcast_successful_writes)
app.add_middleware(BaseHTTPMiddleware, dispatch=enforce_rbac)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:3333", "http://127.0.0.1:3333", "http://localhost:8000", "http://127.0.0.1:8000"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"], expose_headers=["X-Refreshed-Token", DATA_EPOCH_HEADER])
app.add_middleware(BaseHTTPMiddleware, dispatch=security_headers)


@app.post("/api/orders/{order_id}/revert-draft")
def revert_sales_order_to_draft(order_id: int, request: Request, db: Session = Depends(get_db)):
    uid = _uid_from(request)
    if uid <= 0:
        raise HTTPException(403, "请使用本人账号登录后操作")
    order = revert_order_to_draft(db, order_id, user_id=uid, enforce_window=True)
    for d in db.scalars(select(EntryDraft).where(EntryDraft.entry_type == "SALES_ORDER_CONFIRM", EntryDraft.target_entity_id == order_id, EntryDraft.status == "SUBMITTED", EntryDraft.submitted_by_user_id == uid)).all():
        d.status, d.submitted_at, d.submitted_by_user_id, d.undo_snapshot_json = "DRAFT", None, None, None
    db.commit()
    return {"ok": True, "order": order_dict(load_order(db, order.id))}


@app.get("/api/drafts")
def list_entry_drafts(entry_type: str = "", include_submitted: bool = True, request: Request = None, db: Session = Depends(get_db)):
    uid = _uid_from(request)
    if uid <= 0:
        return []
    q = select(EntryDraft).where(EntryDraft.created_by_user_id == uid)
    types = [t.strip().upper() for t in entry_type.split(",") if t.strip()]
    if types:
        q = q.where(EntryDraft.entry_type.in_(types))
    now = datetime.now()
    if not include_submitted:
        q = q.where(EntryDraft.status == "DRAFT")
    else:
        q = q.where(or_(EntryDraft.status == "DRAFT", and_(EntryDraft.status == "SUBMITTED", EntryDraft.submitted_at >= now - timedelta(seconds=300))))
    rows = db.scalars(q.order_by(EntryDraft.updated_at.desc(), EntryDraft.id.desc()).limit(100)).all()
    return [item for r in rows for item in (draft_dict(r, now=now),) if not (r.status == "SUBMITTED" and not item["can_undo"])]


@app.post("/api/drafts", status_code=201)
def create_entry_draft(payload: EntryDraftPayload, request: Request, db: Session = Depends(get_db)):
    uid = _uid_from(request)
    uname = str(getattr(getattr(request, "state", None), "current_username", "") or "")
    if uid <= 0:
        raise HTTPException(403, "请使用本人账号登录后保存草稿")
    et = payload.entry_type.strip().upper()
    if et not in SUPPORTED_ENTRY_TYPES:
        raise HTTPException(400, f"不支持的草稿类型: {et}")
    if int(db.scalar(select(func.count()).select_from(EntryDraft).where(EntryDraft.created_by_user_id == uid, EntryDraft.status == "DRAFT")) or 0) >= 100:
        raise HTTPException(409, "未提交草稿数量已达上限（100条），请先清理或提交后再新建")
    row = EntryDraft(entry_type=et, status="DRAFT", title=(payload.title or et).strip()[:255], payload_json=json.dumps(payload.payload, ensure_ascii=False, default=str), created_by_user_id=uid, created_by_username=uname[:120])
    db.add(row); db.commit(); db.refresh(row)
    return draft_dict(row)


def _owned_editable_draft(db: Session, draft_id: int, request: Request, forbidden_msg: str, submitted_msg: str) -> EntryDraft:
    row = db.get(EntryDraft, draft_id)
    if not row:
        raise HTTPException(404, "草稿不存在")
    if row.created_by_user_id != _uid_from(request):
        raise HTTPException(403, forbidden_msg)
    if row.status != "DRAFT":
        raise HTTPException(409, submitted_msg)
    return row


@app.put("/api/drafts/{draft_id}")
def update_entry_draft(draft_id: int, payload: EntryDraftUpdatePayload, request: Request, db: Session = Depends(get_db)):
    row = _owned_editable_draft(db, draft_id, request, "只能编辑本人创建的草稿", "已提交记录不能直接编辑，请先在 5 分钟内撤回至草稿")
    if payload.title is not None:
        row.title = payload.title.strip()[:255]
    row.payload_json = json.dumps(payload.payload, ensure_ascii=False, default=str)
    db.commit(); db.refresh(row)
    return draft_dict(row)


@app.delete("/api/drafts/{draft_id}")
def delete_entry_draft(draft_id: int, request: Request, db: Session = Depends(get_db)):
    row = _owned_editable_draft(db, draft_id, request, "只能删除本人创建的草稿", "已提交记录不能直接删除")
    db.delete(row); db.commit()
    return {"ok": True}


def _load_draft_for_update(db: Session, draft_id: int, missing_msg: str) -> EntryDraft:
    row = db.scalar(_for_update(select(EntryDraft).where(EntryDraft.id == draft_id), db))
    if not row:
        raise HTTPException(404, missing_msg)
    return row


@app.post("/api/drafts/{draft_id}/submit", status_code=201)
def submit_entry_draft(draft_id: int, request: Request, db: Session = Depends(get_db)):
    return submit_draft(db, _load_draft_for_update(db, draft_id, "草稿不存在"), request)


@app.post("/api/drafts/{draft_id}/undo")
def undo_entry_draft(draft_id: int, request: Request, db: Session = Depends(get_db)):
    return undo_draft(db, _load_draft_for_update(db, draft_id, "提交记录不存在"), request)


@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


SCAN_PATH_PREFIXES = (".env", ".git", "wp-admin", "wp-login", "wp-content", "phpmyadmin", "adminer", ".aws", "config.php", "xmlrpc.php", "vendor/", "cgi-bin")
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if (FRONTEND_DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")


@app.get("/{full_path:path}", include_in_schema=False)
def frontend(full_path: str):
    if full_path.startswith("api/"):
        raise HTTPException(404, "API endpoint not found")
    if full_path.lower().startswith(SCAN_PATH_PREFIXES):
        raise HTTPException(404, "Not found")
    idx = FRONTEND_DIST / "index.html"
    return FileResponse(idx) if idx.exists() else {"message": "前端尚未构建，请先执行 npm --prefix frontend run build", "api_docs": "/docs"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
