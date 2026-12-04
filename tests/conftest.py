import os
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

os.environ.setdefault("ERP_PBKDF2_ITERATIONS", "1000")
_BACKEND = str(Path(__file__).resolve().parents[1] / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.backup as backup_module
import app.main as main_module
from app.auth import create_access_token
from app.database import Base, get_db
from app.models import InventoryItem, ProductBomItem, SalesOrder, SalesOrderItem, User
from app.services import hash_password

_TEMPLATE_CONN: sqlite3.Connection | None = None


def fast_sqlite_engine(shared: bool = False):
    global _TEMPLATE_CONN
    if _TEMPLATE_CONN is None:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        eng = create_engine("sqlite://", creator=lambda: conn, poolclass=StaticPool)
        Base.metadata.create_all(eng)
        _TEMPLATE_CONN = conn
    dest = sqlite3.connect(":memory:", check_same_thread=False)
    _TEMPLATE_CONN.backup(dest)
    return create_engine("sqlite://", creator=lambda: dest, poolclass=StaticPool)


def make_db() -> Session:
    return Session(fast_sqlite_engine())


def make_app_db(tmp_path, monkeypatch):
    factory = sessionmaker(bind=fast_sqlite_engine(shared=True))

    def override_get_db():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    main_module.app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(main_module, "SessionLocal", factory)
    monkeypatch.setattr(backup_module, "BACKUP_DIRECTORY", tmp_path)
    return factory


shared_client = TestClient(main_module.app)


@pytest.fixture()
def app_db(tmp_path, monkeypatch):
    factory = make_app_db(tmp_path, monkeypatch)
    yield factory
    main_module.app.dependency_overrides.pop(get_db, None)


def auth_headers(token: str, epoch: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {token}"}
    if epoch is not None:
        from app.realtime import DATA_EPOCH_HEADER
        h[DATA_EPOCH_HEADER] = epoch
    return h


def seed_user(factory, username: str, role: str, password: str = "Pass-123456", display_name: str = "", must_change: bool = False) -> tuple[int, str]:
    with factory() as s:
        u = User(username=username, password_hash=hash_password(password), display_name=display_name or username, role=role, active=True, must_change_password=must_change)
        s.add(u); s.commit(); s.refresh(u)
        tok = create_access_token(u.id, u.username, u.role, u.display_name, token_version=int(u.token_version or 0))
        return int(u.id), tok


def make_part(db: Session, sku: str = "X", stock: float = 0, cost: float = 0, name: str | None = None, supply_mode: str = "STOCK") -> InventoryItem:
    p = InventoryItem(sku=sku, name=name or sku, kind="PART", stock_qty=stock, cost_price=cost, supply_mode=supply_mode)
    db.add(p); db.flush()
    return p


def make_product(db: Session, sku: str = "P01", stock: int = 0, cost: float = 0, price: float = 10, daily_capacity: int = 100, mold_count: int = 1, ext: bool = False, ext_name: str = "", lead_days: int = 0) -> InventoryItem:
    p = InventoryItem(
        sku=sku, name=sku, kind="PRODUCT", stock_qty=stock, cost_price=cost, sale_price=price,
        daily_capacity=daily_capacity, mold_count=mold_count, requires_external_processing=ext,
        external_process_name=ext_name, default_external_lead_days=lead_days,
    )
    db.add(p); db.flush()
    return p


def make_bom(db: Session, product: InventoryItem, components: list[tuple[InventoryItem, float]]) -> None:
    db.add_all([ProductBomItem(product_id=product.id, part_id=part.id, quantity=qty) for part, qty in components])
    db.flush()


def make_order(db: Session, order_no: str, lines: list[tuple[InventoryItem, int]], customer_name: str = "客户甲", order_date: date = date(2026, 8, 22), required_date: date | None = None, days_until_due: int = 3, status: str = "CONFIRMED") -> SalesOrder:
    rd = required_date or (order_date + timedelta(days=days_until_due))
    tot = sum(qty * float(prod.sale_price or 10) for prod, qty in lines)
    o = SalesOrder(order_no=order_no, customer_name=customer_name, status=status, order_date=order_date, required_date=rd, total_amount=tot)
    o.items = [SalesOrderItem(product_id=prod.id, quantity=qty, reference_price=float(prod.sale_price or 10), unit_price=float(prod.sale_price or 10), line_total=qty * float(prod.sale_price or 10)) for prod, qty in lines]
    db.add(o); db.flush()
    return o
