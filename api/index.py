"""Vercel Python Function 入口：转发到 backend 的 FastAPI 应用。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.main import app  # noqa: E402,F401
