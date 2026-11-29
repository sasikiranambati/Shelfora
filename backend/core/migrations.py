"""Programmatic Alembic migration runner for controlled production startup."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parent.parent


def run_alembic_upgrade_head(database_url: Optional[str] = None) -> None:
    """Run ``alembic upgrade head`` safely without ConfigParser ``%`` interpolation issues."""
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    if database_url:
        # Pass via attributes so URL-encoded '%' characters in passwords never trip ConfigParser.
        cfg.attributes["database_url"] = database_url
    command.upgrade(cfg, "head")
