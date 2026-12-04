from __future__ import annotations

from datetime import date, datetime
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
from typing import Any
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from sqlalchemy import Date, DateTime, delete, select
from sqlalchemy.orm import Session

from .database import PROJECT_ROOT
from .models import (
    BackupArchive, CustomerCredit, DocumentNumberRule, EntryDraft, ExternalProcessingBatch,
    InventoryItem, Mold, OperationLog, OrderReturn, OrderShipmentAllocation, Payment,
    PaymentAllocation, ProductBomItem, ProductMold, ProductionAllocation, ProductionCalendarException,
    ProductionCapability, ProductionLine, ProductionMaterialReservation, ProductionRun,
    ProductionSetting, PurchaseCommitment, Receivable, SalesOrder, SalesOrderItem,
    StockReservation, StockTransaction, StockTransactionItem, User,
)
from .realtime import bump_data_epoch, invalidate_epoch_cache, rolled_back_operations

BACKUP_DIRECTORY = PROJECT_ROOT / "backups"
AUTO_BACKUP_DEFAULT_KEEP = 50
BACKUP_SCHEMA_VERSION = 25
_MAX_META_BYTES = 1 * 1024 * 1024
_MAX_BACKUP_JSON_BYTES = 100 * 1024 * 1024
_ALLOWED_BACKUP_TYPES = {"MANUAL", "PRE_RESTORE", "AUTO"}


def auto_backup_enabled() -> bool:
    return os.getenv("ERP_AUTO_BACKUP_ENABLED", "1").strip().lower() not in {"0", "false", "no"}


def auto_backup_keep_limit() -> int:
    try:
        return int(os.getenv("ERP_AUTO_BACKUP_KEEP", "").strip() or AUTO_BACKUP_DEFAULT_KEEP)
    except ValueError:
        return AUTO_BACKUP_DEFAULT_KEEP


def backup_storage_mode() -> str:
    return "db" if os.getenv("ERP_BACKUP_STORAGE", "").strip().lower() == "db" else "file"


BACKUP_TABLES = (
    InventoryItem.__table__, SalesOrder.__table__, ProductBomItem.__table__, SalesOrderItem.__table__,
    ProductionLine.__table__, ProductionSetting.__table__, DocumentNumberRule.__table__, Mold.__table__,
    ProductMold.__table__, ProductionCapability.__table__, StockReservation.__table__, ProductionRun.__table__,
    ProductionAllocation.__table__, ProductionMaterialReservation.__table__, StockTransaction.__table__,
    StockTransactionItem.__table__, OrderShipmentAllocation.__table__, OrderReturn.__table__,
    ExternalProcessingBatch.__table__, PurchaseCommitment.__table__, ProductionCalendarException.__table__,
    Receivable.__table__, Payment.__table__, PaymentAllocation.__table__, CustomerCredit.__table__,
    User.__table__, OperationLog.__table__, EntryDraft.__table__,
)
DELETE_TABLES = tuple(reversed(BACKUP_TABLES))

_SCHEMA_EMPTY_TABLES: tuple[tuple[int, tuple[str, ...]], ...] = (
    (5, ("operation_logs", "production_lines", "molds", "product_molds", "production_capabilities", "production_runs", "production_allocations")),
    (11, ("order_returns", "external_processing_batches")),
    (12, ("production_material_reservations",)),
    (14, ("purchase_commitments",)),
    (15, ("production_calendar_exceptions",)),
    (16, ("receivables", "payments", "payment_allocations", "users")),
    (18, ("order_shipment_allocations",)),
    (20, ("customer_credits",)),
    (23, ("entry_drafts",)),
)

_SCHEMA_ROW_DEFAULTS: tuple[tuple[int, str, dict[str, Any]], ...] = (
    (5, "inventory_items", {"supply_mode": "STOCK", "sample_stock_qty": 0, "daily_capacity": 0}),
    (5, "sales_orders", {"estimated_completion_at": None, "eta_calculated_at": None, "eta_reliable": False, "eta_note": ""}),
    (5, "sales_order_items", {"reserved_quantity": 0, "production_required_quantity": 0, "estimated_completion_at": None, "eta_reliable": False, "eta_note": ""}),
    (5, "production_runs", {"mold_slot": 1}), (7, "production_runs", {"schedule_locked": False}),
    (8, "production_settings", {"schedule_auto_snap": True}), (10, "sales_order_items", {"shipped_quantity": 0}),
    (10, "stock_transactions", {"related_production_run_id": None, "order_no_snapshot": None, "counterparty_name_snapshot": None, "counterparty_phone_snapshot": None, "counterparty_address_snapshot": None, "operator_snapshot": None}),
    (10, "stock_transaction_items", {"sku_snapshot": None, "name_snapshot": None, "spec_snapshot": None, "unit_snapshot": None, "unit_price_snapshot": None, "line_total_snapshot": None}),
    (11, "inventory_items", {"semi_finished_qty": 0, "processing_qty": 0, "requires_external_processing": False, "external_process_name": ""}),
    (11, "sales_order_items", {"returned_quantity": 0, "pipeline_quantity": 0}),
    (12, "production_runs", {"scrap_quantity": 0, "termination_reason": "", "terminated_at": None, "workflow_version": 1}),
    (13, "stock_transactions", {"status": "POSTED", "reversal_of_transaction_id": None, "reversed_by_transaction_id": None}),
    (13, "stock_transaction_items", {"inventory_bucket": "FINISHED", "affects_primary_stock": True}),
    (14, "inventory_items", {"default_external_lead_days": 0}), (14, "order_returns", {"resolution": "REFUND"}),
    (14, "external_processing_batches", {"expected_return_at": None}), (15, "production_settings", {"working_weekdays": "1,2,3,4,5"}),
    (16, "operation_logs", {"business_summary": ""}), (17, "sales_order_items", {"replacement_pending_quantity": 0}),
    (17, "receivables", {"related_stock_transaction_id": None}), (18, "sales_order_items", {"replacement_shipped_quantity": 0}),
    (19, "external_processing_batches", {"processing_cost": 0}),
    (21, "order_returns", {"refund_unit_price_snapshot": None, "return_unit_cost_snapshot": None}),
    (22, "users", {"navigation_config": ""}), (23, "external_processing_batches", {"scrap_quantity": 0}),
    (23, "purchase_commitments", {"related_transaction_id": None}),
    (23, "sales_orders", {"created_by_user_id": None, "submitted_by_user_id": None, "submitted_at": None}),
    (24, "users", {"token_version": 0}),
)


class BackupError(ValueError):
    pass


class BackupRestoreError(RuntimeError):
    def __init__(self, stage: str, message: str, *, safety_backup: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.stage, self.safety_backup = stage, safety_backup


def _json_value(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (datetime, date)) else v


def _decode_row(table, row: dict[str, Any]) -> dict[str, Any]:
    cols = {c.name: c for c in table.columns}
    if set(row) - set(cols):
        raise BackupError(f"备份中的 {table.name} 表包含未知字段")
    res: dict[str, Any] = {}
    for k, v in row.items():
        c = cols[k]
        try:
            if v is not None and isinstance(v, str):
                if isinstance(c.type, DateTime):
                    v = datetime.fromisoformat(v)
                elif isinstance(c.type, Date):
                    v = date.fromisoformat(v)
        except ValueError as error:
            raise BackupError(f"备份中的 {table.name}.{k} 日期格式不正确") from error
        res[k] = v
    return res


def _upgrade_payload_tables(payload: dict[str, Any], ver: int) -> None:
    tables = payload["tables"]
    for mv, names in _SCHEMA_EMPTY_TABLES:
        if ver <= mv:
            for n in names:
                tables.setdefault(n, [])
    if ver <= 5:
        for r in tables.get("inventory_items", []):
            r.setdefault("mold_count", 1 if r.get("kind") == "PRODUCT" else 0)
        for r in tables.get("sales_orders", []):
            r.setdefault("required_date", r.get("order_date"))
        rp = {r.get("id"): r.get("sale_price", 0) for r in tables.get("inventory_items", [])}
        for r in tables.get("sales_order_items", []):
            r.setdefault("reference_price", rp.get(r.get("product_id"), r.get("unit_price", 0)))
        tables.setdefault("stock_reservations", [{"id": i + 1, "order_item_id": r["id"], "product_id": r["product_id"], "quantity": r.get("reserved_quantity", 0), "status": "ACTIVE" if r.get("reserved_quantity", 0) > 0 else "RELEASED", "created_at": payload["created_at"], "updated_at": payload["created_at"]} for i, r in enumerate(tables.get("sales_order_items", []))])
    if ver <= 6:
        lines = sorted(tables.get("production_lines", []), key=lambda r: r.get("id", 0))
        slots = {r.get("id"): i + 1 for i, r in enumerate(lines)}
        tables["production_settings"] = [{"id": 1, "line_count": max(sum(bool(r.get("active", True)) for r in lines), 1), "updated_at": payload["created_at"]}]
        caps: dict[int, dict[str, Any]] = {}
        for r in tables.get("production_capabilities", []):
            r["line_id"], pid = None, r.get("product_id")
            if caps.get(pid) is None or float(r.get("nominal_daily_capacity", 0)) > float(caps[pid].get("nominal_daily_capacity", 0)):
                caps[pid] = r
        tables["production_capabilities"] = list(caps.values())
        for r in tables.get("production_runs", []):
            r.setdefault("line_slot", slots.get(r.get("line_id"), 1)); r["line_id"] = None
    if ver <= 9:
        lcap = {}
        for r in tables.get("production_capabilities", []):
            if r.get("active", True):
                pid = int(r.get("product_id", 0) or 0)
                lcap[pid] = max(lcap.get(pid, 0), int(r.get("nominal_daily_capacity", 0) or 0))
        for r in tables.get("inventory_items", []):
            if r.get("kind") == "PRODUCT":
                r["daily_capacity"] = int(r.get("daily_capacity", 0) or lcap.get(int(r.get("id", 0) or 0), 0))
    if ver <= 22:
        ca = payload.get("created_at") or datetime.now().isoformat()
        tables.setdefault("document_number_rules", [{"id": i, "document_type": dt, "prefix": dt, "next_number": 1, "digits": 6, "updated_at": ca} for i, dt in enumerate(("SO", "ST", "PR", "EP", "RT", "AR", "PAY", "CR"), start=1)])
    for mv, tname, defs in _SCHEMA_ROW_DEFAULTS:
        if ver <= mv:
            for r in tables.get(tname, []):
                for k, v in defs.items():
                    r.setdefault(k, v)
    payload["schema_version"] = BACKUP_SCHEMA_VERSION


def _read_zip_member(arc: ZipFile, name: str, max_bytes: int) -> bytes:
    info = arc.getinfo(name)
    if info.file_size > max_bytes:
        raise BackupError("备份内容体积超过安全限制")
    with arc.open(info, "r") as fp:
        data = fp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise BackupError("备份内容体积超过安全限制")
    return data


def _load_archive(path: Path) -> dict[str, Any]:
    return _load_archive_bytes(path.read_bytes())


def _load_archive_bytes(data: bytes) -> dict[str, Any]:
    try:
        with ZipFile(BytesIO(data), "r") as arc:
            pl = json.loads(_read_zip_member(arc, "backup.json", _MAX_BACKUP_JSON_BYTES).decode("utf-8"))
    except (BadZipFile, KeyError, json.JSONDecodeError, UnicodeDecodeError) as error:
        raise BackupError("备份文件已损坏或格式不正确") from error
    sv = pl.get("schema_version")
    if not isinstance(sv, int) or isinstance(sv, bool) or not (1 <= sv <= BACKUP_SCHEMA_VERSION):
        raise BackupError("备份版本与当前系统不兼容")
    ca = pl.get("created_at")
    if not isinstance(ca, str):
        raise BackupError("备份缺少有效的创建时间")
    try:
        datetime.fromisoformat(ca)
    except ValueError as error:
        raise BackupError("备份缺少有效的创建时间") from error
    if pl.get("backup_type", "MANUAL") not in _ALLOWED_BACKUP_TYPES:
        raise BackupError("备份类型无效")
    tables = pl.get("tables")
    if not isinstance(tables, dict):
        raise BackupError("备份缺少数据表内容")
    if sv < BACKUP_SCHEMA_VERSION:
        _upgrade_payload_tables(pl, sv)
    if set(tables) != {t.name for t in BACKUP_TABLES}:
        raise BackupError("备份包含的数据表与当前系统不一致")
    for tname, rows in tables.items():
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise BackupError(f"备份中的 {tname} 表格式不正确")
    return pl


def _metadata_bytes(filename: str, size_bytes: int, payload: dict[str, Any]) -> dict[str, Any]:
    counts = {n: len(rs) for n, rs in payload["tables"].items()}
    return {"filename": filename, "created_at": payload["created_at"], "backup_type": payload.get("backup_type", "MANUAL"), "source_backup": payload.get("source_backup"), "size_bytes": size_bytes, "table_counts": counts, "total_records": sum(counts.values())}


def _metadata(path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    return _metadata_bytes(path.name, path.stat().st_size, payload)


def _validate_meta_json(m: Any) -> dict[str, Any] | None:
    if not isinstance(m, dict):
        return None
    ca = m.get("created_at")
    if not isinstance(ca, str):
        return None
    try:
        datetime.fromisoformat(ca)
    except ValueError:
        return None
    bt = m.get("backup_type", "MANUAL")
    if not isinstance(bt, str) or bt not in _ALLOWED_BACKUP_TYPES:
        return None
    sb = m.get("source_backup")
    if sb is not None and not isinstance(sb, str):
        return None
    tc = m.get("table_counts")
    if not isinstance(tc, dict) or any(
        not isinstance(k, str) or not isinstance(v, int) or isinstance(v, bool) or v < 0
        for k, v in tc.items()
    ):
        return None
    tr = m.get("total_records")
    if not isinstance(tr, int) or isinstance(tr, bool) or tr != sum(tc.values()):
        return None
    return {"created_at": ca, "backup_type": bt, "source_backup": sb, "table_counts": tc, "total_records": tr}


def _read_meta_zip(src, filename: str, size_fn, loader) -> dict[str, Any]:
    try:
        with ZipFile(src, "r") as arc:
            if "meta.json" in arc.namelist():
                m = json.loads(_read_zip_member(arc, "meta.json", _MAX_META_BYTES).decode("utf-8"))
                valid = _validate_meta_json(m)
                if valid is not None:
                    return {"filename": filename, **valid, "size_bytes": size_fn()}
    except (BadZipFile, BackupError, KeyError, json.JSONDecodeError, UnicodeDecodeError, TypeError, OSError):
        pass
    return _metadata_bytes(filename, size_fn(), loader())


def validate_backup_filename(filename: str) -> None:
    if Path(filename).name != filename or not filename.startswith("erp-") or not filename.endswith(".zip"):
        raise BackupError("备份文件名无效")


def read_backup_bytes(db: Session, filename: str) -> bytes:
    validate_backup_filename(filename)
    row = db.scalar(select(BackupArchive).where(BackupArchive.filename == filename))
    if row is None:
        raise FileNotFoundError(filename)
    return bytes(row.payload)


def resolve_backup_file(filename: str) -> Path:
    validate_backup_filename(filename)
    path = (BACKUP_DIRECTORY / filename).resolve()
    if path.parent != BACKUP_DIRECTORY.resolve():
        raise BackupError("备份文件路径无效")
    if not path.is_file():
        raise FileNotFoundError(filename)
    return path


def list_backup_archives(db: Session | None = None) -> list[dict[str, Any]]:
    if backup_storage_mode() == "db":
        if db is None:
            return []
        res = []
        for r in db.scalars(select(BackupArchive).order_by(BackupArchive.created_at.desc(), BackupArchive.id.desc())).all():
            try:
                raw = bytes(r.payload)
                res.append(_read_meta_zip(BytesIO(raw), r.filename, lambda r=r: int(r.size_bytes or 0), lambda raw=raw: _load_archive_bytes(raw)))
            except BackupError:
                continue
        return res
    if not BACKUP_DIRECTORY.exists():
        return []
    res = []
    for p in BACKUP_DIRECTORY.glob("erp-*.zip"):
        try:
            res.append(_read_meta_zip(p, p.name, lambda p=p: p.stat().st_size, lambda p=p: _load_archive(p)))
        except (BackupError, OSError):
            continue
    return sorted(res, key=lambda item: item["created_at"], reverse=True)


def create_backup_archive(db: Session, backup_type: str = "MANUAL", source_backup: str | None = None) -> dict[str, Any]:
    created_at = datetime.now().astimezone()
    tables: dict[str, list[dict[str, Any]]] = {}
    for table in BACKUP_TABLES:
        dcols = {c.name for c in table.columns if isinstance(c.type, (Date, DateTime))}
        rows = db.execute(table.select().order_by(table.c.id)).mappings().all()
        tables[table.name] = [{k: (_json_value(v) if k in dcols else v) for k, v in r.items()} for r in rows] if dcols else [dict(r) for r in rows]
    ciso = created_at.isoformat()
    pl = {"schema_version": BACKUP_SCHEMA_VERSION, "created_at": ciso, "backup_type": backup_type, "source_backup": source_backup, "database_dialect": db.bind.dialect.name if db.bind else "unknown", "tables": tables}
    counts = {n: len(rs) for n, rs in tables.items()}
    meta = {"schema_version": BACKUP_SCHEMA_VERSION, "created_at": ciso, "backup_type": backup_type, "source_backup": source_backup, "table_counts": counts, "total_records": sum(counts.values())}
    pfx = {"PRE_RESTORE": "erp-pre-restore", "AUTO": "erp-auto"}.get(backup_type, "erp-backup")
    sfx = f"-{secrets.token_hex(2)}" if backup_type == "AUTO" else ""
    fn = f"{pfx}-{created_at.strftime('%Y%m%d-%H%M%S-%f')}{sfx}.zip"
    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED, compresslevel=1) as arc:
        arc.writestr("meta.json", json.dumps(meta, ensure_ascii=False, separators=(",", ":")))
        arc.writestr("backup.json", json.dumps(pl, ensure_ascii=False, separators=(",", ":")))
    data = buf.getvalue()
    if backup_storage_mode() == "db":
        db.add(BackupArchive(filename=fn, backup_type=backup_type, source_backup=source_backup, size_bytes=len(data), payload=data))
        db.commit()
        return _metadata_bytes(fn, len(data), pl)
    BACKUP_DIRECTORY.mkdir(parents=True, exist_ok=True)
    target, tmp = BACKUP_DIRECTORY / fn, BACKUP_DIRECTORY / (fn + ".tmp")
    try:
        tmp.write_bytes(data); tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return _metadata(target, pl)


def prune_auto_backups(db: Session, keep: int | None = None) -> int:
    limit = auto_backup_keep_limit() if keep is None else keep
    if limit <= 0:
        return 0
    if backup_storage_mode() == "db":
        stale = db.scalars(select(BackupArchive.id).where(BackupArchive.backup_type == "AUTO").order_by(BackupArchive.created_at.desc(), BackupArchive.id.desc()).offset(limit)).all()
        if not stale:
            return 0
        db.execute(delete(BackupArchive).where(BackupArchive.id.in_(stale))); db.commit()
        return len(stale)
    if not BACKUP_DIRECTORY.exists():
        return 0
    rem = 0
    for s in sorted(BACKUP_DIRECTORY.glob("erp-auto-*.zip"), key=lambda p: p.name, reverse=True)[limit:]:
        try:
            s.unlink(); rem += 1
        except OSError:
            continue
    return rem


def create_auto_backup_archive(db: Session, source_operation: str) -> dict[str, Any]:
    m = create_backup_archive(db, "AUTO", source_operation[:255])
    prune_auto_backups(db)
    return m


def _validate_rebuilt_state(db: Session) -> None:
    al = db.scalars(select(SalesOrderItem).join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id).where(SalesOrder.status.in_(("CONFIRMED", "WAITING_MATERIALS", "READY_TO_SHIP", "PARTIALLY_SHIPPED")))).all()
    lids = [l.id for l in al]
    res_map = {r.order_item_id: r for r in db.scalars(select(StockReservation).where(StockReservation.order_item_id.in_(lids))).all()} if lids else {}
    for l in al:
        r = res_map.get(l.id)
        if r is None:
            raise BackupError(f"订单行 {l.id} 缺少库存预留")
        if r.product_id != l.product_id:
            raise BackupError(f"订单行 {l.id} 的库存预留产品不一致")
        if int(r.quantity or 0) != int(l.reserved_quantity or 0):
            raise BackupError(f"订单行 {l.id} 的库存预留缓存不一致")
        if any(float(v or 0) < 0 for v in (l.reserved_quantity, l.pipeline_quantity, l.production_required_quantity)):
            raise BackupError(f"订单行 {l.id} 的派生数量无效")
    if db.scalars(select(ProductionAllocation).where(ProductionAllocation.quantity <= 0)).first() is not None:
        raise BackupError("生产计划包含无效的非正数分配")
    if db.scalars(select(ProductionMaterialReservation).where(ProductionMaterialReservation.status == "ACTIVE", ProductionMaterialReservation.quantity <= 0)).first() is not None:
        raise BackupError("生产计划包含无效的物料预留")
    neg = db.scalars(select(InventoryItem).where((InventoryItem.stock_qty < -1e-9) | (InventoryItem.semi_finished_qty < 0) | (InventoryItem.processing_qty < 0) | (InventoryItem.sample_stock_qty < 0))).first()
    if neg is not None:
        raise BackupError(f"物料 {neg.sku} 存在负数库存，无法安全完成恢复")


def restore_backup_archive(db: Session, path: Path | str) -> dict[str, Any]:
    if backup_storage_mode() == "db":
        fn = Path(path).name if isinstance(path, Path) else str(path)
        pl, path = _load_archive_bytes(read_backup_bytes(db, fn)), Path(fn)
    else:
        pl = _load_archive(path)
    tmap = {t.name: t for t in BACKUP_TABLES}
    decoded = {tn: [_decode_row(tmap[tn], r) for r in rs] for tn, rs in pl["tables"].items()}
    try:
        safety = create_backup_archive(db, "PRE_RESTORE", path.name)
    except Exception as error:
        raise BackupRestoreError("PRE_RESTORE", "无法创建恢复前安全备份，恢复操作已取消") from error
    db.rollback()
    try:
        from .planning import acquire_planner_lock, recalculate_production_plan
        acquire_planner_lock(db)
        max_log = max((int(r.get("id") or 0) for r in decoded.get("operation_logs", [])), default=0)
        rb_cnt, rb_ops = rolled_back_operations(db, max_log)
        for t in DELETE_TABLES:
            db.execute(t.delete())
        for t in BACKUP_TABLES:
            if decoded[t.name]:
                db.execute(t.insert(), decoded[t.name])
        recalculate_production_plan(db)
        _validate_rebuilt_state(db)
        new_ep = bump_data_epoch(db)
        db.commit()
    except Exception as error:
        db.rollback(); db.expire_all(); invalidate_epoch_cache(db)
        raise BackupRestoreError("RESTORE_REBUILD_VALIDATE", "备份恢复或派生状态重建失败，数据事务已回滚；系统未将本次操作视为恢复成功，请管理员检查并保留 PRE_RESTORE 安全备份", safety_backup=safety) from error
    if backup_storage_mode() == "db":
        row = db.scalar(select(BackupArchive).where(BackupArchive.filename == path.name))
        rest = _metadata_bytes(path.name, int(row.size_bytes or 0) if row else 0, pl)
    else:
        rest = _metadata(path, pl)
    return {"ok": True, "restored_backup": rest, "safety_backup": safety, "restored_records": rest["total_records"], "data_epoch": new_ep, "rolled_back_count": rb_cnt, "rolled_back_operations": rb_ops}
