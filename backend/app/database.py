import os
from pathlib import Path
from urllib.parse import quote_plus

from alembic import command
from alembic.config import Config
from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")
DEFAULT_MYSQL_PASSWORD = "LiteErp@2026!"


def _enabled(name: str) -> bool:
    return os.getenv(name, "0").strip().lower() in {"1", "true", "yes"}


def _is_loopback(host: str | None) -> bool:
    return (host or "").strip().lower() in {"127.0.0.1", "localhost", "::1"}


def resolve_database_url() -> str:
    production = os.getenv("ERP_ENV", "dev").strip().lower() in {"production", "prod"}
    bundled = _enabled("ERP_BUNDLED_LOCAL_MYSQL")
    configured = os.getenv("ERP_DATABASE_URL")
    if configured:
        parsed = make_url(configured)
        if production:
            if not parsed.password:
                raise RuntimeError("生产环境 ERP_DATABASE_URL 必须包含数据库密码")
            if parsed.password == DEFAULT_MYSQL_PASSWORD and not (bundled and _is_loopback(parsed.host)):
                raise RuntimeError("生产环境 ERP_DATABASE_URL 不能使用公开默认数据库密码")
        return configured

    host, port, db = os.getenv("ERP_MYSQL_HOST", "127.0.0.1"), os.getenv("ERP_MYSQL_PORT", "3306"), os.getenv("ERP_MYSQL_DATABASE", "lite_erp")
    user, pwd_raw = quote_plus(os.getenv("ERP_MYSQL_USER", "lite_erp")), os.getenv("ERP_MYSQL_PASSWORD")
    if production:
        if not pwd_raw:
            raise RuntimeError("生产环境必须显式设置 ERP_MYSQL_PASSWORD")
        if pwd_raw == DEFAULT_MYSQL_PASSWORD and not (bundled and _is_loopback(host)):
            raise RuntimeError("外部生产数据库不能使用公开默认数据库密码")
    return f"mysql+pymysql://{user}:{quote_plus(pwd_raw or DEFAULT_MYSQL_PASSWORD)}@{host}:{port}/{db}?charset=utf8mb4"


DATABASE_URL = resolve_database_url()
is_sqlite = DATABASE_URL.startswith("sqlite")
connect_args = {"check_same_thread": False} if is_sqlite else ({} if not _enabled("ERP_DB_SSL") else {"ssl": {"ca": __import__("certifi").where()}})
if _enabled("ERP_DB_POOL_NULL") and not is_sqlite:
    from sqlalchemy.pool import NullPool
    engine = create_engine(DATABASE_URL, connect_args=connect_args, future=True, poolclass=NullPool)
else:
    engine = create_engine(DATABASE_URL, connect_args=connect_args, future=True, pool_pre_ping=True, pool_recycle=1800)

if is_sqlite:
    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(conn, _rec):
        cur = conn.cursor(); cur.execute("PRAGMA foreign_keys=ON"); cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def run_migrations() -> None:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "backend" / "alembic"))
    cfg.attributes["connection"] = engine
    command.upgrade(cfg, "head")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
