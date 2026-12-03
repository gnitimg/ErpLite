from contextlib import asynccontextmanager
import asyncio
from datetime import date, datetime, time, timedelta
import json
import logging
import os
from pathlib import Path
import sys
from typing import Literal

# Vercel 保留 TZ 环境变量名，运行时默认为 UTC；业务时间按上海时区，在代码内固定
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
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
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
    ProductionMaterialReservation,
    ProductionRun,
    ProductionSetting,
    EntryDraft,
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
    RegisterPayload,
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
    ProductionRunSchedulePayload,
    ProductionRunStatusPayload,
    ProductionCompletionPayload,
    ProductionSettingsPayload,
    PurchaseCommitmentPayload,
    PurchaseCommitmentStatusPayload,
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
    _recalculate_plan_impl,
    acquire_planner_lock,
    calculate_production_end,
    list_production_runs,
    production_demand_summary,
    purchase_requirement_summary,
    recalculate_production_plan,
)
from .realtime import (
    DATA_EPOCH_CONFLICT_CODE,
    DATA_EPOCH_CONFLICT_MESSAGE,
    DATA_EPOCH_HEADER,
    RestoreBusyError,
    is_restore_request,
    list_notifications,
    parse_client_epoch,
    requires_epoch_check,
    safe_read_data_epoch,
    write_gate,
)
from .services import (
    RESERVATION_STATUSES,
    create_transaction,
    client_ip,
    effective_line_demand,
    ensure_default_admin,
    ensure_sku_available,
    hash_password,
    item_dict,
    latest_sale_out_unit_cost,
    latest_semi_finished_unit_cost,
    load_order,
    next_available_document_number,
    operation_log_dict,
    order_dict,
    order_workflow_dict,
    password_strength_ok,
    production_run_issue_unit_costs,
    production_run_net_material_cost,
    rebalance_product_reservations,
    release_order_reservations,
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
    current_role_for,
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
    "SO": ("客户订单", "SO"),
    "ST": ("库存单据", "ST"),
    "PR": ("生产批次", "PR"),
    "EP": ("外协单", "EP"),
    "RT": ("退货单", "RT"),
    "AR": ("应收单", "AR"),
    "PAY": ("收款单", "PAY"),
    "CR": ("客户抵扣", "CR"),
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 生产环境缺少 JWT 密钥等致命鉴权配置时，拒绝启动。
    validate_auth_config()
    try:
        if os.getenv("ERP_RUN_MIGRATIONS", "1").strip().lower() in {"0", "false", "no"}:
            # Serverless：迁移在部署时一次性执行，运行时只探活，避免多实例并发迁移。
            from sqlalchemy import text as _text

            with SessionLocal() as db:
                db.execute(_text("SELECT 1"))
            _app.state.database_ready = True
            yield
            return
        run_migrations()
        with SessionLocal() as db:
            if os.getenv("ERP_DISABLE_DEFAULT_ADMIN", "").strip() != "1":
                ensure_default_admin(db)
            if os.getenv("ERP_SEED_DEMO", "0").strip().lower() in {"1", "true", "yes"}:
                seed_demo(db)
            # 迁移后的旧订单、预留和自动排期也必须立即回到同一业务事实。
            recalculate_production_plan(db)
            db.commit()
        _app.state.database_ready = True
    except SQLAlchemyError as error:
        _app.state.database_ready = False
        logging.getLogger("uvicorn.error").warning("MySQL is not ready; ERP data APIs are temporarily unavailable: %s", error)
    yield


_is_prod_env = os.getenv("ERP_ENV", "dev").strip().lower() in {"production", "prod"}
app = FastAPI(
    title="轻量 ERP API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if _is_prod_env else "/docs",
    redoc_url=None if _is_prod_env else "/redoc",
    openapi_url=None if _is_prod_env else "/openapi.json",
)


async def enforce_rbac(request: Request, call_next):
    """统一 RBAC 门卫：所有 /api 业务路径按角色放行，公开路径直接通过。

    顺序上位于 CORS 内层、审计广播外层——被拒绝的请求不进入业务处理器，
    也不产生操作日志（避免未认证扫描刷爆审计表）。实时刷新信号 /api/events
    仅广播变更事件、不含业务数据，保持公开以兼容 EventSource 无法携带
    Authorization 头的限制。
    """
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
    # 每次请求按数据库当前状态校验：停用用户立即踢出，角色以库内当前值为准。
    with SessionLocal() as session:
        role, must_change_password = current_user_state_for(payload, session)
    if role is None:
        return JSONResponse(status_code=401, content={"detail": "登录状态无效，请重新登录"})
    # 网关结论下传给 endpoint / 审计：require_admin 等不得再信任 JWT 内旧角色。
    try:
        user_id = int(payload.get("sub", "0") or 0)
    except (TypeError, ValueError):
        user_id = 0
    request.state.auth_payload = payload
    request.state.current_role = role
    request.state.current_user_id = user_id
    request.state.current_username = str(payload.get("username") or "")[:120]
    if must_change_password and path not in MUST_CHANGE_PASSWORD_ALLOWED_PATHS:
        _record_write_audit_log(request, 403)
        return JSONResponse(status_code=403, content={"detail": "首次登录请先修改密码"})
    if not role_allows(role, required):
        _record_write_audit_log(request, 403)
        return JSONResponse(status_code=403, content={"detail": f"当前角色（{role}）无权执行该操作"})
    response = await call_next(request)
    if (
        response.status_code < 400
        and user_id > 0
        and path not in {"/api/version", "/api/events"}
        and should_refresh_token(payload)
    ):
        response.headers["X-Refreshed-Token"] = create_access_token(
            user_id,
            str(payload.get("username") or ""),
            role,
            str(payload.get("display_name") or ""),
            token_version=int(payload.get("tv", 0) or 0),
        )
    return response


class ChangeEventHub:
    """向当前进程中的浏览器连接广播轻量数据变更事件，并限制并发连接防耗尽。"""

    MAX_TOTAL_CONNECTIONS = 200
    MAX_CONNECTIONS_PER_IP = 10

    def __init__(self) -> None:
        self._queues: dict[asyncio.Queue[str], str] = {}
        self._sequence = 0

    def subscribe(self, ip: str = "") -> asyncio.Queue[str]:
        if len(self._queues) >= self.MAX_TOTAL_CONNECTIONS:
            raise HTTPException(429, "实时通知连接数已达上限，请稍后再试")
        normalized_ip = (ip or "").strip()[:64]
        if normalized_ip:
            per_ip = sum(1 for addr in self._queues.values() if addr == normalized_ip)
            if per_ip >= self.MAX_CONNECTIONS_PER_IP:
                raise HTTPException(429, "同一来源实时连接过多，请关闭多余标签页后重试")
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=20)
        self._queues[queue] = normalized_ip
        return queue

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        self._queues.pop(queue, None)

    def publish(self, *, source: str) -> None:
        # 公开端点只广播“有变化”信号，不携带 path/method 等业务信息。
        self._sequence += 1
        payload = json.dumps(
            {
                "id": self._sequence,
                "source": source,
                "occurred_at": datetime.now().isoformat(),
            },
            ensure_ascii=False,
        )
        for queue in tuple(self._queues):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(payload)


change_events = ChangeEventHub()


def should_auto_backup(path: str) -> bool:
    if not auto_backup_enabled():
        return False
    if not path.startswith("/api/"):
        return False
    if path.startswith(("/api/backups", "/api/operation-logs", "/api/v1/auth/")):
        return False
    if path.startswith("/api/drafts") and not path.endswith(("/submit", "/undo")):
        return False
    if path == "/api/v1/users/me/navigation":
        return False
    return True


def _record_write_audit_log(request: Request, status_code: int) -> None:
    is_write = request.method in {"POST", "PUT", "PATCH", "DELETE"}
    is_business_api = request.url.path.startswith("/api/")
    is_log_api = request.url.path.startswith("/api/operation-logs")
    if not (is_write and is_business_api and not is_log_api):
        return
    action = operation_action(request.url.path, request.method)
    target = str(getattr(request.state, "audit_target", request.url.path))[:255]
    summary = str(getattr(
        request.state,
        "audit_summary",
        f"{action}：{target}",
    ))[:500]
    try:
        with SessionLocal() as audit_db:
            audit_db.add(OperationLog(
                username=authenticated_username(request),
                action=action,
                target=target,
                method=request.method,
                path=request.url.path[:255],
                ip_address=client_ip(request)[:64],
                status="SUCCESS" if status_code < 400 else "FAILED",
                detail=str(getattr(request.state, "audit_detail", f"HTTP {status_code}")),
                business_summary=summary,
            ))
            audit_db.commit()
            if status_code < 400 and should_auto_backup(request.url.path):
                try:
                    create_auto_backup_archive(audit_db, summary)
                except Exception as backup_error:
                    logging.getLogger("uvicorn.error").warning("自动创建操作备份失败: %s", backup_error)
    except Exception as audit_error:
        logging.getLogger("uvicorn.error").warning("记录操作日志失败: %s", audit_error)


def _current_data_epoch() -> int | None:
    try:
        with SessionLocal() as epoch_db:
            return safe_read_data_epoch(epoch_db)
    except Exception:
        return None


async def broadcast_successful_writes(request: Request, call_next):
    path = request.url.path
    method = request.method
    is_write = method in {"POST", "PUT", "PATCH", "DELETE"}
    is_business_api = path.startswith("/api/")
    is_log_api = path.startswith("/api/operation-logs")
    is_login = path == "/api/v1/auth/login"
    is_restore = is_restore_request(path, method)
    needs_epoch = requires_epoch_check(path, method)

    response = None
    error = None
    epoch_blocked = False
    try:
        if is_restore:
            try:
                async with write_gate.restore(timeout=60.0):
                    response = await call_next(request)
            except RestoreBusyError:
                response = JSONResponse(
                    status_code=503,
                    content={"detail": "当前有其他用户正在提交数据，请稍后再试"},
                )
        elif needs_epoch:
            async with write_gate.writer():
                client_epoch = parse_client_epoch(request.headers.get(DATA_EPOCH_HEADER))
                if client_epoch is not None:
                    current_epoch = _current_data_epoch()
                    if current_epoch is not None and client_epoch != current_epoch:
                        request.state.audit_detail = (
                            f"HTTP 409; code={DATA_EPOCH_CONFLICT_CODE}; "
                            f"client_epoch={client_epoch}; server_epoch={current_epoch}"
                        )
                        request.state.audit_summary = "管理员已执行全局回退，拦截过期页面提交"
                        response = JSONResponse(
                            status_code=409,
                            content={
                                "detail": {
                                    "code": DATA_EPOCH_CONFLICT_CODE,
                                    "message": DATA_EPOCH_CONFLICT_MESSAGE,
                                    "current_epoch": current_epoch,
                                    "client_epoch": client_epoch,
                                }
                            },
                            headers={DATA_EPOCH_HEADER: str(current_epoch)},
                        )
                        epoch_blocked = True
                if not epoch_blocked:
                    response = await call_next(request)
        else:
            response = await call_next(request)
    except Exception as caught:
        error = caught

    if is_write and is_business_api and not is_log_api:
        status_code = response.status_code if response else 500
        _record_write_audit_log(request, status_code)
        if status_code < 400 and not is_login:
            change_events.publish(source=request.headers.get("x-erp-client-id", ""))
    if response is not None and is_business_api and path not in {"/api/events", "/api/health"}:
        if DATA_EPOCH_HEADER not in response.headers:
            epoch_val = _current_data_epoch()
            if epoch_val is not None:
                response.headers[DATA_EPOCH_HEADER] = str(epoch_val)
    if error:
        raise error
    return response


def operation_action(path: str, method: str) -> str:
    if path == "/api/v1/auth/login":
        return "登录"
    if path == "/api/v1/auth/change-password":
        return "修改密码"
    if path == "/api/v1/users/me/navigation":
        return "保存导航偏好"
    if path.startswith("/api/drafts"):
        if path.endswith("/submit"):
            return "提交草稿"
        if path.endswith("/undo"):
            return "撤回至草稿"
        return {"POST": "保存草稿", "PUT": "编辑草稿", "DELETE": "删除草稿"}.get(method, "草稿操作")
    if path == "/api/stock/inbound":
        return "物料入库"
    if path == "/api/stock/outbound":
        return "物料出库"
    if path in {"/api/stock/reconcile", "/api/stock/stocktake"}:
        return "库存盘点"
    if path == "/api/stock/documents":
        return "出入库开单"
    if path.startswith("/api/orders"):
        if path.endswith("/confirm"):
            return "确认客单"
        if path.endswith("/revert-draft"):
            return "撤回客单至草稿"
        if path.endswith("/prepare"):
            return "客单备货"
        if path.endswith("/receive-materials"):
            return "客单补料"
        if path.endswith(("/ship", "/ship-all", "/fulfill")):
            return "客单出库"
        if path.endswith("/returns"):
            return "客单退货"
        if path.endswith("/cancel"):
            return "取消客单"
        return "编辑客单" if method == "PUT" else "新建客单"
    if path.startswith("/api/external-processing"):
        return "外协回厂" if path.endswith("/return") else "外协送出"
    if path.startswith("/api/parts"):
        return {"POST": "新建零件", "PUT": "编辑零件", "DELETE": "停用零件"}.get(
            method, "零件目录"
        )
    if path.startswith("/api/products"):
        return {"POST": "新建产品", "PUT": "编辑产品", "DELETE": "停用产品"}.get(
            method, "产品目录"
        )
    if path.startswith("/api/samples"):
        return "调整样品库存"
    if path.startswith("/api/purchase"):
        if path.endswith("/commitments"):
            return "登记采购到货"
        return "采购需求"
    if path.startswith("/api/production/plan"):
        return "重算生产计划"
    if path.startswith("/api/production/runs"):
        if path.endswith("/complete"):
            return "生产完工"
        if path.endswith("/status"):
            return "生产开工/终止"
        if path.endswith("/schedule"):
            return "调整订单排产"
        return "更新生产批次"
    if path.startswith("/api/system/production-settings"):
        return "修改生产设置"
    if path.startswith("/api/system/print-settings"):
        return "修改打印设置"
    if path.startswith("/api/system/document-numbering"):
        return "修改单据编号规则"
    if path.startswith("/api/system/calendar/exceptions"):
        return "维护生产日历"
    if path.startswith("/api/finance"):
        if path.endswith("/allocate"):
            return "应收核销"
        if path.endswith("/settle"):
            return "客户退款登记"
        if "/payments" in path:
            return "收款创建"
        return "财务操作"
    if path.startswith("/api/stock/transactions") and path.endswith("/reverse"):
        return "库存流水冲销"
    if path.startswith("/api/users"):
        return {"POST": "新建用户", "PUT": "编辑用户", "DELETE": "停用用户"}.get(method, "用户管理")
    if path.startswith("/api/backups"):
        return "恢复数据备份" if path.endswith("/restore") else "创建数据备份"
    return f"{method} 操作"


@app.get("/api/operation-logs")
def operation_logs(
    keyword: str = "",
    username: str = "",
    action: str = "",
    status: str = "",
    start_date: date | None = None,
    end_date: date | None = None,
    limit: int = Query(200, ge=1, le=1000),
    request: Request = None,
    db: Session = Depends(get_db),
):
    query = select(OperationLog)
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(or_(
            OperationLog.action.ilike(token),
            OperationLog.target.ilike(token),
            OperationLog.detail.ilike(token),
            OperationLog.path.ilike(token),
        ))
    if username.strip():
        query = query.where(OperationLog.username == username.strip())
    if action.strip():
        query = query.where(OperationLog.action == action.strip())
    if status.strip():
        query = query.where(OperationLog.status == status.strip())
    if start_date:
        query = query.where(OperationLog.created_at >= datetime.combine(start_date, time.min))
    if end_date:
        query = query.where(OperationLog.created_at <= datetime.combine(end_date, time.max))
    rows = db.scalars(
        query.order_by(OperationLog.created_at.desc(), OperationLog.id.desc()).limit(limit)
    ).all()
    is_admin = getattr(getattr(request, "state", None), "current_role", None) == "ADMIN"
    items = [operation_log_dict(row) for row in rows]
    if not is_admin:
        for item in items:
            item["ip_address"] = ""
    return items


@app.get("/api/operation-logs/actions")
def operation_log_actions(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(OperationLog.action)
        .where(OperationLog.action != "")
        .distinct()
        .order_by(OperationLog.action)
    ).all()
    return list(rows)


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(_request, _error):
    return JSONResponse(status_code=503, content={"detail": "MySQL 数据库尚未就绪，请先启动本机数据库"})


def find_item(db: Session, item_id: int, kind: str | None = None) -> InventoryItem:
    item = db.get(InventoryItem, item_id)
    if not item or not item.active or (kind and item.kind != kind):
        raise HTTPException(404, "物料不存在")
    return item


def lock_active_item(db: Session, item_id: int, kind: str | None = None) -> InventoryItem:
    """读取 InventoryItem 并在 MySQL 下加 FOR UPDATE 行锁，保证与 delete_part/delete_product 互斥。

    所有会改变"能否停用"所依赖事实的写端（样品库存、采购预计、生产计划、BOM 依赖）
    都应通过此函数获取物料，而非 find_item / db.get。
    """
    query = select(InventoryItem).where(InventoryItem.id == item_id)
    if kind:
        query = query.where(InventoryItem.kind == kind)
    if db.bind and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    item = db.scalar(query)
    if not item or not item.active or (kind and item.kind != kind):
        raise HTTPException(404, "物料不存在")
    return item


def lock_active_items(db: Session, item_ids: list[int], kind: str | None = None) -> dict[int, InventoryItem]:
    """批量读取 InventoryItem 并在 MySQL 下按 id 排序加 FOR UPDATE，避免多请求并发死锁。

    用于 create_order / update_order / save_product BOM 等需要同时锁多个物料的场景。
    """
    unique_ids = sorted(set(item_ids))
    if not unique_ids:
        return {}
    query = select(InventoryItem).where(InventoryItem.id.in_(unique_ids))
    if kind:
        query = query.where(InventoryItem.kind == kind)
    query = query.order_by(InventoryItem.id)
    if db.bind and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    items = {item.id: item for item in db.scalars(query).all()}
    if len(items) != len(unique_ids):
        raise HTTPException(400, "物料不存在或已停用")
    if any(not item.active for item in items.values()):
        raise HTTPException(400, "物料不存在或已停用")
    return items


def list_items(
    db: Session,
    kind: str,
    keyword: str = "",
    include_bom: bool = False,
    stock_status: StockStatus | None = None,
    bom_status: BomStatus | None = None,
    supply_mode: Literal["STOCK", "BUY_TO_ORDER"] | None = None,
) -> list[dict]:
    query = select(InventoryItem).where(InventoryItem.kind == kind, InventoryItem.active.is_(True))
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(
            or_(InventoryItem.sku.ilike(token), InventoryItem.name.ilike(token), InventoryItem.spec.ilike(token))
        )
    if stock_status == "LOW":
        query = query.where(InventoryItem.stock_qty < InventoryItem.min_stock)
    elif stock_status == "NORMAL":
        query = query.where(InventoryItem.stock_qty >= InventoryItem.min_stock)
    if bom_status == "CONFIGURED":
        query = query.where(InventoryItem.bom_components.any())
    elif bom_status == "EMPTY":
        query = query.where(~InventoryItem.bom_components.any())
    if kind == "PART" and supply_mode:
        query = query.where(InventoryItem.supply_mode == supply_mode)
    if include_bom:
        query = query.options(selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part))
    items = db.scalars(query.order_by(InventoryItem.id.desc())).all()
    rows = []
    for item in items:
        data = item_dict(item, include_bom)
        reserved = reserved_product_quantity(db, item.id) if item.kind == "PRODUCT" else 0
        data["reserved_qty"] = reserved
        data["available_qty"] = max(float(item.stock_qty) - reserved, 0)
        rows.append(data)
    return rows


@app.get("/api/health")
def health():
    ready = bool(getattr(app.state, "database_ready", False))
    if ready:
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError:
            ready = False
            app.state.database_ready = False
    payload = {
        "status": "ok" if ready else "degraded",
        "service": "lite-erp",
        "database": "ready" if ready else "unavailable",
    }
    return payload if ready else JSONResponse(status_code=503, content=payload)


@app.get("/api/events")
async def data_change_events(request: Request):
    queue = change_events.subscribe(client_ip(request))

    async def stream():
        try:
            yield "retry: 3000\n\n"
            while not await request.is_disconnected():
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=20)
                    yield f"event: data-change\ndata: {payload}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            change_events.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/version")
def data_version(db: Session = Depends(get_db)):
    """轮询式实时刷新信号（Serverless 下替代 SSE）：返回操作日志最大序号与数据纪元。"""
    from sqlalchemy import func as _func

    version = db.scalar(select(_func.max(OperationLog.id))) or 0
    return {"version": int(version), "epoch": safe_read_data_epoch(db) or 0}


@app.get("/api/notifications")
def list_realtime_notifications(
    after_id: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
):
    return list_notifications(db, after_id=after_id, limit=limit)


REGISTER_MAX_SUCCESS_PER_HOUR = 5


def _public_register_allowed() -> bool:
    return os.getenv("ERP_ALLOW_PUBLIC_REGISTER", "1").strip().lower() not in {"0", "false", "no"}


def _default_register_role() -> str:
    configured = os.getenv("ERP_DEFAULT_REGISTER_ROLE", "OPERATOR").strip().upper()
    return "VIEWER" if configured == "VIEWER" else "OPERATOR"


@app.get("/api/v1/auth/status")
def auth_status(db: Session = Depends(get_db)):
    """公开：系统是否已初始化（用户表非空）。前端据此决定先展示注册页还是登录页。"""
    from sqlalchemy import func as _func

    count = db.scalar(select(_func.count()).select_from(User)) or 0
    return {
        "code": 0,
        "data": {
            "initialized": count > 0,
            "registration_open": (count == 0) or _public_register_allowed(),
        },
        "message": "success",
    }


@app.post("/api/v1/auth/register", status_code=201)
def register(payload: RegisterPayload, request: Request, db: Session = Depends(get_db)):
    """公开注册：第一个用户自动成为管理员，后续用户默认角色由配置决定。

    防机器人与滥用：蜜罐字段、扫描器 UA 拒绝、同 IP 成功注册频控与开放开关控制。
    """
    if looks_like_bot(request) or payload.website.strip():
        raise HTTPException(403, "请求被拒绝")
    if not password_strength_ok(payload.password):
        raise HTTPException(400, "密码强度不足：需 8 位以上且同时包含字母与数字")
    ip = client_ip(request)[:64]
    since_hour = datetime.now() - timedelta(hours=1)
    recent_success = db.scalar(
        select(func.count())
        .select_from(AuthAttempt)
        .where(
            AuthAttempt.ip_address == ip,
            AuthAttempt.action == "register",
            AuthAttempt.success.is_(True),
            AuthAttempt.created_at >= since_hour,
        )
    ) or 0
    if int(recent_success) >= REGISTER_MAX_SUCCESS_PER_HOUR:
        raise HTTPException(429, "同一来源注册账号过于频繁，请稍后再试")

    username = payload.username.strip()
    # MySQL 下用命名锁串行化“首个用户”判定，避免并发注册同时成为管理员。
    locked = False
    if db.bind is not None and db.bind.dialect.name == "mysql":
        locked = bool(db.scalar(text("SELECT GET_LOCK('erp_register', 5)")))
    try:
        from sqlalchemy import func as _func

        count = db.scalar(select(_func.count()).select_from(User)) or 0
        if count > 0 and not _public_register_allowed():
            raise HTTPException(403, "公开注册已关闭，请联系管理员创建账号")
        role = "ADMIN" if count == 0 else _default_register_role()
        existing = db.scalar(select(User.id).where(User.username == username))
        if existing:
            raise HTTPException(409, "用户名已被注册")
        user = User(
            username=username,
            password_hash=hash_password(payload.password),
            display_name=payload.display_name.strip() or username,
            role=role,
            active=True,
            must_change_password=False,
        )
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
    token = create_access_token(
        user.id,
        user.username,
        user.role,
        user.display_name or user.username,
        token_version=int(user.token_version or 0),
    )
    return {"code": 0, "data": {"token": token, "username": user.username, "display_name": user.display_name, "role": user.role, "is_first_admin": role == "ADMIN"}, "message": "success"}


@app.post("/api/v1/auth/login")
def login(payload: LoginPayload, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    if looks_like_bot(request):
        record_auth_attempt(db, ip, "login", payload.username, False)
        raise HTTPException(403, "请求被拒绝")
    if auth_rate_limited(db, ip, "login"):
        raise HTTPException(429, "尝试次数过多，请稍后再试")
    user = db.scalar(
        select(User).where(User.username == payload.username.strip(), User.active.is_(True))
    )
    if user and verify_password(payload.password, user.password_hash):
        # 密码不满足强度（如初始弱口令 12345678）则标记强制首次改密；允许登录但须立即改密。
        # 初始态系统仅含默认 admin，故"初始仅管理员可登录"由 ensure_default_admin 保证。
        if not password_strength_ok(payload.password) and not user.must_change_password:
            user.must_change_password = True
            db.commit()
        record_auth_attempt(db, ip, "login", user.username, True)
        token = create_access_token(
            user.id,
            user.username,
            user.role,
            user.display_name or user.username,
            token_version=int(user.token_version or 0),
        )
        return {"code": 0, "data": {"token": token, "username": user.username, "display_name": user.display_name or user.username, "role": user.role, "must_change_password": bool(user.must_change_password)}, "message": "success"}
    # Break-glass 应急管理员：默认关闭，仅显式开启且凭据满足强度要求时可用，登录留独立审计记录。
    credentials = emergency_admin_credentials()
    if credentials and matches_emergency_admin(payload.username, payload.password, credentials):
        db.add(OperationLog(
            username=credentials[0][:120],
            action="应急管理员登录",
            target="/api/v1/auth/login",
            method="POST",
            path="/api/v1/auth/login",
            ip_address=client_ip(request)[:64],
            status="SUCCESS",
            detail="Break-glass 应急管理员通过环境变量凭据登录",
        ))
        db.commit()
        record_auth_attempt(db, ip, "login", credentials[0], True)
        # 应急令牌只活 2 小时；网关会在每次请求时确认开关仍然开启。
        token = create_access_token(0, credentials[0], "ADMIN", "应急管理员", ttl_seconds=EMERGENCY_TOKEN_TTL_SECONDS)
        return {"code": 0, "data": {"token": token, "username": credentials[0], "display_name": "应急管理员", "role": "ADMIN"}, "message": "success"}
    record_auth_attempt(db, ip, "login", payload.username, False)
    raise HTTPException(401, "用户名或密码错误")


@app.post("/api/v1/auth/change-password")
def change_password(payload: ChangePasswordPayload, request: Request, db: Session = Depends(get_db)):
    """已登录用户修改自己的密码；新密码须满足强度要求，改完清除强制改密标志。"""
    token_payload = require_user(request)
    user_id = int(token_payload.get("sub", "0") or 0)
    if user_id <= 0:
        raise HTTPException(403, "应急管理员请通过环境变量配置凭据，不支持在线改密")
    user = db.get(User, user_id)
    if not user or not user.active:
        raise HTTPException(401, "登录状态无效，请重新登录")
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
    new_token = create_access_token(
        user.id,
        user.username,
        user.role,
        user.display_name or user.username,
        token_version=int(user.token_version or 0),
    )
    state = getattr(request, "state", None)
    if state is not None:
        state.audit_target = user.username
        state.audit_summary = "用户修改自身登录密码并使旧会话失效"
    return JSONResponse(
        content={"code": 0, "data": {"ok": True, "token": new_token}, "message": "success"},
        headers={"X-Refreshed-Token": new_token},
    )


def navigation_config_dict(user: User) -> dict:
    try:
        value = json.loads(user.navigation_config or "{}")
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def permissions_for_role(role: str) -> list[str]:
    permissions = ["business:read"]
    if role in {"OPERATOR", "ADMIN"}:
        permissions.append("business:write")
    if role == "ADMIN":
        permissions.append("system:admin")
    return permissions


@app.get("/api/v1/users/me")
def current_user(request: Request, db: Session = Depends(get_db)):
    token = extract_token(request)
    if not token:
        raise HTTPException(401, "未登录")
    try:
        payload = verify_token(token)
    except HTTPException as error:
        raise HTTPException(401, "登录状态无效，请重新登录") from error
    user_id = int(payload.get("sub", "0"))
    if user_id > 0:
        user = load_user(db, user_id)
        if user:
            return {
                "code": 0,
                "data": {
                    "username": user.username,
                    "display_name": user.display_name or user.username,
                    "role": user.role,
                    "roles": [user.role],
                    "permissions": permissions_for_role(user.role),
                    "must_change_password": bool(user.must_change_password),
                    "navigation_config": navigation_config_dict(user),
                },
                "message": "success",
            }
        raise HTTPException(401, "登录状态无效，请重新登录")
    if payload.get("role") == "ADMIN" and emergency_token_still_valid(payload):
        # 应急管理员令牌（sub=0）：开关关闭或用户名已轮换时立即失效。
        return {
            "code": 0,
            "data": {
                "username": payload.get("username", ""),
                "display_name": payload.get("display_name", ""),
                "role": "ADMIN",
                "roles": ["ADMIN"],
                "permissions": permissions_for_role("ADMIN"),
                "must_change_password": False,
                "navigation_config": {},
            },
            "message": "success",
        }
    raise HTTPException(401, "登录状态无效，请重新登录")


@app.put("/api/v1/users/me/navigation")
def update_my_navigation(
    payload: NavigationSettingsPayload,
    request: Request,
    db: Session = Depends(get_db),
):
    token = require_user(request)
    user_id = int(token.get("sub", "0") or 0)
    if user_id <= 0:
        raise HTTPException(403, "应急管理员不保存个人导航设置")
    user = db.get(User, user_id)
    if user is None or not user.active:
        raise HTTPException(401, "登录状态无效，请重新登录")
    config = payload.model_dump()
    encoded = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 3800:
        raise HTTPException(422, "导航设置过大，请减少自定义项目")
    user.navigation_config = encoded
    db.commit()
    request.state.audit_target = user.username
    request.state.audit_summary = "用户更新个人侧栏顺序与显示项"
    return {"ok": True, "navigation_config": config}


@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db)):
    active = InventoryItem.active.is_(True)
    regular_inventory = InventoryItem.kind.in_(["PART", "PRODUCT"])
    part_count = db.scalar(select(func.count()).select_from(InventoryItem).where(active, InventoryItem.kind == "PART")) or 0
    product_count = db.scalar(select(func.count()).select_from(InventoryItem).where(active, InventoryItem.kind == "PRODUCT")) or 0
    low_stock = db.scalar(
        select(func.count())
        .select_from(InventoryItem)
        .where(active, regular_inventory, InventoryItem.stock_qty < InventoryItem.min_stock)
    ) or 0
    pending_orders = db.scalar(
        select(func.count())
        .select_from(SalesOrder)
        .where(SalesOrder.status.in_([
            "DRAFT", "CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP",
            "PARTIALLY_SHIPPED",
        ]))
    ) or 0
    inventory_value = db.scalar(
        select(func.sum(InventoryItem.stock_qty * InventoryItem.cost_price)).where(active, regular_inventory)
    ) or 0
    recent_txs = db.scalars(
        select(StockTransaction)
        .options(
            selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item),
            selectinload(StockTransaction.related_order),
            selectinload(StockTransaction.related_production_run),
        )
        .order_by(StockTransaction.occurred_at.desc()).limit(6)
    ).all()
    low_items = db.scalars(
        select(InventoryItem)
        .where(active, regular_inventory, InventoryItem.stock_qty < InventoryItem.min_stock)
        .order_by(InventoryItem.stock_qty)
    ).all()
    pending_order_rows = db.scalars(
        select(SalesOrder)
        .where(SalesOrder.status.in_([
            "CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP",
            "PARTIALLY_SHIPPED",
        ]))
        .options(
            selectinload(SalesOrder.items)
            .selectinload(SalesOrderItem.product)
            .selectinload(InventoryItem.bom_components)
            .selectinload(ProductBomItem.part)
        )
        .order_by(SalesOrder.required_date, SalesOrder.order_date, SalesOrder.id)
    ).all()
    purchase_todos = purchase_requirement_summary(db)
    production_todos = production_demand_summary(db)
    shipping_todos: list[dict] = []
    for order in pending_order_rows:
        workflow = order_workflow_dict(db, order)
        todo = {
            "order_id": order.id,
            "order_no": order.order_no,
            "customer_name": order.customer_name,
            "required_date": (order.required_date or order.order_date).isoformat(),
        }
        if workflow["ready_to_ship"] and any(
            row["remaining_quantity"] > 0 for row in workflow["product_lines"]
        ):
            shipping_todos.append({**todo, "lines": workflow["product_lines"]})

    return {
        "metrics": {
            "parts": part_count,
            "products": product_count,
            "low_stock": low_stock,
            "pending_orders": pending_orders,
            "inventory_value": inventory_value,
        },
        "recent_transactions": [transaction_dict(tx) for tx in recent_txs],
        "low_stock_items": [item_dict(item) for item in low_items[:8]],
        "todos": {
            "purchase": purchase_todos,
            "production": production_todos,
            "shipping": shipping_todos,
        },
    }


@app.get("/api/parts")
def parts(
    keyword: str = "",
    stock_status: StockStatus | None = None,
    supply_mode: Literal["STOCK", "BUY_TO_ORDER"] | None = None,
    db: Session = Depends(get_db),
):
    return list_items(db, "PART", keyword, stock_status=stock_status, supply_mode=supply_mode)


@app.post("/api/parts", status_code=201)
def create_part(payload: PartPayload, db: Session = Depends(get_db)):
    ensure_sku_available(db, payload.sku)
    item = InventoryItem(kind="PART", sale_price=0, stock_qty=0, **payload.model_dump())
    item.sku = item.sku.upper()
    db.add(item)
    db.commit()
    db.refresh(item)
    return item_dict(item)


@app.put("/api/parts/{item_id}")
def update_part(item_id: int, payload: PartPayload, db: Session = Depends(get_db)):
    item = find_item(db, item_id, "PART")
    ensure_sku_available(db, payload.sku, item_id)
    for key, value in payload.model_dump().items():
        setattr(item, key, value)
    item.sku = item.sku.upper()
    db.commit()
    return item_dict(item)


@app.delete("/api/parts/{item_id}")
def delete_part(item_id: int, db: Session = Depends(get_db)):
    item = lock_active_item(db, item_id, "PART")
    if db.scalar(select(ProductBomItem.id).where(ProductBomItem.part_id == item_id).limit(1)):
        raise HTTPException(409, "该零件已用于产品 BOM，不能停用")
    if float(item.stock_qty or 0) != 0:
        raise HTTPException(409, f"该零件库存余量为 {float(item.stock_qty)}，不能停用")
    planned_commit = db.scalar(
        select(func.count(PurchaseCommitment.id)).where(
            PurchaseCommitment.part_id == item_id,
            PurchaseCommitment.status == "PLANNED",
        )
    )
    if planned_commit and planned_commit > 0:
        raise HTTPException(409, "该零件有未到货的采购预计，不能停用")
    item.active = False
    db.commit()
    return {"ok": True}


@app.get("/api/samples")
def samples(keyword: str = "", db: Session = Depends(get_db)):
    query = select(InventoryItem).where(
        InventoryItem.kind == "PRODUCT",
        InventoryItem.active.is_(True),
    )
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(
            or_(
                InventoryItem.sku.ilike(token),
                InventoryItem.name.ilike(token),
                InventoryItem.spec.ilike(token),
            )
        )
    products = db.scalars(query.order_by(InventoryItem.sku)).all()
    return [item_dict(product) for product in products]


@app.put("/api/samples/{item_id}")
def update_sample(
    item_id: int,
    payload: SamplePayload,
    db: Session = Depends(get_db),
):
    product = lock_active_item(db, item_id, "PRODUCT")
    stock_delta = payload.stock_qty - int(product.sample_stock_qty or 0)
    product.sample_stock_qty = payload.stock_qty
    if stock_delta:
        transaction = StockTransaction(
            transaction_no=serial("ST", db),
            transaction_type="SAMPLE_ADJUST",
            notes=f"{product.name} 样品库存调整为 {payload.stock_qty} {product.unit}",
        )
        db.add(transaction)
        db.flush()
        db.add(StockTransactionItem(
            transaction_id=transaction.id,
            item_id=product.id,
            quantity_change=stock_delta,
            unit_cost=0,
            inventory_bucket="SAMPLE",
            affects_primary_stock=False,
        ))
    db.commit()
    db.refresh(product)
    return item_dict(product)


@app.get("/api/products")
def products(
    keyword: str = "",
    stock_status: StockStatus | None = None,
    bom_status: BomStatus | None = None,
    db: Session = Depends(get_db),
):
    return list_items(db, "PRODUCT", keyword, True, stock_status, bom_status)


def save_product(db: Session, payload: ProductPayload, product: InventoryItem | None = None) -> InventoryItem:
    acquire_planner_lock(db)
    ensure_sku_available(db, payload.sku, product.id if product else None)
    if (
        product
        and product.requires_external_processing
        and not payload.requires_external_processing
        and (int(product.semi_finished_qty or 0) + int(product.processing_qty or 0) > 0)
    ):
        raise HTTPException(409, "该产品仍有半成品或外协在途，不能关闭外协工序")
    part_ids = [line.part_id for line in payload.components]
    if product and product.id in part_ids:
        raise HTTPException(400, "BOM 中不能包含产品自身作为零件")
    part_query = (
        select(InventoryItem)
        .where(
            InventoryItem.id.in_(part_ids),
            InventoryItem.kind == "PART",
            InventoryItem.active.is_(True),
        )
        .order_by(InventoryItem.id)
    )
    if part_ids and db.bind and db.bind.dialect.name != "sqlite":
        part_query = part_query.with_for_update()
    parts = {
        part.id: part
        for part in db.scalars(part_query).all()
    } if part_ids else {}
    if len(parts) != len(part_ids):
        raise HTTPException(400, "BOM 中包含无效零件")
    values = payload.model_dump(exclude={"components"})
    if not payload.requires_external_processing:
        values["external_process_name"] = ""
    if product is None:
        product = InventoryItem(kind="PRODUCT", stock_qty=0, **values)
        db.add(product)
        db.flush()
    else:
        for key, value in values.items():
            setattr(product, key, value)
        product.bom_components.clear()
        db.flush()
    product.sku = product.sku.upper()
    product.bom_components = [
        ProductBomItem(part_id=line.part_id, quantity=line.quantity)
        for line in payload.components
    ]
    db.flush()
    recalculate_production_plan(db)
    db.commit()
    return db.scalar(
        select(InventoryItem)
        .where(InventoryItem.id == product.id)
        .options(
            selectinload(InventoryItem.bom_components)
            .selectinload(ProductBomItem.part)
        )
    )


@app.post("/api/products", status_code=201)
def create_product(payload: ProductPayload, db: Session = Depends(get_db)):
    try:
        return item_dict(save_product(db, payload), True)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "产品数据冲突")


@app.put("/api/products/{item_id}")
def update_product(item_id: int, payload: ProductPayload, db: Session = Depends(get_db)):
    product = db.scalar(select(InventoryItem).where(InventoryItem.id == item_id).options(selectinload(InventoryItem.bom_components)))
    if not product or product.kind != "PRODUCT" or not product.active:
        raise HTTPException(404, "产品不存在")
    return item_dict(save_product(db, payload, product), True)


@app.delete("/api/products/{item_id}")
def delete_product(item_id: int, db: Session = Depends(get_db)):
    product = lock_active_item(db, item_id, "PRODUCT")
    if db.scalar(select(SalesOrderItem.id).where(SalesOrderItem.product_id == item_id).limit(1)):
        raise HTTPException(409, "该产品已有客单记录，不能停用")
    stock_fields = {
        "库存": float(product.stock_qty or 0),
        "半成品": float(product.semi_finished_qty or 0),
        "外协在制": float(product.processing_qty or 0),
        "样品库存": float(product.sample_stock_qty or 0),
    }
    nonzero = {k: v for k, v in stock_fields.items() if abs(v) > 1e-9}
    if nonzero:
        raise HTTPException(409, f"该产品仍有库存（{', '.join(f'{k}={v}' for k, v in nonzero.items())}），不能停用")
    active_run = db.scalar(
        select(func.count(ProductionRun.id)).where(
            ProductionRun.product_id == item_id,
            ProductionRun.status.in_(["PLANNED", "RUNNING"]),
        )
    )
    if active_run and active_run > 0:
        raise HTTPException(409, "该产品有未完成的生产工单，不能停用")
    active_batch = db.scalar(
        select(func.count(ExternalProcessingBatch.id)).where(
            ExternalProcessingBatch.product_id == item_id,
            ExternalProcessingBatch.status.in_(["SENT", "PARTIALLY_RETURNED"]),
        )
    )
    if active_batch and active_batch > 0:
        raise HTTPException(409, "该产品有未回厂的外协批次，不能停用")
    product.active = False
    db.commit()
    return {"ok": True}


def document_number_rule_dict(rule: DocumentNumberRule) -> dict:
    label, _default_prefix = DEFAULT_DOCUMENT_RULES[rule.document_type]
    return {
        "document_type": rule.document_type,
        "label": label,
        "prefix": rule.prefix,
        "next_number": rule.next_number,
        "digits": rule.digits,
        "preview": f"{rule.prefix}{int(rule.next_number):0{int(rule.digits)}d}",
        "updated_at": rule.updated_at.isoformat(),
    }


def ensure_document_number_rules(db: Session) -> list[DocumentNumberRule]:
    rows = {
        row.document_type: row
        for row in db.scalars(select(DocumentNumberRule)).all()
    }
    created = False
    for document_type, (_label, prefix) in DEFAULT_DOCUMENT_RULES.items():
        if document_type in rows:
            continue
        row = DocumentNumberRule(
            document_type=document_type,
            prefix=prefix,
            next_number=1,
            digits=6,
        )
        db.add(row)
        rows[document_type] = row
        created = True
    if created:
        db.commit()
    return [rows[key] for key in DEFAULT_DOCUMENT_RULES]


@app.get("/api/system/document-numbering")
def document_numbering_settings(db: Session = Depends(get_db)):
    return [document_number_rule_dict(row) for row in ensure_document_number_rules(db)]


@app.put("/api/system/document-numbering")
def update_document_numbering_settings(
    payload: DocumentNumberSettingsPayload,
    request: Request,
    db: Session = Depends(get_db),
):
    require_admin(request)
    rows = {
        row.document_type: row
        for row in db.scalars(
            select(DocumentNumberRule).with_for_update()
        ).all()
    }
    for incoming in payload.rules:
        row = rows.get(incoming.document_type)
        if row is None:
            row = DocumentNumberRule(document_type=incoming.document_type)
            db.add(row)
            rows[incoming.document_type] = row
        available_number, _preview = next_available_document_number(
            db,
            incoming.document_type,
            incoming.prefix,
            incoming.next_number,
            incoming.digits,
        )
        row.prefix = incoming.prefix
        row.next_number = available_number
        row.digits = incoming.digits
    db.commit()
    request.state.audit_target = "单据编号"
    request.state.audit_summary = "管理员更新业务单号前缀、位数与待用号码"
    return [document_number_rule_dict(rows[key]) for key in DEFAULT_DOCUMENT_RULES]


@app.get("/api/system/role-permissions")
def role_permissions():
    return [
        {
            "role": "VIEWER",
            "label": "只读",
            "read": True,
            "business_write": False,
            "system_admin": False,
            "description": "查看业务数据、报表、单据和日志；不能新增、修改或审核。",
        },
        {
            "role": "OPERATOR",
            "label": "操作员",
            "read": True,
            "business_write": True,
            "system_admin": False,
            "description": "执行接单、采购、排产、出入库、完工与收款；不能管理用户、备份和系统级规则。",
        },
        {
            "role": "ADMIN",
            "label": "管理员",
            "read": True,
            "business_write": True,
            "system_admin": True,
            "description": "拥有全部业务权限，并可管理用户、备份、编号规则和全局参数。",
        },
    ]


def production_settings_dict(settings: ProductionSetting) -> dict:
    return {
        "line_count": settings.line_count,
        "schedule_auto_snap": settings.schedule_auto_snap,
        "working_weekdays": settings.working_weekdays or "1,2,3,4,5",
        "updated_at": settings.updated_at.isoformat(),
    }


@app.get("/api/system/production-settings")
def production_settings(db: Session = Depends(get_db)):
    row = db.get(ProductionSetting, 1)
    if row is None:
        row = ProductionSetting(id=1, line_count=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return production_settings_dict(row)


@app.put("/api/system/production-settings")
def update_production_settings(
    payload: ProductionSettingsPayload,
    db: Session = Depends(get_db),
):
    row = db.get(ProductionSetting, 1)
    if row is None:
        row = ProductionSetting(id=1)
        db.add(row)
    row.line_count = payload.line_count
    row.schedule_auto_snap = payload.schedule_auto_snap
    row.working_weekdays = payload.working_weekdays.strip() or "1,2,3,4,5"
    db.flush()
    recalculate_production_plan(db)
    db.commit()
    db.refresh(row)
    return production_settings_dict(row)


def print_settings_dict(settings: ProductionSetting) -> dict:
    return {
        "paper_preset": settings.print_paper_preset,
        "width_mm": settings.print_width_mm,
        "height_mm": settings.print_height_mm,
        "header_mode": settings.print_header_mode or "none",
        "company_name": settings.print_company_name or "",
        "logo": settings.print_logo or "",
        "updated_at": settings.updated_at.isoformat(),
    }


@app.get("/api/system/print-settings")
def print_settings(db: Session = Depends(get_db)):
    row = db.get(ProductionSetting, 1)
    if row is None:
        row = ProductionSetting(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return print_settings_dict(row)


@app.put("/api/system/print-settings")
def update_print_settings(
    payload: PrintSettingsPayload,
    db: Session = Depends(get_db),
):
    row = db.get(ProductionSetting, 1)
    if row is None:
        row = ProductionSetting(id=1)
        db.add(row)
    row.print_paper_preset = payload.paper_preset
    row.print_width_mm = round(payload.width_mm, 1)
    row.print_height_mm = round(payload.height_mm, 1)
    row.print_header_mode = payload.header_mode
    row.print_company_name = payload.company_name.strip()
    logo_value = payload.logo.strip()
    if logo_value:
        allowed_prefixes = (
            "data:image/png;base64,",
            "data:image/jpeg;base64,",
            "data:image/jpg;base64,",
            "data:image/webp;base64,",
            "data:image/gif;base64,",
        )
        if not logo_value.lower().startswith(allowed_prefixes):
            raise HTTPException(400, "仅支持 PNG/JPEG/WebP/GIF 格式的图片 Logo")
    row.print_logo = logo_value
    db.commit()
    db.refresh(row)
    return print_settings_dict(row)


def calendar_exception_dict(row: ProductionCalendarException) -> dict:
    return {
        "id": row.id,
        "exception_date": row.exception_date.isoformat(),
        "is_working_day": row.is_working_day,
        "note": row.note,
        "created_at": row.created_at.isoformat(),
    }


@app.get("/api/system/calendar/exceptions")
def list_calendar_exceptions(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(ProductionCalendarException)
        .order_by(ProductionCalendarException.exception_date)
    ).all()
    return [calendar_exception_dict(row) for row in rows]


@app.post("/api/system/calendar/exceptions", status_code=201)
def create_calendar_exception(
    payload: CalendarExceptionPayload,
    request: Request = None,
    db: Session = Depends(get_db),
):
    if request is not None:
        require_admin(request)
    acquire_planner_lock(db)
    existing = db.scalar(
        select(ProductionCalendarException)
        .where(ProductionCalendarException.exception_date == payload.exception_date)
    )
    if existing:
        raise HTTPException(409, "该日期已有日历例外设置")
    row = ProductionCalendarException(
        exception_date=payload.exception_date,
        is_working_day=payload.is_working_day,
        note=payload.note.strip(),
    )
    db.add(row)
    db.flush()
    # 日历变化影响所有排期与 ETA，必须立即重算。
    recalculate_production_plan(db)
    db.commit()
    db.refresh(row)
    return calendar_exception_dict(row)


@app.delete("/api/system/calendar/exceptions/{exception_id}")
def delete_calendar_exception(
    exception_id: int,
    request: Request = None,
    db: Session = Depends(get_db),
):
    if request is not None:
        require_admin(request)
    acquire_planner_lock(db)
    row = db.get(ProductionCalendarException, exception_id)
    if not row:
        raise HTTPException(404, "日历例外不存在")
    db.delete(row)
    db.flush()
    recalculate_production_plan(db)
    db.commit()
    return {"ok": True}


@app.get("/api/production/runs")
def production_runs(status: str | None = None, db: Session = Depends(get_db)):
    return list_production_runs(db, status)


@app.post("/api/production/plan/recalculate")
def recalculate_plan(request: Request = None, db: Session = Depends(get_db)):
    """系统维护用；正常业务写入会自动重算。"""
    if request is not None:
        require_admin(request)
    acquire_planner_lock(db)
    result = recalculate_production_plan(db)
    db.commit()
    return result


@app.post("/api/production/runs/manual", status_code=201)
def create_manual_production_run(
    payload: ManualProductionRunPayload,
    db: Session = Depends(get_db),
):
    """创建独立于客单缺口的补库存生产计划。"""
    acquire_planner_lock(db)
    product = lock_active_item(db, payload.product_id, "PRODUCT")
    daily_capacity = int(product.daily_capacity or 0)
    if daily_capacity <= 0:
        raise HTTPException(409, "该产品未配置单机日产能，请先在产品目录中设置")
    if not product.bom_components:
        raise HTTPException(409, "该产品未配置 BOM，不能创建生产计划")

    settings = db.get(ProductionSetting, 1)
    line_count = max(int(settings.line_count if settings else 1), 1)
    if payload.line_slot > line_count:
        raise HTTPException(400, "生产位超出系统设置的可用范围")

    today = date.today()
    planned_start = datetime.combine(payload.planned_start_date, time.min)
    if payload.planned_start_date == today:
        planned_start = datetime.now().replace(second=0, microsecond=0)
    elif payload.planned_start_date < today:
        raise HTTPException(400, "计划开始日期不能早于今天")
    calendar = WorkingCalendar(db)
    planned_start = calendar.snap_to_working(planned_start)
    # 自主补库存与自动排产使用同一生产日历结束时间算法。
    planned_end = max(
        calculate_production_end(db, planned_start, payload.planned_quantity, daily_capacity),
        planned_start + timedelta(seconds=60),
    )

    line_conflict = db.scalar(
        select(ProductionRun.id).where(
            _active_schedule_condition(),
            ProductionRun.line_slot == payload.line_slot,
            ProductionRun.planned_start_at < planned_end,
            ProductionRun.planned_end_at > planned_start,
        ).limit(1)
    )
    if line_conflict:
        raise HTTPException(409, "该生产位在所选日期已有确认排期")

    mold_slot = None
    for slot in range(1, max(int(product.mold_count or 1), 1) + 1):
        conflict = db.scalar(
            select(ProductionRun.id).where(
                _active_schedule_condition(),
                ProductionRun.product_id == product.id,
                ProductionRun.mold_slot == slot,
                ProductionRun.planned_start_at < planned_end,
                ProductionRun.planned_end_at > planned_start,
            ).limit(1)
        )
        if not conflict:
            mold_slot = slot
            break
    if mold_slot is None:
        raise HTTPException(409, "该产品在所选日期没有可用模具")

    run = ProductionRun(
        run_no=serial("PR", db),
        product_id=product.id,
        line_slot=payload.line_slot,
        mold_slot=mold_slot,
        planned_quantity=payload.planned_quantity,
        produced_quantity=0,
        planned_start_at=planned_start,
        planned_end_at=planned_end,
        effective_daily_capacity=daily_capacity,
        schedule_locked=True,
        source_type="REPLENISHMENT",
        notes=payload.notes.strip(),
        status="PLANNED",
        workflow_version=2,
    )
    db.add(run)
    db.flush()
    # 全量重算：自动把新建固定补库批次纳入 fixed_runs 并清理旧的未锁定自动批次，避免翻倍排产。
    recalculate_production_plan(db)
    db.commit()
    return next(row for row in list_production_runs(db) if row["id"] == run.id)


@app.put("/api/production/runs/{run_id}/status")
def update_production_run_status(
    run_id: int,
    payload: ProductionRunStatusPayload,
    db: Session = Depends(get_db),
):
    acquire_planner_lock(db)
    run = db.scalar(
        select(ProductionRun)
        .where(ProductionRun.id == run_id)
        .options(
            selectinload(ProductionRun.product)
            .selectinload(InventoryItem.bom_components)
            .selectinload(ProductBomItem.part),
            selectinload(ProductionRun.allocations),
            selectinload(ProductionRun.material_reservations),
        )
        .with_for_update()
    )
    if not run:
        raise HTTPException(404, "生产批次不存在")
    consumption_tx = None
    inbound_tx = None
    if payload.status == "RUNNING":
        if run.status != "PLANNED":
            raise HTTPException(409, "只有待生产批次可以开始生产")
        if not run.product.bom_components:
            raise HTTPException(409, "产品未配置 BOM，不能开始生产")
        reservation_map = {
            r.part_id: float(r.quantity)
            for r in run.material_reservations
            if r.status == "ACTIVE"
        }
        for component in run.product.bom_components:
            required = float(component.quantity) * int(run.planned_quantity)
            reserved = reservation_map.get(component.part_id, 0.0)
            if reserved + 1e-9 < required:
                raise HTTPException(
                    409,
                    f"物料 {component.part.sku} {component.part.name} 预留不足："
                    f"需要 {required:g}，已预留 {reserved:g}，缺口 {required - reserved:g}",
                )
        component_changes = [
            (
                component.part,
                -float(component.quantity) * int(run.planned_quantity),
                component.part.cost_price,
            )
            for component in run.product.bom_components
        ]
        consumption_tx = create_transaction(
            db,
            "PRODUCTION_OUT",
            component_changes,
            f"生产批次 {run.run_no} 开工领料，BOM 自动出库",
            related_production_run_id=run.id,
            occurred_at=datetime.now(),
        )
        run.status = "RUNNING"
        run.schedule_locked = True
        run.actual_start_at = datetime.now()
        if run.workflow_version < 2:
            run.workflow_version = 2
        for reservation in run.material_reservations:
            if reservation.status == "ACTIVE":
                reservation.status = "CONSUMED"
    elif payload.status == "CANCELLED":
        if run.status != "PLANNED":
            raise HTTPException(409, "已开工批次请使用终止生产；未开工批次才能直接取消")
        run.status = "CANCELLED"
        for reservation in run.material_reservations:
            if reservation.status == "ACTIVE":
                reservation.status = "RELEASED"
    elif payload.status == "TERMINATED":
        if run.status != "RUNNING":
            raise HTTPException(409, "只有生产中批次可以终止生产")
        if payload.qualified_quantity is None:
            raise HTTPException(400, "终止生产必须填写合格数量")
        qualified = int(payload.qualified_quantity)
        scrap = int(payload.scrap_quantity)
        if qualified < 0 or scrap < 0:
            raise HTTPException(400, "合格数量和报废数量不能为负")
        if qualified + scrap > int(run.planned_quantity):
            raise HTTPException(400, "合格数量与报废数量之和不能超过计划数量")
        unproduced = int(run.planned_quantity) - qualified - scrap
        if unproduced > 0:
            # 退料按本批次领料时点成本快照计价，保持净材料成本可复算。
            issue_costs = production_run_issue_unit_costs(db, run.id)
            return_changes = [
                (
                    component.part,
                    float(component.quantity) * unproduced,
                    issue_costs.get(component.part_id, component.part.cost_price) or component.part.cost_price,
                )
                for component in run.product.bom_components
            ]
            create_transaction(
                db,
                "PRODUCTION_RETURN",
                return_changes,
                payload.termination_reason or f"生产批次 {run.run_no} 终止退料，未生产 {unproduced} 套",
                related_production_run_id=run.id,
                occurred_at=datetime.now(),
            )
        external_required = bool(run.product.requires_external_processing)
        # 终止入库成本 = 净材料成本（领料 - 退料）÷ 合格数量；报废不入库、不摊成本。
        net_material_cost = production_run_net_material_cost(db, run.id)
        terminated_unit_cost = net_material_cost / qualified if qualified > 0 else float(run.product.cost_price)
        if qualified > 0:
            inbound_tx = create_transaction(
                db,
                "SEMI_FINISHED_IN" if external_required else "ASSEMBLY_IN",
                [(run.product, qualified, round(terminated_unit_cost, 2))],
                f"生产批次 {run.run_no} 终止入库，合格 {qualified}、报废 {scrap}",
                related_production_run_id=run.id,
                occurred_at=datetime.now(),
                apply_inventory=not external_required,
            )
            if external_required:
                run.product.semi_finished_qty = int(run.product.semi_finished_qty or 0) + qualified
        run.status = "TERMINATED"
        run.produced_quantity = qualified
        run.scrap_quantity = scrap
        run.terminated_at = datetime.now()
        run.termination_reason = payload.termination_reason.strip()
        run.actual_end_at = datetime.now()
        allocatable = qualified
        for allocation in sorted(run.allocations, key=lambda row: row.sequence):
            fulfilled = min(int(allocation.quantity), allocatable)
            if fulfilled <= 0:
                db.delete(allocation)
                continue
            allocation.quantity = fulfilled
            allocation.estimated_completion_at = run.actual_end_at
            allocatable -= fulfilled
        if not external_required:
            rebalance_product_reservations(db, {run.product_id})
    recalculate_production_plan(db)
    db.commit()
    return {
        "ok": True,
        "run_id": run_id,
        "status": run.status,
        "consumption_transaction_id": consumption_tx.id if consumption_tx else None,
        "inbound_transaction_id": inbound_tx.id if inbound_tx else None,
    }


@app.get("/api/production/demands")
def production_demands(db: Session = Depends(get_db)):
    return production_demand_summary(db)


@app.get("/api/purchase/requirements")
def purchase_requirements(db: Session = Depends(get_db)):
    return purchase_requirement_summary(db)


def purchase_commitment_dict(row: PurchaseCommitment) -> dict:
    return {
        "id": row.id,
        "part_id": row.part_id,
        "part_sku": row.part.sku,
        "part_name": row.part.name,
        "unit": row.part.unit,
        "quantity": row.quantity,
        "expected_arrival_at": row.expected_arrival_at.isoformat(),
        "status": row.status,
        "supplier_text": row.supplier_text,
        "notes": row.notes,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


@app.get("/api/purchase/commitments")
def list_purchase_commitments(
    status: str | None = None,
    db: Session = Depends(get_db),
):
    query = select(PurchaseCommitment).options(selectinload(PurchaseCommitment.part))
    if status and status.strip():
        query = query.where(PurchaseCommitment.status == status.strip().upper())
    rows = db.scalars(
        query.order_by(PurchaseCommitment.expected_arrival_at, PurchaseCommitment.id)
    ).all()
    return [purchase_commitment_dict(row) for row in rows]


@app.post("/api/purchase/commitments", status_code=201)
def create_purchase_commitment(
    payload: PurchaseCommitmentPayload,
    db: Session = Depends(get_db),
):
    acquire_planner_lock(db)
    part = lock_active_item(db, payload.part_id, "PART")
    commitment = PurchaseCommitment(
        part_id=part.id,
        quantity=payload.quantity,
        expected_arrival_at=datetime.combine(payload.expected_arrival_date, time.min),
        status="PLANNED",
        supplier_text=payload.supplier_text.strip(),
        notes=payload.notes.strip(),
    )
    db.add(commitment)
    db.flush()
    recalculate_production_plan(db)
    db.commit()
    db.refresh(commitment)
    commitment.part = part
    return purchase_commitment_dict(commitment)


@app.put("/api/purchase/commitments/{commitment_id}/status")
def update_purchase_commitment_status(
    commitment_id: int,
    payload: PurchaseCommitmentStatusPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    acquire_planner_lock(db)
    commitment = db.scalar(
        select(PurchaseCommitment)
        .where(PurchaseCommitment.id == commitment_id)
        .options(selectinload(PurchaseCommitment.part))
    )
    if not commitment:
        raise HTTPException(404, "采购到货记录不存在")
    VALID_TRANSITIONS = {
        "PLANNED": {"ARRIVED", "CANCELLED"},
    }
    allowed = VALID_TRANSITIONS.get(commitment.status, set())
    if payload.status not in allowed:
        raise HTTPException(
            409,
            f"采购记录当前状态为 {commitment.status}，不能变更为 {payload.status}；"
            "ARRIVED 和 CANCELLED 为终态",
        )
    if payload.status == "ARRIVED" and payload.receive_stock:
        part = lock_active_item(db, commitment.part_id, "PART")
        unit_cost = payload.unit_cost if payload.unit_cost is not None else float(part.cost_price or 0)
        tx = create_transaction(
            db,
            "PURCHASE_IN",
            [(part, float(commitment.quantity), unit_cost)],
            commitment.notes or f"采购到货 #{commitment.id} 自动入库",
            occurred_at=datetime.now(),
            counterparty_name=commitment.supplier_text,
        )
        commitment.related_transaction_id = tx.id
    commitment.status = payload.status
    db.flush()
    recalculate_production_plan(db)
    if payload.status == "ARRIVED":
        record_submitted_draft(
            db,
            request=request,
            entry_type="PURCHASE_ARRIVAL",
            title=f"采购到货 #{commitment.id}（{commitment.part.name if commitment.part else ''}）",
            payload={"commitment_id": commitment.id, **payload.model_dump(mode="json")},
            target_entity_type="PurchaseCommitment",
            target_entity_id=commitment.id,
            undo_snapshot={
                "commitment_id": commitment.id,
                "related_transaction_id": commitment.related_transaction_id,
            },
        )
    db.commit()
    return purchase_commitment_dict(commitment)


@app.delete("/api/purchase/commitments/{commitment_id}")
def delete_purchase_commitment(commitment_id: int, db: Session = Depends(get_db)):
    acquire_planner_lock(db)
    commitment = db.get(PurchaseCommitment, commitment_id)
    if not commitment:
        raise HTTPException(404, "采购到货记录不存在")
    if commitment.status == "ARRIVED":
        raise HTTPException(409, "已到货的记录不能删除")
    db.delete(commitment)
    recalculate_production_plan(db)
    db.commit()
    return {"ok": True}


@app.post("/api/production/runs/{run_id}/complete", status_code=201)
def complete_production_run(
    run_id: int,
    payload: ProductionCompletionPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    acquire_planner_lock(db)
    query = (
        select(ProductionRun)
        .where(ProductionRun.id == run_id)
        .options(
            selectinload(ProductionRun.product)
            .selectinload(InventoryItem.bom_components)
            .selectinload(ProductBomItem.part),
            selectinload(ProductionRun.allocations),
            selectinload(ProductionRun.material_reservations),
        )
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    run = db.scalar(query)
    if not run:
        raise HTTPException(404, "生产批次不存在")
    if run.status not in {"PLANNED", "RUNNING"}:
        raise HTTPException(409, "只有待完工批次可以办理生产入库")
    if not run.product.bom_components:
        raise HTTPException(409, "产品未配置 BOM，不能办理生产入库")
    qualified = int(payload.qualified_quantity)
    scrap = int(payload.scrap_quantity)
    if qualified <= 0:
        raise HTTPException(400, "合格数量必须大于 0")
    if scrap < 0:
        raise HTTPException(400, "报废数量不能为负")
    total_consumed = qualified + scrap
    occurred_at = datetime.combine(payload.completion_date, time.min)
    direct_planned_completion = run.status == "PLANNED"
    prev_run_status = run.status
    prev_run_allocs = [
        {
            "order_item_id": a.order_item_id,
            "quantity": int(a.quantity),
            "sequence": int(a.sequence),
            "estimated_completion_at": a.estimated_completion_at.isoformat() if a.estimated_completion_at else None,
        }
        for a in run.allocations
    ]
    existing_run_tx_ids = set(
        db.scalars(select(StockTransaction.id).where(StockTransaction.related_production_run_id == run.id)).all()
    )
    consumption_tx = db.scalar(
        select(StockTransaction)
        .where(
            StockTransaction.related_production_run_id == run.id,
            StockTransaction.transaction_type == "PRODUCTION_OUT",
        )
        .order_by(StockTransaction.id.desc())
    )
    if consumption_tx is None:
        component_changes = [
            (
                component.part,
                -float(component.quantity) * total_consumed,
                component.part.cost_price,
            )
            for component in run.product.bom_components
        ]
        consumption_tx = create_transaction(
            db,
            "PRODUCTION_OUT",
            component_changes,
            payload.notes or (
                f"生产批次 {run.run_no} 完工倒冲"
                if direct_planned_completion
                else f"生产批次 {run.run_no} 历史开工领料补记"
            ),
            related_production_run_id=run.id,
            occurred_at=occurred_at if direct_planned_completion else (run.actual_start_at or occurred_at),
        )
    elif total_consumed != int(run.planned_quantity):
        variance = total_consumed - int(run.planned_quantity)
        # 少产退料按本批次领料时点成本快照计价；超产补领从仓库实时扣料，按当前仓库均价计价。
        issue_costs = production_run_issue_unit_costs(db, run.id) if variance < 0 else {}
        create_transaction(
            db,
            "PRODUCTION_OUT" if variance > 0 else "PRODUCTION_RETURN",
            [
                (
                    component.part,
                    -float(component.quantity) * variance,
                    (
                        component.part.cost_price
                        if variance > 0
                        else (issue_costs.get(component.part_id, component.part.cost_price) or component.part.cost_price)
                    ),
                )
                for component in run.product.bom_components
            ],
            payload.notes or (
                f"生产批次 {run.run_no} 超产补领"
                if variance > 0
                else f"生产批次 {run.run_no} 少产退料"
            ),
            related_production_run_id=run.id,
            occurred_at=occurred_at,
        )
    if direct_planned_completion:
        consumed_by_part = {
            component.part_id: float(component.quantity) * total_consumed
            for component in run.product.bom_components
        }
        for reservation in run.material_reservations:
            if reservation.status == "ACTIVE":
                reservation.quantity = consumed_by_part.get(reservation.part_id, 0.0)
                reservation.status = "CONSUMED"
        run.actual_start_at = occurred_at
    external_required = bool(run.product.requires_external_processing)
    # 完工成本 = 本批次净材料成本（含超产补领、扣少产退料）÷ 合格数量。
    # 报废消耗的材料由合格品吸收，全部按领料时点快照，不用完工时点零件均价。
    net_material_cost = production_run_net_material_cost(db, run.id)
    finished_unit_cost = net_material_cost / qualified if qualified > 0 else float(run.product.cost_price)
    inbound_tx = create_transaction(
        db,
        "SEMI_FINISHED_IN" if external_required else "ASSEMBLY_IN",
        [(run.product, qualified, round(finished_unit_cost, 2))],
        payload.notes or (
            f"生产批次 {run.run_no} 半成品入库，待{run.product.external_process_name}"
            if external_required
            else f"生产批次 {run.run_no} 完工入库"
        ),
        related_production_run_id=run.id,
        occurred_at=occurred_at,
        apply_inventory=not external_required,
    )
    if external_required:
        run.product.semi_finished_qty = int(run.product.semi_finished_qty or 0) + qualified
    run.produced_quantity = qualified
    run.scrap_quantity = scrap
    run.status = "COMPLETED"
    run.actual_end_at = datetime.combine(payload.completion_date, time.min)
    allocatable = qualified
    for allocation in sorted(run.allocations, key=lambda row: row.sequence):
        fulfilled = min(int(allocation.quantity), allocatable)
        if fulfilled <= 0:
            db.delete(allocation)
            continue
        allocation.quantity = fulfilled
        allocation.estimated_completion_at = run.actual_end_at
        allocatable -= fulfilled
    if not external_required:
        rebalance_product_reservations(db, {run.product_id})
    plan = recalculate_production_plan(db)
    db.flush()
    created_run_tx_ids = [
        int(tx_id)
        for tx_id in db.scalars(
            select(StockTransaction.id)
            .where(StockTransaction.related_production_run_id == run.id)
            .order_by(StockTransaction.id.desc())
        ).all()
        if tx_id not in existing_run_tx_ids
    ]
    record_submitted_draft(
        db,
        request=request,
        entry_type="PRODUCTION_COMPLETE",
        title=f"生产完工 {run.run_no}（{run.product.name}）",
        payload={"run_id": run.id, **payload.model_dump(mode="json")},
        target_entity_type="ProductionRun",
        target_entity_id=run.id,
        undo_snapshot={
            "run_id": run.id,
            "created_transaction_ids": created_run_tx_ids,
            "prev_status": prev_run_status,
            "prev_allocations": prev_run_allocs,
        },
    )
    db.commit()
    return {
        "transaction_id": inbound_tx.id,
        "consumption_transaction_id": consumption_tx.id,
        "run_id": run.id,
        "planned_quantity": run.planned_quantity,
        "qualified_quantity": qualified,
        "scrap_quantity": scrap,
        "excess_quantity": max(total_consumed - int(run.planned_quantity), 0),
        "net_material_cost": round(net_material_cost, 2),
        "finished_unit_cost": round(finished_unit_cost, 2),
        "inventory_bucket": "SEMI_FINISHED" if external_required else "FINISHED",
        "plan": plan,
    }


def external_batch_dict(batch: ExternalProcessingBatch) -> dict:
    return {
        "id": batch.id,
        "batch_no": batch.batch_no,
        "product_id": batch.product_id,
        "product_sku": batch.product.sku,
        "product_name": batch.product.name,
        "unit": batch.product.unit,
        "process_name": batch.process_name_snapshot,
        "supplier": batch.supplier,
        "quantity": batch.quantity,
        "returned_quantity": batch.returned_quantity,
        "scrap_quantity": int(getattr(batch, "scrap_quantity", 0) or 0),
        "remaining_quantity": max(
            batch.quantity - batch.returned_quantity - int(getattr(batch, "scrap_quantity", 0) or 0),
            0,
        ),
        "status": batch.status,
        "notes": batch.notes,
        "sent_at": batch.sent_at.isoformat(),
        "expected_return_at": batch.expected_return_at.isoformat() if batch.expected_return_at else None,
        "processing_cost": float(batch.processing_cost or 0),
        "returned_at": batch.returned_at.isoformat() if batch.returned_at else None,
    }


@app.get("/api/external-processing")
def external_processing(db: Session = Depends(get_db)):
    products = db.scalars(
        select(InventoryItem)
        .where(
            InventoryItem.kind == "PRODUCT",
            InventoryItem.active.is_(True),
            InventoryItem.requires_external_processing.is_(True),
        )
        .order_by(InventoryItem.sku)
    ).all()
    batches = db.scalars(
        select(ExternalProcessingBatch)
        .options(selectinload(ExternalProcessingBatch.product))
        .order_by(ExternalProcessingBatch.sent_at.desc(), ExternalProcessingBatch.id.desc())
    ).all()
    return {
        "products": [item_dict(product) for product in products],
        "batches": [external_batch_dict(batch) for batch in batches],
    }


@app.post("/api/external-processing/send", status_code=201)
def send_external_processing(
    payload: ExternalProcessingSendPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    acquire_planner_lock(db)
    product = lock_active_item(db, payload.product_id, "PRODUCT")
    if not product.requires_external_processing or not product.external_process_name:
        raise HTTPException(409, "该产品未配置外协工序")
    if int(product.semi_finished_qty or 0) < payload.quantity:
        raise HTTPException(
            409,
            f"{product.name} 半成品不足，当前 {int(product.semi_finished_qty or 0)} {product.unit}",
        )
    occurred_at = datetime.combine(payload.occurred_date, time.min)
    lead_days = int(payload.lead_days or 0)
    if lead_days <= 0:
        lead_days = int(product.default_external_lead_days or 0)
    # 优先级：明确填写预计回厂时间 > 本次加工天数 > 产品默认周期。
    if payload.expected_return_at is not None:
        expected_return_at = payload.expected_return_at
        if expected_return_at.tzinfo is not None:
            expected_return_at = expected_return_at.astimezone().replace(tzinfo=None)
    else:
        expected_return_at = occurred_at + timedelta(days=lead_days) if lead_days > 0 else None
    # 快照本批次送出时的半成品单位材料成本，回厂时直接使用，不受后续生产影响。
    semi_unit_snapshot = latest_semi_finished_unit_cost(db, product.id, product.cost_price)
    outbound_tx = create_transaction(
        db,
        "PROCESS_OUT",
        [(product, -payload.quantity, semi_unit_snapshot)],
        payload.notes or f"{product.external_process_name}外协送出",
        occurred_at=occurred_at,
        counterparty_name=payload.supplier,
        apply_inventory=False,
    )
    product.semi_finished_qty = int(product.semi_finished_qty or 0) - payload.quantity
    product.processing_qty = int(product.processing_qty or 0) + payload.quantity
    batch = ExternalProcessingBatch(
        batch_no=serial("EP", db),
        product_id=product.id,
        process_name_snapshot=product.external_process_name,
        supplier=payload.supplier.strip(),
        quantity=payload.quantity,
        outbound_transaction_id=outbound_tx.id,
        notes=payload.notes.strip(),
        sent_at=occurred_at,
        expected_return_at=expected_return_at,
        processing_cost=round(float(payload.processing_cost or 0), 2),
    )
    db.add(batch)
    db.flush()
    recalculate_production_plan(db)
    db.flush()
    record_submitted_draft(
        db,
        request=request,
        entry_type="EXTERNAL_SEND",
        title=f"外协送出 {batch.batch_no}（{product.name}）",
        payload=payload.model_dump(mode="json"),
        target_entity_type="ExternalProcessingBatch",
        target_entity_id=batch.id,
        undo_snapshot={"batch_id": batch.id},
    )
    db.commit()
    db.refresh(batch)
    batch.product = product
    return external_batch_dict(batch)


@app.post("/api/external-processing/{batch_id}/return", status_code=201)
def return_external_processing(
    batch_id: int,
    payload: ExternalProcessingReturnPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    acquire_planner_lock(db)
    query = (
        select(ExternalProcessingBatch)
        .where(ExternalProcessingBatch.id == batch_id)
        .options(selectinload(ExternalProcessingBatch.product))
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    batch = db.scalar(query)
    if not batch:
        raise HTTPException(404, "外协批次不存在")
    lock_active_item(db, batch.product_id, "PRODUCT")
    good_qty = int(payload.quantity or 0)
    scrap_qty = int(payload.scrap_quantity or 0)
    total_settled = good_qty + scrap_qty
    remaining = max(batch.quantity - batch.returned_quantity - int(batch.scrap_quantity or 0), 0)
    if total_settled > remaining:
        raise HTTPException(409, f"本批次最多还能处理 {remaining} {batch.product.unit}")
    if int(batch.product.processing_qty or 0) < total_settled:
        raise HTTPException(409, "产品外协在途数量异常，请刷新后重试")
    occurred_at = datetime.combine(payload.occurred_date, time.min)
    inbound_tx = None
    if good_qty > 0:
        outbound_line = db.scalar(
            select(StockTransactionItem)
            .where(StockTransactionItem.transaction_id == batch.outbound_transaction_id)
            .limit(1)
        )
        semi_unit_cost = (
            float(outbound_line.unit_cost)
            if outbound_line and outbound_line.unit_cost is not None
            else float(batch.product.cost_price)
        )
        per_unit_processing = float(batch.processing_cost or 0) / max(int(batch.quantity), 1)
        # 本次损耗的材料与外协加工费由本次合格回厂成品吸收。
        return_unit_cost = round((total_settled * (semi_unit_cost + per_unit_processing)) / good_qty, 2)
        inbound_tx = create_transaction(
            db,
            "PROCESS_RETURN_IN",
            [(batch.product, good_qty, return_unit_cost)],
            payload.notes or f"{batch.process_name_snapshot}外协回厂",
            occurred_at=occurred_at,
            counterparty_name=batch.supplier,
        )
    prev_status = batch.status
    prev_returned_at = batch.returned_at.isoformat() if batch.returned_at else None
    batch.product.processing_qty = int(batch.product.processing_qty or 0) - total_settled
    batch.returned_quantity += good_qty
    batch.scrap_quantity = int(batch.scrap_quantity or 0) + scrap_qty
    batch.status = (
        "RETURNED"
        if (batch.returned_quantity + int(batch.scrap_quantity or 0)) >= batch.quantity
        else "PARTIALLY_RETURNED"
    )
    batch.returned_at = occurred_at
    if good_qty > 0:
        rebalance_product_reservations(db, {batch.product_id})
    plan = recalculate_production_plan(db)
    record_submitted_draft(
        db,
        request=request,
        entry_type="EXTERNAL_RETURN",
        title=f"外协回厂 {batch.batch_no}（合格 {good_qty}/损耗 {scrap_qty}）",
        payload={"batch_id": batch.id, **payload.model_dump(mode="json")},
        target_entity_type="ExternalProcessingBatch",
        target_entity_id=batch.id,
        undo_snapshot={
            "batch_id": batch.id,
            "good_qty": good_qty,
            "scrap_qty": scrap_qty,
            "transaction_id": inbound_tx.id if inbound_tx else None,
            "prev_status": prev_status,
            "prev_returned_at": prev_returned_at,
        },
    )
    db.commit()
    return {
        "batch": external_batch_dict(batch),
        "transaction_id": inbound_tx.id if inbound_tx else None,
        "plan": plan,
    }


def _active_schedule_condition():
    return or_(
        ProductionRun.status == "RUNNING",
        and_(
            ProductionRun.status == "PLANNED",
            ProductionRun.schedule_locked.is_(True),
        ),
    )


@app.put("/api/production/runs/{run_id}/schedule")
def update_production_run_schedule(
    run_id: int,
    payload: ProductionRunSchedulePayload,
    db: Session = Depends(get_db),
):
    acquire_planner_lock(db)
    run = db.scalar(
        select(ProductionRun)
        .where(ProductionRun.id == run_id)
        .options(selectinload(ProductionRun.allocations))
        .with_for_update()
    )
    if not run:
        raise HTTPException(404, "生产批次不存在")
    if run.status != "PLANNED":
        raise HTTPException(409, "只有待生产批次可以调整排期")
    settings = db.get(ProductionSetting, 1)
    line_count = max(int(settings.line_count if settings else 1), 1)
    if payload.line_slot > line_count:
        raise HTTPException(400, "生产位超出系统设置的可用范围")

    planned_start = payload.planned_start_at
    if planned_start.tzinfo is not None:
        planned_start = planned_start.astimezone().replace(tzinfo=None)
    if planned_start < datetime.now() - timedelta(minutes=1):
        raise HTTPException(400, "排产开始时间不能早于当前时间")
    calendar = WorkingCalendar(db)
    if payload.allow_non_working_days:
        rate = max(float(run.effective_daily_capacity or 0), 1e-6)
        planned_end = max(
            planned_start + timedelta(days=float(run.planned_quantity) / rate),
            planned_start + timedelta(seconds=60),
        )
    else:
        planned_end = max(
            calculate_production_end(
                db, planned_start, run.planned_quantity, run.effective_daily_capacity
            ),
            planned_start + timedelta(seconds=60),
        )
        if payload.check_non_working_days:
            non_working = calendar.non_working_dates_in_span(planned_start, planned_end)
            if non_working:
                raise HTTPException(
                    409,
                    detail={
                        "code": "NON_WORKING_DAY_CONFLICT",
                        "message": f"该排期占用节假日/周末时间（{', '.join(non_working[:5])}），是否保存？",
                        "dates": non_working,
                    },
                )

    line_conflict = db.scalar(
        select(ProductionRun.id).where(
            ProductionRun.id != run.id,
            _active_schedule_condition(),
            ProductionRun.line_slot == payload.line_slot,
            ProductionRun.planned_start_at < planned_end,
            ProductionRun.planned_end_at > planned_start,
        ).limit(1)
    )
    if line_conflict:
        raise HTTPException(409, "该生产位在所选时间段已有确认排期")

    mold_count = max(int(run.product.mold_count or 1), 1)
    chosen_mold_slot = None
    preferred_slots = [run.mold_slot] + [
        slot for slot in range(1, mold_count + 1) if slot != run.mold_slot
    ]
    for mold_slot in preferred_slots:
        mold_conflict = db.scalar(
            select(ProductionRun.id).where(
                ProductionRun.id != run.id,
                _active_schedule_condition(),
                ProductionRun.product_id == run.product_id,
                ProductionRun.mold_slot == mold_slot,
                ProductionRun.planned_start_at < planned_end,
                ProductionRun.planned_end_at > planned_start,
            ).limit(1)
        )
        if not mold_conflict:
            chosen_mold_slot = mold_slot
            break
    if chosen_mold_slot is None:
        raise HTTPException(409, "该产品在所选时间段没有可用模具")

    run.line_slot = payload.line_slot
    run.mold_slot = chosen_mold_slot
    run.planned_start_at = planned_start
    run.planned_end_at = planned_end
    run.schedule_locked = True
    cumulative = 0
    rate = max(float(run.effective_daily_capacity or 0), 1e-6)
    for allocation in sorted(run.allocations, key=lambda row: row.sequence):
        cumulative += int(allocation.quantity or 0)
        if payload.allow_non_working_days:
            allocation.estimated_completion_at = max(
                planned_start + timedelta(days=cumulative / rate),
                planned_start + timedelta(seconds=60),
            )
        else:
            allocation.estimated_completion_at = max(
                calculate_production_end(db, planned_start, cumulative, rate),
                planned_start + timedelta(seconds=60),
            )
    db.flush()
    recalculate_production_plan(db)
    db.commit()
    return next(
        row for row in list_production_runs(db) if row["id"] == run_id
    )


@app.delete("/api/production/runs/{run_id}/schedule")
def unlock_production_run_schedule(
    run_id: int,
    db: Session = Depends(get_db),
):
    acquire_planner_lock(db)
    run = db.get(ProductionRun, run_id)
    if not run:
        raise HTTPException(404, "生产批次不存在")
    if run.status != "PLANNED":
        raise HTTPException(409, "只有待生产批次可以恢复自动排期")
    if run.source_type == "REPLENISHMENT":
        raise HTTPException(409, "自主补库存计划不存在自动排产来源，不能恢复为系统建议")
    run.schedule_locked = False
    recalculate_production_plan(db)
    db.commit()
    return {"ok": True}


@app.get("/api/inventory")
def inventory(
    kind: str | None = None,
    low_stock: bool = False,
    stock_status: StockStatus | None = None,
    keyword: str = "",
    db: Session = Depends(get_db),
    include_inactive: bool = False,
):
    query = select(InventoryItem).where(
        InventoryItem.kind.in_(["PART", "PRODUCT"]),
    )
    if not include_inactive:
        query = query.where(InventoryItem.active.is_(True))
    if kind in {"PART", "PRODUCT"}:
        query = query.where(InventoryItem.kind == kind)
    if stock_status == "LOW" or (stock_status is None and low_stock):
        query = query.where(InventoryItem.stock_qty < InventoryItem.min_stock)
    elif stock_status == "NORMAL":
        query = query.where(InventoryItem.stock_qty >= InventoryItem.min_stock)
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(
            or_(InventoryItem.sku.ilike(token), InventoryItem.name.ilike(token), InventoryItem.spec.ilike(token))
        )
    items = db.scalars(query.order_by(InventoryItem.kind, InventoryItem.sku)).all()
    product_demands = {
        row["product_id"]: row
        for row in production_demand_summary(db)
    }
    part_requirements = {
        row["part_id"]: row
        for row in purchase_requirement_summary(db, shortages_only=False)
    }
    rows = []
    for item in items:
        data = item_dict(item)
        reserved = reserved_product_quantity(db, item.id) if item.kind == "PRODUCT" else 0
        requirement = (
            product_demands.get(item.id, {})
            if item.kind == "PRODUCT"
            else part_requirements.get(item.id, {})
        )
        required_qty = (
            requirement.get("total_production_required", 0)
            if item.kind == "PRODUCT"
            else requirement.get("total_required", 0)
        )
        shortage_qty = (
            required_qty
            if item.kind == "PRODUCT"
            else requirement.get("shortage_quantity", 0)
        )
        data["reserved_qty"] = reserved
        data["available_qty"] = max(float(item.stock_qty) - reserved, 0)
        data["order_required_qty"] = required_qty
        data["shortage_qty"] = shortage_qty
        data["gap_qty"] = -shortage_qty if shortage_qty > 0 else 0
        rows.append(data)
    return rows


@app.get("/api/stock/transactions")
def stock_transactions(
    limit: int = Query(100, ge=1, le=500),
    keyword: str = "",
    transaction_type: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    db: Session = Depends(get_db),
):
    query = (
        select(StockTransaction)
        .options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item), selectinload(StockTransaction.related_order))
    )
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        item_matches = or_(InventoryItem.sku.ilike(token), InventoryItem.name.ilike(token))
        query = query.where(
            or_(
                StockTransaction.transaction_no.ilike(token),
                StockTransaction.notes.ilike(token),
                StockTransaction.lines.any(StockTransactionItem.item.has(item_matches)),
            )
        )
    if transaction_type and transaction_type.strip():
        query = query.where(StockTransaction.transaction_type == transaction_type.strip().upper())
    if start_date:
        query = query.where(StockTransaction.occurred_at >= datetime.combine(start_date, time.min))
    if end_date:
        query = query.where(StockTransaction.occurred_at <= datetime.combine(end_date, time.max))
    txs = db.scalars(query.order_by(StockTransaction.occurred_at.desc()).limit(limit)).all()
    return [transaction_dict(tx) for tx in txs]


def _document_rows(
    db: Session,
    direction: Literal["INBOUND", "OUTBOUND"],
    scope: Literal["PART", "PRODUCT"] | None = None,
    keyword: str = "",
    item_id: int | None = None,
    transaction_type: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
):
    types = (
        (
            "PURCHASE_IN", "ASSEMBLY_IN", "SEMI_FINISHED_IN",
            "PROCESS_RETURN_IN", "SALE_RETURN_IN", "PRODUCTION_RETURN",
            "MANUAL_IN", "GENERAL_IN", "OPENING",
        )
        if direction == "INBOUND"
        else (
            "SALE_OUT", "PROCESS_OUT", "MANUAL_OUT", "GENERAL_OUT",
            "PRODUCTION_OUT", "ASSEMBLY_IN",
        )
    )
    direction_filter = (
        StockTransactionItem.quantity_change > 0
        if direction == "INBOUND"
        else StockTransactionItem.quantity_change < 0
    )
    line_filter = direction_filter
    if scope:
        line_filter = and_(
            line_filter,
            StockTransactionItem.item.has(InventoryItem.kind == scope),
        )
    if item_id is not None:
        line_filter = and_(line_filter, StockTransactionItem.item_id == item_id)
    query = (
        select(StockTransaction)
        .where(
            StockTransaction.transaction_type.in_(types),
            StockTransaction.lines.any(line_filter),
        )
        .options(
            selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item),
            selectinload(StockTransaction.related_order),
            selectinload(StockTransaction.related_production_run),
            selectinload(StockTransaction.shipment_allocations).selectinload(OrderShipmentAllocation.order_item),
        )
    )
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        item_keyword = or_(
            StockTransactionItem.sku_snapshot.ilike(token),
            StockTransactionItem.name_snapshot.ilike(token),
            StockTransactionItem.spec_snapshot.ilike(token),
            StockTransactionItem.item.has(or_(
                InventoryItem.sku.ilike(token),
                InventoryItem.name.ilike(token),
                InventoryItem.spec.ilike(token),
            )),
        )
        query = query.where(or_(
            StockTransaction.transaction_no.ilike(token),
            StockTransaction.order_no_snapshot.ilike(token),
            StockTransaction.counterparty_name_snapshot.ilike(token),
            StockTransaction.notes.ilike(token),
            StockTransaction.lines.any(item_keyword),
        ))
    if transaction_type and transaction_type.strip():
        query = query.where(
            StockTransaction.transaction_type == transaction_type.strip().upper()
        )
    if start_date:
        query = query.where(
            StockTransaction.occurred_at >= datetime.combine(start_date, time.min)
        )
    if end_date:
        query = query.where(
            StockTransaction.occurred_at <= datetime.combine(end_date, time.max)
        )
    transactions = db.scalars(
        query.order_by(StockTransaction.occurred_at.desc()).limit(500)
    ).all()
    result = []
    for transaction in transactions:
        data = transaction_dict(transaction)
        data["lines"] = [
            line
            for line in data["lines"]
            if (line["quantity_change"] > 0) == (direction == "INBOUND")
            and (scope is None or line["kind"] == scope)
        ]
        if data["lines"]:
            result.append(data)
    return result


@app.get("/api/documents/inbound")
def inbound_documents(
    scope: Literal["PART", "PRODUCT"] | None = None,
    keyword: str = "",
    item_id: int | None = None,
    transaction_type: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    db: Session = Depends(get_db),
):
    return _document_rows(
        db,
        "INBOUND",
        scope,
        keyword,
        item_id,
        transaction_type,
        start_date,
        end_date,
    )


@app.get("/api/documents/outbound")
def outbound_documents(
    scope: Literal["PART", "PRODUCT"] | None = None,
    keyword: str = "",
    item_id: int | None = None,
    transaction_type: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    db: Session = Depends(get_db),
):
    return _document_rows(
        db,
        "OUTBOUND",
        scope,
        keyword,
        item_id,
        transaction_type,
        start_date,
        end_date,
    )


@app.post("/api/stock/inbound", status_code=201)
def inbound(payload: StockPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    item = find_item(db, payload.item_id)
    if item.kind == "PRODUCT" and not float(payload.quantity).is_integer():
        raise HTTPException(422, "产品入库数量必须为正整数")
    changes: list[tuple[InventoryItem, float, float]] = []
    tx_type = "PURCHASE_IN" if item.kind == "PART" else "MANUAL_IN"
    if payload.production_run_id is not None:
        raise HTTPException(410, "生产批次请从“生产入库”页面办理完工入库")
    if item.kind == "PRODUCT" and payload.consume_bom:
        raise HTTPException(410, 'BOM 生产入库请从"生产入库"页面办理完工入库')
    changes.append((item, payload.quantity, payload.unit_cost or item.cost_price))
    tx = create_transaction(db, tx_type, changes, payload.notes)
    if item.kind == "PRODUCT":
        # 新增成品必须立即按交期流向活动订单。
        rebalance_product_reservations(db, {item.id})
    # 零件到货、普通成品入库都会改变待购买、可承诺库存或 ETA。
    recalculate_production_plan(db)
    record_submitted_draft(
        db,
        request=request,
        entry_type="STOCK_INBOUND",
        title=f"快捷入库 {tx.transaction_no}（{item.name}）",
        payload=payload.model_dump(mode="json"),
        target_entity_type="StockTransaction",
        target_entity_id=tx.id,
        undo_snapshot={"transaction_id": tx.id},
    )
    db.commit()
    tx = db.scalar(
        select(StockTransaction)
        .where(StockTransaction.id == tx.id)
        .options(
            selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item),
            selectinload(StockTransaction.related_order),
        )
    )
    return transaction_dict(tx)


@app.post("/api/stock/outbound", status_code=201)
def outbound(payload: StockPayload, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    item = lock_active_item(db, payload.item_id)
    if item.kind == "PRODUCT":
        if not float(payload.quantity).is_integer():
            raise HTTPException(422, "产品出库数量必须为正整数")
        reserved = reserved_product_quantity(db, item.id)
        free_stock = max(float(item.stock_qty) - reserved, 0)
        if payload.quantity > free_stock + 1e-9:
            raise HTTPException(409, f"{item.name} 可用库存不足；当前有 {reserved:g} {item.unit} 已被客单预留")
    tx = create_transaction(db, "MANUAL_OUT", [(item, -payload.quantity, item.cost_price)], payload.notes)
    recalculate_production_plan(db)
    record_submitted_draft(
        db,
        request=request,
        entry_type="STOCK_OUTBOUND",
        title=f"快捷出库 {tx.transaction_no}（{item.name}）",
        payload=payload.model_dump(mode="json"),
        target_entity_type="StockTransaction",
        target_entity_id=tx.id,
        undo_snapshot={"transaction_id": tx.id},
    )
    db.commit()
    tx = db.scalar(
        select(StockTransaction)
        .where(StockTransaction.id == tx.id)
        .options(
            selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item),
            selectinload(StockTransaction.related_order),
        )
    )
    return transaction_dict(tx)


@app.post("/api/stock/documents", status_code=201)
def create_stock_document(
    payload: StockDocumentPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    acquire_planner_lock(db)
    item_ids = sorted({line.item_id for line in payload.items})
    item_query = (
        select(InventoryItem)
        .where(
            InventoryItem.id.in_(item_ids),
            InventoryItem.active.is_(True),
            InventoryItem.kind.in_(("PART", "PRODUCT")),
        )
        .order_by(InventoryItem.id)
    )
    if item_ids and db.bind and db.bind.dialect.name != "sqlite":
        item_query = item_query.with_for_update()
    items = {
        item.id: item
        for item in db.scalars(item_query).all()
    }
    if len(items) != len(item_ids):
        raise HTTPException(404, "单据中有物料不存在或已停用")

    outbound = payload.direction == "OUTBOUND"
    changes: list[tuple[InventoryItem, float, float]] = []
    price_snapshots: dict[int, tuple[float, float]] = {}
    affected_products: set[int] = set()
    for line in payload.items:
        item = items[line.item_id]
        quantity = float(line.quantity)
        if item.kind == "PRODUCT" and not quantity.is_integer():
            raise HTTPException(422, f"{item.name} 的产品数量必须为正整数")
        if outbound and item.kind == "PRODUCT":
            reserved = reserved_product_quantity(db, item.id)
            free_stock = max(float(item.stock_qty) - reserved, 0)
            if quantity > free_stock + 1e-9:
                raise HTTPException(
                    409,
                    f"{item.name} 可用库存不足；当前有 {reserved:g} {item.unit} 已被客单预留",
                )
        signed_quantity = -quantity if outbound else quantity
        unit_cost = item.cost_price if outbound else (line.unit_price or item.cost_price)
        changes.append((item, signed_quantity, unit_cost))
        price_snapshots[item.id] = (
            float(line.unit_price),
            round(float(line.unit_price) * quantity, 2),
        )
        if item.kind == "PRODUCT":
            affected_products.add(item.id)

    tx = create_transaction(
        db,
        "GENERAL_OUT" if outbound else "GENERAL_IN",
        changes,
        payload.notes,
        occurred_at=datetime.combine(payload.occurred_date, time.min),
        operator=payload.operator,
        price_snapshots=price_snapshots,
        counterparty_name=payload.counterparty_name,
        counterparty_phone=payload.counterparty_phone,
        counterparty_address=payload.counterparty_address,
    )
    if affected_products:
        rebalance_product_reservations(db, affected_products)
    recalculate_production_plan(db)
    record_submitted_draft(
        db,
        request=request,
        entry_type="STOCK_DOCUMENT",
        title=f"{'出库单' if outbound else '入库单'} {tx.transaction_no}",
        payload=payload.model_dump(mode="json"),
        target_entity_type="StockTransaction",
        target_entity_id=tx.id,
        undo_snapshot={"transaction_id": tx.id},
    )
    db.commit()
    tx = db.scalar(
        select(StockTransaction)
        .where(StockTransaction.id == tx.id)
        .options(
            selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item),
            selectinload(StockTransaction.related_order),
        )
    )
    return transaction_dict(tx)


@app.get("/api/orders")
def orders(
    status: str | None = None,
    keyword: str = "",
    start_date: date | None = None,
    end_date: date | None = None,
    db: Session = Depends(get_db),
):
    query = select(SalesOrder).options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product))
    if status:
        query = query.where(SalesOrder.status == status)
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(or_(SalesOrder.order_no.ilike(token), SalesOrder.customer_name.ilike(token), SalesOrder.customer_phone.ilike(token)))
    if start_date:
        query = query.where(SalesOrder.order_date >= start_date)
    if end_date:
        query = query.where(SalesOrder.order_date <= end_date)
    rows = db.scalars(query.order_by(SalesOrder.required_date.asc(), SalesOrder.order_date.desc(), SalesOrder.id.desc())).all()
    return [order_dict(order) for order in rows]


@app.get("/api/orders/{order_id}")
def get_order(order_id: int, db: Session = Depends(get_db)):
    return order_dict(load_order(db, order_id))


@app.post("/api/orders", status_code=201)
def create_order(payload: OrderPayload, db: Session = Depends(get_db), request: Request = None):
    ids = [line.product_id for line in payload.items]
    products = lock_active_items(db, ids, "PRODUCT")
    uid = getattr(getattr(request, "state", None), "current_user_id", None) if request is not None else None
    order = SalesOrder(
        order_no=serial("SO", db), customer_name=payload.customer_name, customer_phone=payload.customer_phone,
        customer_address=payload.customer_address, order_date=payload.order_date,
        required_date=payload.required_date or payload.order_date, notes=payload.notes, status="DRAFT",
        created_by_user_id=uid if (uid and uid > 0) else None,
    )
    order.items = [
        SalesOrderItem(
            product_id=line.product_id,
            quantity=line.quantity,
            reference_price=products[line.product_id].sale_price,
            unit_price=line.unit_price,
            line_total=round(line.quantity * line.unit_price, 2),
        )
        for line in payload.items
    ]
    order.total_amount = round(sum(line.line_total for line in order.items), 2)
    db.add(order)
    db.commit()
    return order_dict(load_order(db, order.id))


@app.put("/api/orders/{order_id}")
def update_order(order_id: int, payload: OrderPayload, db: Session = Depends(get_db)):
    order = load_order_for_update(db, order_id)
    if any(int(line.shipped_quantity or 0) > 0 for line in order.items):
        raise HTTPException(409, "订单已经发生出库，客户、产品、数量和价格已冻结")
    if order.status != "DRAFT":
        raise HTTPException(409, "只有草稿订单可以编辑")
    product_ids = [line.product_id for line in payload.items]
    products = lock_active_items(db, product_ids, "PRODUCT")
    order.customer_name = payload.customer_name
    order.customer_phone = payload.customer_phone
    order.customer_address = payload.customer_address
    order.order_date = payload.order_date
    order.required_date = payload.required_date or payload.order_date
    order.notes = payload.notes
    order.items = [
        SalesOrderItem(
            product_id=line.product_id,
            quantity=line.quantity,
            reference_price=products[line.product_id].sale_price,
            unit_price=line.unit_price,
            line_total=round(line.quantity * line.unit_price, 2),
        )
        for line in payload.items
    ]
    order.total_amount = round(sum(line.line_total for line in order.items), 2)
    db.commit()
    return order_dict(load_order(db, order.id))


def load_order_for_update(db: Session, order_id: int) -> SalesOrder:
    """锁住订单生命周期主行，再基于锁后的最新状态重读订单和明细。"""
    locked_order = db.scalar(
        select(SalesOrder)
        .where(SalesOrder.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not locked_order:
        raise HTTPException(404, "客单不存在")
    # MySQL REPEATABLE READ 下，事务若在等待父锁前已经读取过别的行，普通
    # selectinload 仍可能命中旧一致性快照。子行也使用 locking read，并用
    # populate_existing 覆盖 identity map，确保所有 guard 基于锁后的最新履约事实。
    locked_lines = db.scalars(
        select(SalesOrderItem)
        .where(SalesOrderItem.order_id == order_id)
        .order_by(SalesOrderItem.id)
        .with_for_update()
        .options(
            selectinload(SalesOrderItem.product)
            .selectinload(InventoryItem.bom_components)
            .selectinload(ProductBomItem.part)
        )
        .execution_options(populate_existing=True)
    ).all()
    set_committed_value(locked_order, "items", locked_lines)
    return locked_order


@app.post("/api/orders/{order_id}/confirm")
def confirm_order(order_id: int, db: Session = Depends(get_db), request: Request = None):
    acquire_planner_lock(db)
    order = load_order_for_update(db, order_id)
    if order.status != "DRAFT":
        raise HTTPException(409, "只有草稿客单可以确认")
    order.status = "CONFIRMED"
    uid = getattr(getattr(request, "state", None), "current_user_id", None) if request is not None else None
    if uid and uid > 0:
        order.submitted_by_user_id = uid
        order.submitted_at = datetime.now()
    db.flush()
    rebalance_product_reservations(db, {line.product_id for line in order.items})
    plan = recalculate_production_plan(db)
    record_submitted_draft(
        db,
        request=request,
        entry_type="SALES_ORDER_CONFIRM",
        title=f"确认客单 {order.order_no}",
        payload={"order_id": order.id},
        target_entity_type="SalesOrder",
        target_entity_id=order.id,
        undo_snapshot={"order_id": order.id},
    )
    db.commit()
    refreshed = load_order(db, order.id)
    return {
        "order": order_dict(refreshed),
        "workflow": order_workflow_dict(db, refreshed),
        "plan": plan,
    }


@app.get("/api/orders/{order_id}/availability")
def order_availability(order_id: int, db: Session = Depends(get_db)):
    return order_workflow_dict(db, load_order(db, order_id))


def order_return_dict(row: OrderReturn) -> dict:
    refund_unit_price = (
        float(row.refund_unit_price_snapshot)
        if row.refund_unit_price_snapshot is not None
        else None
    )
    return_unit_cost = (
        float(row.return_unit_cost_snapshot)
        if row.return_unit_cost_snapshot is not None
        else None
    )
    return {
        "id": row.id,
        "return_no": row.return_no,
        "order_id": row.order_id,
        "order_item_id": row.order_item_id,
        "product_id": row.product_id,
        "product_sku": row.product.sku,
        "product_name": row.product.name,
        "unit": row.product.unit,
        "quantity": row.quantity,
        "restocked": row.restocked,
        "resolution": row.resolution or "REFUND",
        "refund_unit_price_snapshot": refund_unit_price,
        "refund_total": (
            round(refund_unit_price * int(row.quantity), 2)
            if refund_unit_price is not None
            else None
        ),
        "return_unit_cost_snapshot": return_unit_cost,
        "return_cost_total": (
            round(return_unit_cost * int(row.quantity), 2)
            if return_unit_cost is not None
            else None
        ),
        "transaction_id": row.transaction_id,
        "notes": row.notes,
        "occurred_at": row.occurred_at.isoformat(),
    }


@app.get("/api/orders/{order_id}/returns")
def order_returns(order_id: int, db: Session = Depends(get_db)):
    if not db.get(SalesOrder, order_id):
        raise HTTPException(404, "客单不存在")
    rows = db.scalars(
        select(OrderReturn)
        .where(OrderReturn.order_id == order_id)
        .options(selectinload(OrderReturn.product))
        .order_by(OrderReturn.occurred_at.desc(), OrderReturn.id.desc())
    ).all()
    return [order_return_dict(row) for row in rows]


def _receivable_credit_offset(db: Session, receivable_id: int) -> float:
    """某应收已发生的退款贷项冲减总额（不含实际收款）。"""
    total = db.execute(
        select(func.coalesce(func.sum(CustomerCredit.amount), 0)).where(
            CustomerCredit.receivable_id == receivable_id,
            CustomerCredit.kind == "OFFSET_RECEIVABLE",
        )
    ).scalar()
    return round(float(total or 0), 2)


def _order_item_refund_unit_price(db: Session, order_item: SalesOrderItem) -> float:
    """退款单价：剩余未退款 ORIGINAL 销售价值池 ÷ 剩余未退款数量。

    每次退货从尚未退款的出库价值池中消费，已退部分通过
    OrderReturn.refund_unit_price_snapshot 锁定，后续出库不能改写历史。
    """
    rows = db.execute(
        select(
            OrderShipmentAllocation.quantity,
            OrderShipmentAllocation.unit_price_snapshot,
        )
        .join(StockTransaction, StockTransaction.id == OrderShipmentAllocation.stock_transaction_id)
        .where(
            OrderShipmentAllocation.order_item_id == order_item.id,
            OrderShipmentAllocation.fulfillment_type == "ORIGINAL",
            StockTransaction.status != "REVERSED",
        )
    ).all()
    total_qty = 0
    total_value = 0.0
    for qty, price in rows:
        if qty and price is not None:
            total_qty += qty
            total_value += float(qty) * float(price)
    prior_returns = db.execute(
        select(OrderReturn.quantity, OrderReturn.refund_unit_price_snapshot).where(
            OrderReturn.order_item_id == order_item.id,
            OrderReturn.resolution == "REFUND",
        )
    ).all()
    for qty, snapshot in prior_returns:
        if qty and snapshot is not None:
            total_qty -= qty
            total_value -= float(qty) * float(snapshot)
    if total_qty > 0:
        return round(total_value / total_qty, 2)
    return float(order_item.unit_price)


def _order_item_return_unit_cost(db: Session, order_item: SalesOrderItem) -> float:
    """退货回库成本：剩余未退物理出库价值池 ÷ 剩余未退数量。

    包含 ORIGINAL + REPLACEMENT 所有物理出库。
    每次退货（无论 REFUND/REPLACE、restock true/false）都从池中消费，
    通过 OrderReturn.return_unit_cost_snapshot 锁定，后续出库不能改写历史。
    """
    rows = db.execute(
        select(
            OrderShipmentAllocation.quantity,
            StockTransactionItem.unit_cost,
        )
        .join(StockTransaction, StockTransaction.id == OrderShipmentAllocation.stock_transaction_id)
        .join(
            StockTransactionItem,
            and_(
                StockTransactionItem.transaction_id == StockTransaction.id,
                StockTransactionItem.item_id == order_item.product_id,
            ),
        )
        .where(
            OrderShipmentAllocation.order_item_id == order_item.id,
            StockTransaction.transaction_type == "SALE_OUT",
            StockTransaction.status != "REVERSED",
        )
    ).all()
    total_qty = 0
    total_value = 0.0
    for qty, unit_cost in rows:
        if qty and unit_cost is not None:
            total_qty += qty
            total_value += float(qty) * float(unit_cost)
    prior_returns = db.execute(
        select(OrderReturn.quantity, OrderReturn.return_unit_cost_snapshot).where(
            OrderReturn.order_item_id == order_item.id,
        )
    ).all()
    for qty, snapshot in prior_returns:
        if qty and snapshot is not None:
            total_qty -= qty
            total_value -= float(qty) * float(snapshot)
    if total_qty > 0:
        return round(total_value / total_qty, 2)
    return float(order_item.product.cost_price)


def _receivable_net_remaining(receivable: Receivable, credit_offset: float) -> float:
    return float(receivable.amount) - float(receivable.settled_amount or 0) - credit_offset


def _receivable_status_from_net(receivable: Receivable, credit_offset: float) -> str:
    net = _receivable_net_remaining(receivable, credit_offset)
    if net <= 1e-9:
        return "SETTLED"
    if float(receivable.settled_amount or 0) > 0 or credit_offset > 0:
        return "PARTIAL"
    return "OPEN"


def _apply_refund_credit(
    db: Session,
    order: SalesOrder,
    order_returns: list[OrderReturn],
    refund_amount: float,
    notes: str = "",
) -> list[CustomerCredit]:
    """5E：REFUND 退款的财务语义。

    settled_amount 只记实际收款，退款冲减单独存 CustomerCredit。
    按订单所有非 CANCELLED 应收（id 升序）逐张冲减尚未收取的净余额；
    每张被冲减的应收产生独立的 OFFSET_RECEIVABLE 贷项（status=SETTLED）。
    全部应收冲完后仍有剩余 → 产生一条 REFUND_DUE 贷项（status=OPEN），
    管理员登记退款后置 SETTLED。REPLACE 不产生任何贷项。
    原应收 amount 永不修改。
    """
    receivable_query = (
        select(Receivable)
        .where(
            Receivable.order_id == order.id,
            Receivable.status != "CANCELLED",
        )
        .order_by(Receivable.id.asc())
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        receivable_query = receivable_query.with_for_update()
    receivables = db.scalars(receivable_query).all()
    credits: list[CustomerCredit] = []
    remaining_refund = round(refund_amount, 2)
    first_return_id = order_returns[0].id if order_returns else None
    for receivable in receivables:
        if remaining_refund <= 1e-9:
            break
        existing_offset = _receivable_credit_offset(db, receivable.id)
        net_remaining = _receivable_net_remaining(receivable, existing_offset)
        if net_remaining <= 1e-9:
            continue
        offset = round(min(net_remaining, remaining_refund), 2)
        if offset <= 0:
            continue
        receivable.status = _receivable_status_from_net(
            receivable, existing_offset + offset
        )
        credits.append(CustomerCredit(
            credit_no=serial("CR", db),
            order_id=order.id,
            order_return_id=first_return_id,
            receivable_id=receivable.id,
            customer_name=order.customer_name,
            amount=offset,
            settled_amount=offset,
            kind="OFFSET_RECEIVABLE",
            status="SETTLED",
            notes=notes,
        ))
        remaining_refund = round(remaining_refund - offset, 2)
    if remaining_refund > 1e-9:
        credits.append(CustomerCredit(
            credit_no=serial("CR", db),
            order_id=order.id,
            order_return_id=first_return_id,
            receivable_id=None,
            customer_name=order.customer_name,
            amount=remaining_refund,
            settled_amount=0,
            kind="REFUND_DUE",
            status="OPEN",
            notes=notes,
        ))
    for credit in credits:
        db.add(credit)
    return credits


@app.post("/api/orders/{order_id}/returns", status_code=201)
def create_order_return(
    order_id: int,
    payload: OrderReturnPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    acquire_planner_lock(db)
    # MySQL 下锁 SalesOrder 行，与 _ship_order 使用同一主锁，
    # 串行化同订单的出库×退货、退货×退货并发。
    order_query = (
        select(SalesOrder)
        .where(SalesOrder.id == order_id)
        .options(
            selectinload(SalesOrder.items)
            .selectinload(SalesOrderItem.product)
            .selectinload(InventoryItem.bom_components)
            .selectinload(ProductBomItem.part)
        )
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        order_query = order_query.with_for_update()
    order = db.scalar(order_query)
    if not order:
        raise HTTPException(404, "客单不存在")
    line_by_id = {line.id: line for line in order.items}
    if any(line.order_item_id not in line_by_id for line in payload.items):
        raise HTTPException(400, "退货明细不属于该客单")
    return_no = serial("RT", db)
    occurred_at = datetime.combine(payload.occurred_date, time.min)
    # 5.7：在创建 OrderReturn 之前，按剩余池计算本次退货的单价/成本快照。
    # 已退部分通过 prior OrderReturn snapshots 扣除，后续出库不能改写本次快照。
    line_snapshots: dict[int, tuple[float, float]] = {}
    for requested in payload.items:
        line = line_by_id[requested.order_item_id]
        returnable = max(
            int(line.shipped_quantity or 0)
            + int(line.replacement_shipped_quantity or 0)
            - int(line.returned_quantity or 0),
            0,
        )
        if requested.quantity > returnable:
            raise HTTPException(
                409,
                f"{line.product.name} 最多可退 {returnable} {line.product.unit}",
            )
        refund_price = _order_item_refund_unit_price(db, line)
        return_cost = _order_item_return_unit_cost(db, line)
        line_snapshots[requested.order_item_id] = (refund_price, return_cost)
    restock_changes = []
    return_price_snapshots: dict[int, tuple[float, float]] = {}
    for requested in payload.items:
        line = line_by_id[requested.order_item_id]
        if requested.restock:
            refund_price, return_cost = line_snapshots[requested.order_item_id]
            restock_changes.append((
                line.product,
                requested.quantity,
                return_cost,
            ))
            unit_p = round(refund_price, 2)
            return_price_snapshots[line.product_id] = (unit_p, round(unit_p * requested.quantity, 2))
    transaction = None
    if restock_changes:
        transaction = create_transaction(
            db,
            "SALE_RETURN_IN",
            restock_changes,
            payload.notes or f"客单 {order.order_no} 退货入库（{'退款' if payload.resolution == 'REFUND' else '换货'}）",
            related_order_id=order.id,
            occurred_at=occurred_at,
            price_snapshots=return_price_snapshots,
        )
    created = []
    affected_products: set[int] = set()
    for requested in payload.items:
        line = line_by_id[requested.order_item_id]
        line.returned_quantity = int(line.returned_quantity or 0) + requested.quantity
        if payload.resolution == "REPLACE":
            line.replacement_pending_quantity = int(line.replacement_pending_quantity or 0) + requested.quantity
        refund_price, return_cost = line_snapshots[requested.order_item_id]
        row = OrderReturn(
            return_no=return_no,
            order_id=order.id,
            order_item_id=line.id,
            product_id=line.product_id,
            quantity=requested.quantity,
            restocked=requested.restock,
            resolution=payload.resolution,
            transaction_id=transaction.id if requested.restock and transaction else None,
            notes=payload.notes.strip(),
            occurred_at=occurred_at,
            refund_unit_price_snapshot=round(refund_price, 2),
            return_unit_cost_snapshot=round(return_cost, 2),
        )
        db.add(row)
        created.append(row)
        # 换货（REPLACE）即使不回库也改变了有效需求与订单状态，必须重算预留；
        # 否则订单停留在 FULFILLED，换货补发会被出库状态检查拒绝。
        if requested.restock or payload.resolution == "REPLACE":
            affected_products.add(line.product_id)
    if payload.resolution == "REPLACE" and order.status == "FULFILLED":
        # 已完结订单出现待补换货 → 重开为部分出库，让预留/排产重新接管；
        # FULFILLED 不在预留状态集合里，不重开的话补发会被出库状态检查永久拒绝。
        order.status = "PARTIALLY_SHIPPED"
    if payload.resolution == "REFUND":
        # 5E+5.7：退款金额用本次锁定的 refund_unit_price_snapshot，
        # 而非 lifetime weighted average；REPLACE 不产生任何应收或贷项。
        refund_amount = round(sum(
            line_snapshots[requested.order_item_id][0] * requested.quantity
            for requested in payload.items
        ), 2)
        if refund_amount > 0:
            db.flush()
            _apply_refund_credit(
                db,
                order=order,
                order_returns=created,
                refund_amount=refund_amount,
                notes=payload.notes.strip(),
            )
    if affected_products:
        db.flush()
        rebalance_product_reservations(db, affected_products)
        recalculate_production_plan(db)
    db.commit()
    for row in created:
        row.product = line_by_id[row.order_item_id].product
    record_submitted_draft(
        db,
        request=request,
        entry_type="ORDER_RETURN",
        title=f"客单 {order.order_no} 退货 {return_no}",
        payload={"order_id": order.id, **payload.model_dump(mode="json")},
        target_entity_type="OrderReturn",
        target_entity_id=created[0].id if created else None,
        undo_snapshot={
            "order_id": order.id,
            "return_ids": [int(row.id) for row in created],
            "transaction_id": transaction.id if transaction else None,
            "previous_order_status": order.status,
        },
    )
    db.commit()
    return {
        "return_no": return_no,
        "resolution": payload.resolution,
        "transaction_id": transaction.id if transaction else None,
        "items": [order_return_dict(row) for row in created],
        "order": order_dict(load_order(db, order.id)),
    }


@app.post("/api/orders/{order_id}/prepare", deprecated=True)
def prepare_order(order_id: int, db: Session = Depends(get_db)):
    raise HTTPException(410, "订单级备货已停用；系统会自动聚合待购买和待生产需求")


@app.post("/api/orders/{order_id}/receive-materials", deprecated=True)
def receive_order_materials(
    order_id: int,
    payload: OrderStockPayload,
    db: Session = Depends(get_db),
):
    raise HTTPException(410, "订单级补料已停用；请按待购买汇总在出入库页面办理采购入库")


def _ship_order(
    db: Session,
    order_id: int,
    requested: dict[int, int] | None,
    notes: str = "",
    price_overrides: dict[int, float] | None = None,
    occurred_at: datetime | None = None,
    operator: str | None = None,
    counterparty_name: str | None = None,
    counterparty_phone: str | None = None,
    counterparty_address: str | None = None,
) -> dict:
    acquire_planner_lock(db)
    query = (
        select(SalesOrder)
        .where(SalesOrder.id == order_id)
        .options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product))
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    order = db.scalar(query)
    if not order:
        raise HTTPException(404, "客单不存在")
    if order.status not in {
        "CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP", "PARTIALLY_SHIPPED",
    }:
        raise HTTPException(409, "该客单当前不能出库")
    lines = sorted(order.items, key=lambda line: line.id)
    line_by_id = {line.id: line for line in lines}
    if requested is None:
        requested = {
            line.id: effective_line_demand(line)
            for line in lines
        }
    if not requested or any(line_id not in line_by_id for line_id in requested):
        raise HTTPException(400, "出库明细不属于该客单")
    reservations = {
        row.order_item_id: row
        for row in db.scalars(
            select(StockReservation)
            .where(StockReservation.order_item_id.in_(sorted(requested)))
            .order_by(StockReservation.order_item_id)
            .with_for_update()
        ).all()
    }
    changes = []
    price_snapshots: dict[int, tuple[float, float]] = {}
    # 履约计划：每行拆成 (原单数量, 换货数量)，出库流水与后续记账都用它。
    fulfillment_plan: list[tuple[SalesOrderItem, int, int, float]] = []
    for line_id, quantity in requested.items():
        line = line_by_id[line_id]
        original_remaining = max(int(line.quantity) - int(line.shipped_quantity or 0), 0)
        replacement_remaining = int(line.replacement_pending_quantity or 0)
        effective_remaining = original_remaining + replacement_remaining
        reserved = int(reservations.get(line_id).quantity if reservations.get(line_id) else 0)
        if quantity <= 0:
            raise HTTPException(422, "出库数量必须为正整数")
        if quantity > effective_remaining:
            raise HTTPException(
                409,
                f"{line.product.name} 本次出库超过剩余数量 {effective_remaining}"
                + (f"（含待补换货 {replacement_remaining}）" if replacement_remaining else ""),
            )
        if quantity > reserved:
            raise HTTPException(409, f"{line.product.name} 当前仅为本单预留 {reserved} {line.product.unit}")
        # 拆分规则：先满足原单剩余，其余数量记为换货补发。
        original_quantity = min(quantity, original_remaining)
        replacement_quantity = quantity - original_quantity
        changes.append((line.product, -quantity, line.product.cost_price))
        unit_price = round(float((price_overrides or {}).get(line_id, line.unit_price)), 2)
        # 单据金额快照只按原单履约计价：换货补发不产生新的销售金额。
        price_snapshots[line.product_id] = (
            unit_price,
            round(unit_price * original_quantity, 2),
        )
        fulfillment_plan.append((line, original_quantity, replacement_quantity, unit_price))
    tx = create_transaction(
        db,
        "SALE_OUT",
        changes,
        notes or f"客单 {order.order_no} 出库",
        related_order_id=order.id,
        occurred_at=occurred_at,
        operator=operator,
        price_snapshots=price_snapshots,
        counterparty_name=counterparty_name,
        counterparty_phone=counterparty_phone,
        counterparty_address=counterparty_address,
    )
    affected_products = set()
    # 应收只按原单履约计价：换货补发是对已收货款的补货，不再产生新的应收。
    original_total = 0.0
    for line, original_quantity, replacement_quantity, unit_price in fulfillment_plan:
        if original_quantity > 0:
            line.shipped_quantity = int(line.shipped_quantity or 0) + original_quantity
            original_total += unit_price * original_quantity
            db.add(OrderShipmentAllocation(
                order_item_id=line.id,
                stock_transaction_id=tx.id,
                fulfillment_type="ORIGINAL",
                quantity=original_quantity,
                unit_price_snapshot=round(unit_price, 2),
            ))
        if replacement_quantity > 0:
            line.replacement_pending_quantity = max(
                int(line.replacement_pending_quantity or 0) - replacement_quantity, 0
            )
            line.replacement_shipped_quantity = int(line.replacement_shipped_quantity or 0) + replacement_quantity
            db.add(OrderShipmentAllocation(
                order_item_id=line.id,
                stock_transaction_id=tx.id,
                fulfillment_type="REPLACEMENT",
                quantity=replacement_quantity,
                unit_price_snapshot=round(unit_price, 2),
            ))
        affected_products.add(line.product_id)
    db.flush()
    if original_total > 0:
        db.add(Receivable(
            receivable_no=serial("AR", db),
            order_id=order.id,
            related_stock_transaction_id=tx.id,
            customer_name=order.customer_name,
            amount=round(original_total, 2),
            status="OPEN",
            notes=f"客单 {order.order_no} 出库应收",
        ))
    rebalance_product_reservations(db, affected_products)
    recalculate_production_plan(db)
    db.commit()
    return {
        "order": order_dict(load_order(db, order.id)),
        "transaction_id": tx.id,
        "transaction_no": tx.transaction_no,
    }


@app.post("/api/orders/{order_id}/ship", status_code=201)
def ship_order_lines(
    order_id: int,
    payload: OrderShipmentPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    result = _ship_order(
        db,
        order_id,
        {line.order_item_id: line.quantity for line in payload.items},
        payload.notes,
        {line.order_item_id: line.unit_price for line in payload.items if line.unit_price is not None},
        datetime.combine(payload.occurred_date, time.min),
        payload.operator,
        payload.counterparty_name or None,
        payload.counterparty_phone or None,
        payload.counterparty_address or None,
    )
    record_submitted_draft(
        db,
        request=request,
        entry_type="ORDER_SHIP",
        title=f"客单出库 {result['transaction_no']}",
        payload={"order_id": order_id, **payload.model_dump(mode="json")},
        target_entity_type="StockTransaction",
        target_entity_id=int(result["transaction_id"]),
        undo_snapshot={"transaction_id": int(result["transaction_id"]), "order_id": order_id},
    )
    db.commit()
    return result


@app.post("/api/orders/{order_id}/ship-all", status_code=201)
def ship_order_all(order_id: int, db: Session = Depends(get_db), request: Request = None):
    result = _ship_order(db, order_id, None)
    record_submitted_draft(
        db,
        request=request,
        entry_type="ORDER_SHIP",
        title=f"客单整单出库 {result['transaction_no']}",
        payload={"order_id": order_id, "ship_all": True},
        target_entity_type="StockTransaction",
        target_entity_id=int(result["transaction_id"]),
        undo_snapshot={"transaction_id": int(result["transaction_id"]), "order_id": order_id},
    )
    db.commit()
    return result


@app.post("/api/orders/{order_id}/fulfill", deprecated=True)
def fulfill_order(order_id: int, db: Session = Depends(get_db)):
    """旧客户端兼容别名；新前端使用 ship-all。"""
    return _ship_order(db, order_id, None)


@app.post("/api/orders/{order_id}/cancel")
def cancel_order(
    order_id: int,
    payload: OrderCancelPayload | None = None,
    db: Session = Depends(get_db),
):
    acquire_planner_lock(db)
    order = load_order_for_update(db, order_id)
    if order.status in {"FULFILLED", "CANCELLED"}:
        raise HTTPException(409, "已完结客单不能取消")
    if any(int(line.shipped_quantity or 0) > 0 for line in order.items):
        raise HTTPException(409, "订单已经发生出库，不能取消；请继续处理剩余数量")
    line_ids = [line.id for line in order.items]
    line_by_id = {line.id: line for line in order.items}
    allocations = db.scalars(
        select(ProductionAllocation)
        .where(ProductionAllocation.order_item_id.in_(line_ids))
        .options(selectinload(ProductionAllocation.production_run))
    ).all() if line_ids else []
    locked_planned_runs = []
    running_runs = []
    for allocation in allocations:
        run = allocation.production_run
        if run.status == "PLANNED" and run.schedule_locked:
            if run not in locked_planned_runs:
                locked_planned_runs.append(run)
        elif run.status == "RUNNING":
            if run not in running_runs:
                running_runs.append(run)
    if (locked_planned_runs or running_runs) and (payload is None or payload.disposition is None):
        raise HTTPException(409, {
            "message": "订单取消后，已有人工排定或生产中计划仍存在",
            "locked_planned_runs": [
                {"id": r.id, "run_no": r.run_no, "planned_quantity": r.planned_quantity}
                for r in locked_planned_runs
            ],
            "running_runs": [
                {"id": r.id, "run_no": r.run_no, "planned_quantity": r.planned_quantity}
                for r in running_runs
            ],
            "options": [
                {"value": "cancel_runs", "label": "同时取消未开工生产计划"},
                {"value": "convert_to_replenishment", "label": "保留计划并转为自主补库存"},
                {"value": "keep_runs", "label": "保留计划，仅解除订单关联"},
            ],
        })
    disposition = payload.disposition if payload else None
    runs_to_shrink = {}
    for allocation in allocations:
        run = allocation.production_run
        if run.status == "RUNNING":
            db.delete(allocation)
        elif run.status == "PLANNED" and run.schedule_locked:
            if disposition == "cancel_runs":
                remaining_allocations = db.scalars(
                    select(ProductionAllocation).where(
                        ProductionAllocation.production_run_id == run.id,
                        ProductionAllocation.id != allocation.id,
                    )
                ).all()
                if not remaining_allocations:
                    run.status = "CANCELLED"
                    for reservation in run.material_reservations:
                        if reservation.status == "ACTIVE":
                            reservation.status = "RELEASED"
                else:
                    runs_to_shrink[run.id] = run
                db.delete(allocation)
            elif disposition == "convert_to_replenishment":
                run.source_type = "REPLENISHMENT"
                db.delete(allocation)
            else:
                db.delete(allocation)
    db.flush()
    for run in runs_to_shrink.values():
        remaining_qty = sum(int(a.quantity) for a in run.allocations)
        if remaining_qty > 0 and remaining_qty < int(run.planned_quantity):
            run.planned_quantity = remaining_qty
            # 取消缩量后的结束时间同样走统一生产日历算法。
            run.planned_end_at = max(
                calculate_production_end(
                    db, run.planned_start_at, remaining_qty, run.effective_daily_capacity
                ),
                run.planned_start_at + timedelta(seconds=60),
            )
    product_ids = {line.product_id for line in order.items}
    release_order_reservations(db, order)
    order.status = "CANCELLED"
    db.flush()
    rebalance_product_reservations(db, product_ids)
    recalculate_production_plan(db)
    db.commit()
    return order_dict(order)


def _sale_out_reversal_deltas(db: Session, original: StockTransaction) -> dict[int, dict[str, int]]:
    """冲销一张 SALE_OUT 需要恢复的订单行数量：{order_item_id: {original: x, replacement: y}}。

    优先按履约分配精确计算；没有分配记录的历史流水退回旧行为（按产品反查，全部记 original）。
    """
    deltas: dict[int, dict[str, int]] = {}
    allocations = db.scalars(
        select(OrderShipmentAllocation)
        .where(OrderShipmentAllocation.stock_transaction_id == original.id)
    ).all()
    if allocations:
        for allocation in allocations:
            entry = deltas.setdefault(allocation.order_item_id, {"original": 0, "replacement": 0})
            key = "replacement" if allocation.fulfillment_type == "REPLACEMENT" else "original"
            entry[key] += int(allocation.quantity)
        return deltas
    if not original.related_order_id:
        return deltas
    for line in original.lines:
        if line.quantity_change >= 0:
            continue
        order_item = db.scalar(
            select(SalesOrderItem).where(
                SalesOrderItem.product_id == line.item_id,
                SalesOrderItem.order_id == original.related_order_id,
            )
        )
        if order_item:
            entry = deltas.setdefault(order_item.id, {"original": 0, "replacement": 0})
            entry["original"] += -int(line.quantity_change)
    return deltas


@app.post("/api/stock/transactions/{transaction_id}/reverse", status_code=201)
def reverse_stock_transaction(
    transaction_id: int,
    db: Session = Depends(get_db),
    request: Request = None,
):
    acquire_planner_lock(db)
    original = db.scalar(
        select(StockTransaction)
        .where(StockTransaction.id == transaction_id)
        .with_for_update()
        .options(selectinload(StockTransaction.lines).selectinload(StockTransactionItem.item))
    )
    if not original:
        raise HTTPException(404, "库存流水不存在")
    if original.status == "REVERSED":
        raise HTTPException(409, "该流水已被冲销，不能再次冲销")
    if original.transaction_type == "REVERSAL":
        raise HTTPException(409, "冲销单不能再次冲销")
    REVERSABLE_TYPES = {"GENERAL_IN", "GENERAL_OUT", "MANUAL_IN", "MANUAL_OUT", "PURCHASE_IN", "SALE_OUT"}
    if original.transaction_type not in REVERSABLE_TYPES:
        raise HTTPException(
            409,
            f"{original.transaction_type} 流水不支持通用冲销；生产/外协业务请使用专属逆操作",
        )
    locked_sale_order: SalesOrder | None = None
    sale_out_deltas: dict[int, dict[str, int]] = {}
    if original.transaction_type == "SALE_OUT" and original.related_order_id:
        # SALE_OUT 冲销会改写订单行履约计数与订单状态，必须加入与
        # update/confirm/cancel/ship/return 相同的 SalesOrder 生命周期锁域。
        # 固定顺序：StockTransaction -> SalesOrder -> Receivable。
        locked_sale_order = load_order_for_update(db, original.related_order_id)
        sale_out_deltas = _sale_out_reversal_deltas(db, original)
    # 入库类冲销会从库存减回数量：若该批货物已被后续业务消耗，
    # 冲销会把库存打负并产生错误的成本回滚，必须拒绝。
    if original.transaction_type in {"GENERAL_IN", "MANUAL_IN", "PURCHASE_IN"}:
        for line in original.lines:
            if line.quantity_change <= 0:
                continue
            if float(line.item.stock_qty) + 1e-9 < float(line.quantity_change):
                raise HTTPException(
                    409,
                    f"{line.sku_snapshot or line.item.sku} 该批入库库存已被后续业务消耗，不能直接冲销。",
                )
    if original.transaction_type == "SALE_OUT":
        # 5.7 守卫：该 SALE_OUT 涉及的订单行只要发生过任何退货，
        # 退货快照（退款单价 / 回库成本）已锁定，冲销历史出库会破坏价值守恒。
        # Full V1 采用最安全策略：有退货 → 一律禁止冲销该订单行的出库。
        if not sale_out_deltas:
            sale_out_deltas = _sale_out_reversal_deltas(db, original)
        for order_item_id in sale_out_deltas:
            has_return = db.scalar(
                select(func.count(OrderReturn.id)).where(
                    OrderReturn.order_item_id == order_item_id,
                )
            )
            if has_return and has_return > 0:
                order_item = db.get(SalesOrderItem, order_item_id)
                raise HTTPException(
                    409,
                    f"{order_item.product.sku if order_item else '该产品'}"
                    "该订单行已发生退货并锁定退款/成本快照，"
                    "不能直接冲销历史销售出库。",
                )
        # 数量守卫：恢复发货数量后，"客户已退数量"不能超过"累计发货"，
        # 否则说明这批货物已经发生退货，直接冲销会让退货账目悬空。
        for order_item_id, delta in sale_out_deltas.items():
            order_item = db.get(SalesOrderItem, order_item_id)
            if not order_item:
                continue
            shipped_after = int(order_item.shipped_quantity or 0) - delta["original"]
            replacement_after = int(order_item.replacement_shipped_quantity or 0) - delta["replacement"]
            if shipped_after + replacement_after < int(order_item.returned_quantity or 0):
                raise HTTPException(
                    409,
                    f"{order_item.product.sku} 已发生退货 {int(order_item.returned_quantity or 0)} 件；"
                    "直接冲销会使已退数量超过累计发货，请先处理退货记录",
                )
        receivable = db.scalar(
            select(Receivable)
            .where(Receivable.related_stock_transaction_id == original.id)
            .with_for_update()
        )
        if receivable:
            allocated = float(receivable.settled_amount or 0)
            if allocated > 1e-9:
                raise HTTPException(
                    409,
                    f"该出库已关联应收 {receivable.receivable_no}，已核销 {allocated:.2f}；"
                    "请先处理财务核销再冲销库存",
                )
            related_credit = db.scalar(
                select(CustomerCredit).where(
                    CustomerCredit.receivable_id == receivable.id,
                )
                .order_by(CustomerCredit.id)
                .with_for_update()
            )
            if related_credit:
                raise HTTPException(
                    409,
                    f"该出库的应收 {receivable.receivable_no} 已关联客户贷项，"
                    "请先处理退款贷项再冲销库存",
                )
            receivable.status = "CANCELLED"
            receivable.notes = (receivable.notes or "") + f"；因冲销 {original.transaction_no} 而取消"
    changes = []
    for line in original.lines:
        changes.append((line.item, -line.quantity_change, line.unit_cost))
    reversal_tx = create_transaction(
        db,
        "REVERSAL",
        changes,
        f"冲销 {original.transaction_no}",
        related_order_id=original.related_order_id,
        related_production_run_id=original.related_production_run_id,
        occurred_at=datetime.now(),
    )
    reversal_tx.reversal_of_transaction_id = original.id
    original.reversed_by_transaction_id = reversal_tx.id
    original.status = "REVERSED"
    if original.transaction_type == "SALE_OUT" and original.related_order_id:
        order = locked_sale_order or db.get(SalesOrder, original.related_order_id)
        for order_item_id, delta in sale_out_deltas.items():
            order_item = db.get(SalesOrderItem, order_item_id)
            if not order_item:
                continue
            # Use a current-value SQL write as the final lost-update boundary. Under
            # MySQL REPEATABLE READ, an ORM object loaded before waiting on the parent
            # lock may still carry an older child snapshot; arithmetic in SQL always
            # applies to the latest locked row version.
            db.execute(
                update(SalesOrderItem)
                .where(SalesOrderItem.id == order_item_id)
                .values(
                    shipped_quantity=case(
                        (
                            SalesOrderItem.shipped_quantity - delta["original"] < 0,
                            0,
                        ),
                        else_=SalesOrderItem.shipped_quantity - delta["original"],
                    ),
                    replacement_shipped_quantity=case(
                        (
                            SalesOrderItem.replacement_shipped_quantity - delta["replacement"] < 0,
                            0,
                        ),
                        else_=SalesOrderItem.replacement_shipped_quantity - delta["replacement"],
                    ),
                    replacement_pending_quantity=(
                        SalesOrderItem.replacement_pending_quantity + delta["replacement"]
                    ),
                )
            )
            db.expire(order_item)
        db.flush()
        current_order_lines = db.scalars(
            select(SalesOrderItem)
            .where(SalesOrderItem.order_id == original.related_order_id)
            .order_by(SalesOrderItem.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        # 冲销让需求重新出现时，已完结订单必须重开，否则后续出库会被状态检查拒绝。
        if order and any(
            int(line.shipped_quantity or 0) < int(line.quantity)
            or int(line.replacement_pending_quantity or 0) > 0
            for line in current_order_lines
        ):
            db.execute(
                update(SalesOrder)
                .where(
                    SalesOrder.id == order.id,
                    SalesOrder.status == "FULFILLED",
                )
                .values(status="PARTIALLY_SHIPPED")
            )
            db.expire(order)
    affected_products = {line.item_id for line in original.lines if line.item.kind == "PRODUCT"}
    if affected_products:
        rebalance_product_reservations(db, affected_products)
    recalculate_production_plan(db)
    db.commit()
    state = getattr(request, "state", None) if request is not None else None
    if state is not None:
        state.audit_target = original.transaction_no
        state.audit_summary = (
            f"{original.transaction_type} 流水 {original.transaction_no} 已冲销，"
            f"冲销流水 {reversal_tx.transaction_no}"
        )
    return transaction_dict(reversal_tx)


def _apply_stocktake(payload: StocktakePayload, db: Session) -> dict:
    acquire_planner_lock(db)
    item_ids = [line.item_id for line in payload.items]
    item_query = (
        select(InventoryItem)
        .where(
            InventoryItem.id.in_(item_ids),
            InventoryItem.kind.in_(("PART", "PRODUCT")),
        )
        .order_by(InventoryItem.id)
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        item_query = item_query.with_for_update()
    items = {
        item.id: item
        for item in db.scalars(item_query).all()
    }
    if len(items) != len(item_ids):
        raise HTTPException(404, "盘点中有物料不存在")
    inactive = [item for item in items.values() if not item.active]
    if inactive:
        raise HTTPException(409, f"{inactive[0].sku} 已停用，不能盘点；请先在系统库存对账中处理或重新启用")
    discrepancies = []
    inbound_changes: list[tuple[InventoryItem, float, float]] = []
    outbound_changes: list[tuple[InventoryItem, float, float]] = []
    for requested in payload.items:
        item = items[requested.item_id]
        if item.kind == "PRODUCT" and not float(requested.physical_count).is_integer():
            raise HTTPException(422, f"{item.name} 的成品盘点数量必须为整数")
        system_qty = float(item.stock_qty)
        physical_qty = float(requested.physical_count)
        diff = round(physical_qty - system_qty, 6)
        if abs(diff) > 1e-9:
            discrepancies.append({
                "item_id": item.id,
                "sku": item.sku,
                "name": item.name,
                "unit": item.unit,
                "system_quantity": system_qty,
                "physical_quantity": physical_qty,
                "difference": diff,
            })
            target = inbound_changes if diff > 0 else outbound_changes
            target.append((item, diff, item.cost_price))
    transactions: list[StockTransaction] = []
    if inbound_changes:
        transactions.append(create_transaction(
            db,
            "MANUAL_IN",
            inbound_changes,
            payload.notes or "库存盘点盘盈调整",
            occurred_at=datetime.now(),
        ))
    if outbound_changes:
        transactions.append(create_transaction(
            db,
            "MANUAL_OUT",
            outbound_changes,
            payload.notes or "库存盘点盘亏调整",
            occurred_at=datetime.now(),
        ))
    affected_products = {item_id for item_id in item_ids if items[item_id].kind == "PRODUCT"}
    if affected_products:
        rebalance_product_reservations(db, affected_products)
    recalculate_production_plan(db)
    db.commit()
    transaction_rows = [
        {
            "id": transaction.id,
            "transaction_no": transaction.transaction_no,
            "transaction_type": transaction.transaction_type,
        }
        for transaction in transactions
    ]
    return {
        "stocktake_count": len(payload.items),
        "reconciled_count": len(payload.items),
        "discrepancy_count": len(discrepancies),
        "discrepancies": discrepancies,
        "transactions": transaction_rows,
        # 兼容旧客户端：混合盘盈盘亏时仅指向第一张调整单。
        "transaction_id": transactions[0].id if transactions else None,
        "transaction_no": transactions[0].transaction_no if transactions else None,
    }


@app.post("/api/stock/stocktake", status_code=201)
def stocktake(payload: StocktakePayload, db: Session = Depends(get_db), request: Request = None):
    result = _apply_stocktake(payload, db)
    tx_ids = [int(t["id"]) for t in result.get("transactions", [])]
    if tx_ids:
        record_submitted_draft(
            db,
            request=request,
            entry_type="STOCKTAKE",
            title=f"库存盘点（差异 {result.get('discrepancy_count', 0)} 项）",
            payload=payload.model_dump(mode="json"),
            target_entity_type="StockTransaction",
            target_entity_id=tx_ids[0],
            undo_snapshot={"transaction_ids": tx_ids},
        )
        db.commit()
    return result


@app.post("/api/stock/reconcile", status_code=201, deprecated=True)
def reconcile_stock(payload: StockReconciliationPayload, db: Session = Depends(get_db)):
    """Deprecated compatibility endpoint; use /api/stock/stocktake."""
    return _apply_stocktake(payload, db)


@app.get("/api/stock/audit")
def audit_primary_stock(db: Session = Depends(get_db)):
    """Compare stored primary stock with the immutable historical ledger."""
    items = db.scalars(
        select(InventoryItem)
        .where(
            InventoryItem.kind.in_(("PART", "PRODUCT")),
        )
        .order_by(InventoryItem.sku, InventoryItem.id)
    ).all()
    ledger_rows = db.execute(
        select(
            StockTransactionItem.item_id,
            func.coalesce(func.sum(StockTransactionItem.quantity_change), 0),
            func.count(StockTransactionItem.id),
        )
        .join(StockTransaction, StockTransaction.id == StockTransactionItem.transaction_id)
        .where(
            StockTransactionItem.affects_primary_stock.is_(True),
            StockTransaction.transaction_type != "SAMPLE_ADJUST",
            # Historical-sum rule: a REVERSED original and its POSTED REVERSAL
            # both participate, so their deltas cancel exactly once.
            StockTransaction.status.in_(("POSTED", "REVERSED")),
        )
        .group_by(StockTransactionItem.item_id)
    ).all()
    ledger_by_item = {
        item_id: (float(quantity or 0), int(line_count or 0))
        for item_id, quantity, line_count in ledger_rows
    }
    result = []
    for item in items:
        stored_stock = float(item.stock_qty or 0)
        ledger_stock, line_count = ledger_by_item.get(item.id, (stored_stock, 0))
        difference = round(stored_stock - ledger_stock, 6)
        result.append({
            "item_id": item.id,
            "sku": item.sku,
            "name": item.name,
            "kind": item.kind,
            "active": bool(item.active),
            "stored_stock": stored_stock,
            "ledger_stock": round(ledger_stock, 6),
            "difference": difference,
            "ok": abs(difference) <= 1e-9,
            "audit_note": "无历史流水，使用当前库存作为基准" if line_count == 0 else None,
        })
    return result


@app.get("/api/backups")
def backups(request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    return list_backup_archives(db)


def receivable_dict(row: Receivable) -> dict:
    return {
        "id": row.id,
        "receivable_no": row.receivable_no,
        "order_id": row.order_id,
        "order_no": row.order.order_no if row.order else "",
        "related_stock_transaction_id": row.related_stock_transaction_id,
        "customer_name": row.customer_name,
        "amount": float(row.amount),
        "settled_amount": float(row.settled_amount or 0),
        "remaining_amount": round(float(row.amount) - float(row.settled_amount or 0), 2),
        "status": row.status,
        "notes": row.notes,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


@app.get("/api/finance/receivables")
def list_receivables(
    status: str | None = None,
    keyword: str = "",
    db: Session = Depends(get_db),
):
    query = select(Receivable).options(selectinload(Receivable.order))
    if status and status.strip():
        query = query.where(Receivable.status == status.strip().upper())
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(or_(
            Receivable.receivable_no.ilike(token),
            Receivable.customer_name.ilike(token),
            Receivable.order.has(SalesOrder.order_no.ilike(token)),
        ))
    rows = db.scalars(query.order_by(Receivable.created_at.desc())).all()
    result = []
    for row in rows:
        offset = _receivable_credit_offset(db, row.id)
        item = receivable_dict(row)
        item["credit_offset_amount"] = offset
        item["remaining_amount"] = round(float(row.amount) - float(row.settled_amount or 0) - offset, 2)
        result.append(item)
    return result


def payment_dict(row: Payment) -> dict:
    return {
        "id": row.id,
        "payment_no": row.payment_no,
        "customer_name": row.customer_name,
        "amount": float(row.amount),
        "allocated_amount": float(row.allocated_amount or 0),
        "remaining_amount": round(float(row.amount) - float(row.allocated_amount or 0), 2),
        "payment_date": row.payment_date.isoformat(),
        "method": row.method,
        "notes": row.notes,
        "created_at": row.created_at.isoformat(),
        "allocations": [
            {
                "id": alloc.id,
                "receivable_id": alloc.receivable_id,
                "amount": float(alloc.amount),
            }
            for alloc in row.allocations
        ],
    }


@app.get("/api/finance/payments")
def list_payments(
    keyword: str = "",
    start_date: date | None = None,
    end_date: date | None = None,
    db: Session = Depends(get_db),
):
    query = select(Payment).options(selectinload(Payment.allocations))
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(or_(
            Payment.payment_no.ilike(token),
            Payment.customer_name.ilike(token),
        ))
    if start_date:
        query = query.where(Payment.payment_date >= start_date)
    if end_date:
        query = query.where(Payment.payment_date <= end_date)
    rows = db.scalars(query.order_by(Payment.payment_date.desc(), Payment.id.desc())).all()
    return [payment_dict(row) for row in rows]


@app.post("/api/finance/payments", status_code=201)
def create_payment(
    payload: PaymentPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    amount = round(float(payload.amount), 2)
    if amount <= 0:
        raise HTTPException(400, "收款金额必须大于 0.00")
    payment = Payment(
        payment_no=serial("PAY", db),
        customer_name=payload.customer_name.strip(),
        amount=amount,
        payment_date=payload.payment_date,
        method=payload.method,
        notes=payload.notes.strip(),
    )
    db.add(payment)
    db.flush()
    record_submitted_draft(
        db,
        request=request,
        entry_type="PAYMENT",
        title=f"收款登记 {payment.payment_no}（{payment.customer_name}）",
        payload=payload.model_dump(mode="json"),
        target_entity_type="Payment",
        target_entity_id=payment.id,
        undo_snapshot={"payment_id": payment.id},
    )
    db.commit()
    db.refresh(payment)
    return payment_dict(payment)


@app.post("/api/finance/payments/{payment_id}/allocate", status_code=201)
def allocate_payment(
    payment_id: int,
    payload: PaymentAllocationPayload,
    db: Session = Depends(get_db),
    request: Request = None,
):
    alloc_amount = round(float(payload.amount), 2)
    if alloc_amount <= 0:
        raise HTTPException(400, "核销金额必须大于 0.00")
    # 固定顺序加行锁（MySQL；SQLite 忽略）：先 Payment 后 Receivable，再锁贷项，
    # 且不提前触发 selectinload 非锁读，防止 REPEATABLE READ 读到旧快照。
    payment_query = select(Payment).where(Payment.id == payment_id)
    receivable_query = select(Receivable).where(Receivable.id == payload.receivable_id)
    if db.bind and db.bind.dialect.name != "sqlite":
        payment_query = payment_query.with_for_update()
        receivable_query = receivable_query.with_for_update()
    payment = db.scalar(payment_query)
    if not payment:
        raise HTTPException(404, "付款记录不存在")
    receivable = db.scalar(receivable_query)
    if not receivable:
        raise HTTPException(404, "应收记录不存在")
    if receivable.status in {"CANCELLED", "SETTLED"}:
        raise HTTPException(409, "已结清或已取消的应收不能再核销")
    if (payment.customer_name or "").strip() != (receivable.customer_name or "").strip():
        raise HTTPException(
            409,
            f"收款客户 {payment.customer_name} 与应收客户 {receivable.customer_name} 不一致，不能核销",
        )
    credit_query = select(CustomerCredit).where(
        CustomerCredit.receivable_id == receivable.id,
        CustomerCredit.kind == "OFFSET_RECEIVABLE",
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        credit_query = credit_query.with_for_update()
    credit_offset = round(sum(float(c.amount or 0) for c in db.scalars(credit_query).all()), 2)
    payment_remaining = round(float(payment.amount) - float(payment.allocated_amount or 0), 2)
    receivable_remaining = _receivable_net_remaining(receivable, credit_offset)
    if alloc_amount > payment_remaining + 1e-9:
        raise HTTPException(409, f"付款剩余可分配 {payment_remaining:.2f}，不足以分配 {alloc_amount:.2f}")
    if alloc_amount > receivable_remaining + 1e-9:
        raise HTTPException(409, f"应收剩余可核销 {receivable_remaining:.2f}，不足以核销 {alloc_amount:.2f}")
    allocation = db.scalar(
        select(PaymentAllocation).where(
            PaymentAllocation.payment_id == payment.id,
            PaymentAllocation.receivable_id == receivable.id,
        )
    )
    if allocation is None:
        allocation = PaymentAllocation(
            payment_id=payment.id,
            receivable_id=receivable.id,
            amount=alloc_amount,
        )
        db.add(allocation)
    else:
        allocation.amount = round(float(allocation.amount) + alloc_amount, 2)
    payment.allocated_amount = round(float(payment.allocated_amount or 0) + alloc_amount, 2)
    receivable.settled_amount = round(float(receivable.settled_amount or 0) + alloc_amount, 2)
    receivable.status = _receivable_status_from_net(receivable, credit_offset)
    record_submitted_draft(
        db,
        request=request,
        entry_type="PAYMENT_ALLOCATE",
        title=f"应收核销 {payment.payment_no} → {receivable.receivable_no}",
        payload={"payment_id": payment.id, **payload.model_dump(mode="json")},
        target_entity_type="Payment",
        target_entity_id=payment.id,
        undo_snapshot={
            "payment_id": payment.id,
            "receivable_id": receivable.id,
            "amount": alloc_amount,
        },
    )
    db.commit()
    db.refresh(payment)
    return payment_dict(payment)


def customer_credit_dict(row: CustomerCredit) -> dict:
    return {
        "id": row.id,
        "credit_no": row.credit_no,
        "order_id": row.order_id,
        "order_return_id": row.order_return_id,
        "receivable_id": row.receivable_id,
        "customer_name": row.customer_name,
        "amount": float(row.amount),
        "settled_amount": float(row.settled_amount or 0),
        "remaining_amount": round(float(row.amount) - float(row.settled_amount or 0), 2),
        "kind": row.kind,
        "status": row.status,
        "notes": row.notes,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


@app.get("/api/finance/credits")
def list_customer_credits(
    status: str | None = None,
    keyword: str = "",
    db: Session = Depends(get_db),
):
    query = select(CustomerCredit)
    if status and status.strip():
        query = query.where(CustomerCredit.status == status.strip().upper())
    if keyword.strip():
        token = f"%{keyword.strip()}%"
        query = query.where(or_(
            CustomerCredit.credit_no.ilike(token),
            CustomerCredit.customer_name.ilike(token),
        ))
    rows = db.scalars(query.order_by(CustomerCredit.created_at.desc())).all()
    return [customer_credit_dict(row) for row in rows]


@app.post("/api/finance/credits/{credit_id}/settle", status_code=200)
def settle_customer_credit(
    credit_id: int,
    payload: CreditSettlementPayload,
    request: Request,
    db: Session = Depends(get_db),
):
    require_admin(request)
    credit_query = select(CustomerCredit).where(CustomerCredit.id == credit_id)
    if db.bind and db.bind.dialect.name != "sqlite":
        credit_query = credit_query.with_for_update()
    credit = db.scalar(credit_query)
    if not credit:
        raise HTTPException(404, "客户贷项不存在")
    if credit.status == "SETTLED":
        raise HTTPException(409, "该贷项已结清")
    settle_amt = round(float(payload.settled_amount), 2)
    if settle_amt <= 0:
        raise HTTPException(400, "退款金额必须大于 0.00")
    remaining = round(float(credit.amount) - float(credit.settled_amount or 0), 2)
    if settle_amt > remaining + 1e-9:
        raise HTTPException(409, f"贷项剩余 {remaining:.2f}，不足以登记 {settle_amt:.2f}")
    credit.settled_amount = round(float(credit.settled_amount or 0) + settle_amt, 2)
    if float(credit.settled_amount) >= float(credit.amount) - 1e-9:
        credit.status = "SETTLED"
    if payload.notes.strip():
        credit.notes = (credit.notes + "\n" if credit.notes else "") + payload.notes.strip()
    db.commit()
    db.refresh(credit)
    return customer_credit_dict(credit)


@app.get("/api/users")
def list_users(request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    rows = db.scalars(select(User).order_by(User.id)).all()
    return [
        {
            "id": row.id,
            "username": row.username,
            "display_name": row.display_name,
            "role": row.role,
            "active": row.active,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


def _guard_last_active_admin(
    db: Session,
    user: User,
    *,
    new_role: str,
    new_active: bool,
) -> None:
    if not (user.active and user.role == "ADMIN"):
        return
    if new_active and new_role == "ADMIN":
        return
    query = (
        select(User.id)
        .where(User.active.is_(True), User.role == "ADMIN")
        .order_by(User.id)
    )
    if db.bind and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    active_admin_ids = db.scalars(query).all()
    if len(active_admin_ids) <= 1:
        raise HTTPException(409, "系统必须至少保留一个启用的管理员账号。")


@app.post("/api/users", status_code=201)
def create_user(payload: UserPayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    existing = db.scalar(select(User).where(User.username == payload.username.strip()))
    if existing:
        raise HTTPException(409, "用户名已存在")
    user = User(
        username=payload.username.strip(),
        password_hash=hash_password(payload.password),
        display_name=payload.display_name.strip(),
        role=payload.role,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
    }


@app.put("/api/users/{user_id}")
def update_user(user_id: int, payload: UserUpdatePayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(404, "用户不存在")
    previous_role = user.role
    previous_active = bool(user.active)
    _guard_last_active_admin(
        db,
        user,
        new_role=payload.role,
        new_active=payload.active,
    )
    user.display_name = payload.display_name.strip()
    user.role = payload.role
    user.active = payload.active
    if payload.password:
        user.password_hash = hash_password(payload.password)
        user.token_version = int(user.token_version or 0) + 1
    db.commit()
    state = getattr(request, "state", None)
    if state is not None:
        state.audit_target = user.username
        state.audit_summary = (
            f"用户 {user.username} 状态 {('启用' if previous_active else '停用')}→{('启用' if user.active else '停用')}，"
            f"角色 {previous_role}→{user.role}"
        )
    return {"ok": True}


@app.delete("/api/users/{user_id}")
def delete_user(user_id: int, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(404, "用户不存在")
    _guard_last_active_admin(db, user, new_role=user.role, new_active=False)
    user.active = False
    db.commit()
    state = getattr(request, "state", None)
    if state is not None:
        state.audit_target = user.username
        state.audit_summary = f"用户 {user.username} 已停用（账号保留用于审计）"
    return {"ok": True}


@app.post("/api/backups", status_code=201)
def create_backup(request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    return create_backup_archive(db)


@app.get("/api/backups/{filename}/download")
def download_backup(filename: str, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    if backup_storage_mode() == "db":
        try:
            data = read_backup_bytes(db, filename)
        except BackupError as error:
            raise HTTPException(400, str(error)) from error
        except FileNotFoundError as error:
            raise HTTPException(404, "备份文件不存在") from error
        from fastapi.responses import Response as _Response

        return _Response(content=data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    try:
        path = resolve_backup_file(filename)
    except BackupError as error:
        raise HTTPException(400, str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(404, "备份文件不存在") from error
    return FileResponse(path, media_type="application/zip", filename=path.name)


@app.post("/api/backups/{filename}/restore")
def restore_backup(filename: str, payload: BackupRestorePayload, request: Request, db: Session = Depends(get_db)):
    require_admin(request)
    if payload.confirm_filename != filename:
        raise HTTPException(400, "确认文件名与待恢复备份不一致")
    try:
        if backup_storage_mode() == "db":
            result = restore_backup_archive(db, filename)
        else:
            path = resolve_backup_file(filename)
            result = restore_backup_archive(db, path)
        rb_count = int(result.get("rolled_back_count") or 0)
        request.state.audit_target = filename
        request.state.audit_detail = f"backup={filename}; stage=COMPLETED; rolled_back={rb_count}"
        request.state.audit_summary = (
            f"回退至 {filename}（覆盖 {rb_count} 条较新操作），请及时检查数据"
            if rb_count > 0
            else f"回退至 {filename}，请及时检查数据"
        )
        return result
    except BackupError as error:
        raise HTTPException(400, str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(404, "备份文件不存在") from error
    except BackupRestoreError as error:
        request.state.audit_target = filename
        request.state.audit_detail = f"backup={filename}; stage={error.stage}; {error}"
        request.state.audit_summary = f"备份 {filename} 恢复失败（{error.stage}）"
        raise HTTPException(500, str(error)) from error


async def security_headers(request: Request, call_next):
    response = await call_next(request)
    # 内部 ERP 不允许被搜索引擎与机器人抓取索引。
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; font-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'",
    )
    return response


# Starlette 中间件按 LIFO（后注册在外层）执行：
# 外 -> 内：security_headers -> CORSMiddleware -> enforce_rbac -> broadcast_successful_writes -> handler
app.add_middleware(BaseHTTPMiddleware, dispatch=broadcast_successful_writes)
app.add_middleware(BaseHTTPMiddleware, dispatch=enforce_rbac)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3333", "http://127.0.0.1:3333", "http://localhost:8000", "http://127.0.0.1:8000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Refreshed-Token", DATA_EPOCH_HEADER],
)
app.add_middleware(BaseHTTPMiddleware, dispatch=security_headers)




@app.post("/api/orders/{order_id}/revert-draft")
def revert_sales_order_to_draft(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    user_id = int(getattr(getattr(request, "state", None), "current_user_id", 0) or 0)
    if user_id <= 0:
        raise HTTPException(403, "请使用本人账号登录后操作")
    order = revert_order_to_draft(db, order_id, user_id=user_id, enforce_window=True)
    linked = db.scalars(
        select(EntryDraft).where(
            EntryDraft.entry_type == "SALES_ORDER_CONFIRM",
            EntryDraft.target_entity_id == order_id,
            EntryDraft.status == "SUBMITTED",
            EntryDraft.submitted_by_user_id == user_id,
        )
    ).all()
    for d in linked:
        d.status = "DRAFT"
        d.submitted_at = None
        d.submitted_by_user_id = None
        d.undo_snapshot_json = None
    db.commit()
    return {"ok": True, "order": order_dict(load_order(db, order.id))}


@app.get("/api/drafts")
def list_entry_drafts(
    entry_type: str = "",
    include_submitted: bool = True,
    request: Request = None,
    db: Session = Depends(get_db),
):
    user_id = int(getattr(getattr(request, "state", None), "current_user_id", 0) or 0)
    if user_id <= 0:
        return []
    query = select(EntryDraft).where(EntryDraft.created_by_user_id == user_id)
    types = [t.strip().upper() for t in entry_type.split(",") if t.strip()]
    if types:
        query = query.where(EntryDraft.entry_type.in_(types))
    if not include_submitted:
        query = query.where(EntryDraft.status == "DRAFT")
    rows = db.scalars(query.order_by(EntryDraft.updated_at.desc(), EntryDraft.id.desc()).limit(100)).all()
    now = datetime.now()
    result = []
    for row in rows:
        item = draft_dict(row, now=now)
        if row.status == "SUBMITTED" and not item["can_undo"]:
            continue
        result.append(item)
    return result


@app.post("/api/drafts", status_code=201)
def create_entry_draft(
    payload: EntryDraftPayload,
    request: Request,
    db: Session = Depends(get_db),
):
    user_id = int(getattr(getattr(request, "state", None), "current_user_id", 0) or 0)
    username = str(getattr(getattr(request, "state", None), "current_username", "") or "")
    if user_id <= 0:
        raise HTTPException(403, "请使用本人账号登录后保存草稿")
    etype = payload.entry_type.strip().upper()
    if etype not in SUPPORTED_ENTRY_TYPES:
        raise HTTPException(400, f"不支持的草稿类型: {etype}")
    draft_count = db.scalar(
        select(func.count())
        .select_from(EntryDraft)
        .where(EntryDraft.created_by_user_id == user_id, EntryDraft.status == "DRAFT")
    ) or 0
    if int(draft_count) >= 100:
        raise HTTPException(409, "未提交草稿数量已达上限（100条），请先清理或提交后再新建")
    row = EntryDraft(
        entry_type=etype,
        status="DRAFT",
        title=(payload.title or etype).strip()[:255],
        payload_json=json.dumps(payload.payload, ensure_ascii=False, default=str),
        created_by_user_id=user_id,
        created_by_username=username[:120],
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return draft_dict(row)


@app.put("/api/drafts/{draft_id}")
def update_entry_draft(
    draft_id: int,
    payload: EntryDraftUpdatePayload,
    request: Request,
    db: Session = Depends(get_db),
):
    user_id = int(getattr(getattr(request, "state", None), "current_user_id", 0) or 0)
    row = db.get(EntryDraft, draft_id)
    if not row:
        raise HTTPException(404, "草稿不存在")
    if row.created_by_user_id != user_id:
        raise HTTPException(403, "只能编辑本人创建的草稿")
    if row.status != "DRAFT":
        raise HTTPException(409, "已提交记录不能直接编辑，请先在 5 分钟内撤回至草稿")
    if payload.title is not None:
        row.title = payload.title.strip()[:255]
    row.payload_json = json.dumps(payload.payload, ensure_ascii=False, default=str)
    db.commit()
    db.refresh(row)
    return draft_dict(row)


@app.delete("/api/drafts/{draft_id}")
def delete_entry_draft(
    draft_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    user_id = int(getattr(getattr(request, "state", None), "current_user_id", 0) or 0)
    row = db.get(EntryDraft, draft_id)
    if not row:
        raise HTTPException(404, "草稿不存在")
    if row.created_by_user_id != user_id:
        raise HTTPException(403, "只能删除本人创建的草稿")
    if row.status != "DRAFT":
        raise HTTPException(409, "已提交记录不能直接删除")
    db.delete(row)
    db.commit()
    return {"ok": True}


@app.post("/api/drafts/{draft_id}/submit", status_code=201)
def submit_entry_draft(
    draft_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    row = db.get(EntryDraft, draft_id)
    if not row:
        raise HTTPException(404, "草稿不存在")
    return submit_draft(db, row, request)


@app.post("/api/drafts/{draft_id}/undo")
def undo_entry_draft(
    draft_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    row = db.get(EntryDraft, draft_id)
    if not row:
        raise HTTPException(404, "提交记录不存在")
    return undo_draft(db, row, request)

@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    from fastapi.responses import PlainTextResponse

    return PlainTextResponse("User-agent: *\nDisallow: /\n")


SCAN_PATH_PREFIXES = (
    ".env", ".git", "wp-admin", "wp-login", "wp-content", "phpmyadmin",
    "adminer", ".aws", "config.php", "xmlrpc.php", "vendor/", "cgi-bin",
)


FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
ASSETS_DIR = FRONTEND_DIST / "assets"
if ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")


@app.get("/{full_path:path}", include_in_schema=False)
def frontend(full_path: str):
    if full_path.startswith("api/"):
        raise HTTPException(404, "API endpoint not found")
    if full_path.lower().startswith(SCAN_PATH_PREFIXES):
        raise HTTPException(404, "Not found")
    index = FRONTEND_DIST / "index.html"
    if index.exists():
        return FileResponse(index)
    return {"message": "前端尚未构建，请先执行 npm --prefix frontend run build", "api_docs": "/docs"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
