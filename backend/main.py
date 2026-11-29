import sys
from contextlib import asynccontextmanager
from pathlib import Path

# Ensure backend root directory is in sys.path for direct script execution
_backend_dir = Path(__file__).resolve().parent
if str(_backend_dir) not in sys.path:
    sys.path.insert(0, str(_backend_dir))

from typing import Optional
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from core.config import Settings, settings
from core.db_safety import is_test_mode
from core.migrations import run_alembic_upgrade_head
from api.main import api_router
from db.session import Base, engine
import db.models  # noqa

import logging
from sqlalchemy import inspect, text

logger = logging.getLogger(__name__)

# Additive, nullable columns applied in place to existing databases. Existing rows are
# preserved (new columns start as NULL); nothing is dropped or recreated.
INCREMENTAL_COLUMNS = {
    "products": {
        "mrp": "FLOAT",
        "mrp_source": "VARCHAR",
        "mrp_updated_at": "DATETIME",
    },
    "purchases": {
        "invoice_number": "VARCHAR",
        "invoice_date": "VARCHAR",
        "processing_status": "VARCHAR",
        "review_status": "VARCHAR",
    },
    "purchase_items": {
        "line_amount": "FLOAT",
        "mrp": "FLOAT",
        "mrp_source": "VARCHAR",
    },
}


def init_db_schema(bind=None):
    """Explicit database schema initialization for development and testing environments.

    If the database contains an 'alembic_version' table, schema evolution belongs
    exclusively to Alembic migrations, and automatic DDL generation is safely bypassed
    to prevent corrupting or modifying managed databases.
    """
    bind = bind or engine
    with bind.connect() as conn:
        inspector = inspect(conn)
        tables = set(inspector.get_table_names())
        # If database is managed by Alembic, schema evolution belongs exclusively to migrations.
        # Skipping Base.metadata.create_all and INCREMENTAL_COLUMNS prevents mutating managed schemas.
        if "alembic_version" in tables:
            logger.info("Database schema is managed by Alembic; skipping legacy INCREMENTAL_COLUMNS sync.")
            return

    # For unmigrated / fresh development databases:
    Base.metadata.create_all(bind=bind)

    with bind.connect() as conn:
        inspector = inspect(conn)
        tables = set(inspector.get_table_names())

        for table, columns in INCREMENTAL_COLUMNS.items():
            if table not in tables:
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name in existing:
                    continue
                try:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    conn.commit()
                    logger.info("Schema migration: added %s.%s", table, name)
                except Exception as exc:
                    conn.rollback()
                    logger.error("Schema migration failed for %s.%s: %s", table, name, exc)
                    raise

        # Ensure high-traffic query indexes exist for SQLite / PostgreSQL
        indexes_to_ensure = [
            ("ix_sale_items_sale_id", "sale_items", "sale_id"),
            ("ix_sale_items_product_id", "sale_items", "product_id"),
            ("ix_sales_shop_id_created_at", "sales", "shop_id, created_at"),
        ]
        for idx_name, table, cols in indexes_to_ensure:
            if table not in tables:
                continue
            try:
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table} ({cols})"))
                conn.commit()
            except Exception as exc:
                logger.debug("Index creation %s skipped: %s", idx_name, exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = getattr(app.state, "settings", None) or settings
    if cfg.is_production and not is_test_mode():
        logger.info("Production startup: ensuring database schema is at Alembic head.")
        run_alembic_upgrade_head(cfg.SQLALCHEMY_DATABASE_URI)
    elif cfg.AUTO_INIT_DB:
        logger.info("Controlled startup: initializing database schema via AUTO_INIT_DB=True")
        init_db_schema()
    yield


def create_app(app_settings: Optional[Settings] = None) -> FastAPI:
    cfg = app_settings or settings
    is_prod = cfg.is_production

    application = FastAPI(
        title=cfg.PROJECT_NAME,
        openapi_url=None if is_prod else f"{cfg.API_V1_STR}/openapi.json",
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        lifespan=lifespan,
    )
    application.state.settings = cfg

    # Set CORS enabled origins (explicit allowlist only in production)
    origins = [
        str(origin).strip().rstrip("/")
        for origin in (cfg.BACKEND_CORS_ORIGINS or [])
        if str(origin).strip() and str(origin).strip() != "*"
    ]
    if not is_prod:
        if "http://127.0.0.1:5173" not in origins:
            origins.append("http://127.0.0.1:5173")
        if "http://localhost:5173" not in origins:
            origins.append("http://localhost:5173")

    cors_kwargs = {
        "allow_origins": origins,
        "allow_credentials": True,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
    }
    if not is_prod:
        cors_kwargs["allow_origin_regex"] = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"

    application.add_middleware(CORSMiddleware, **cors_kwargs)
    application.include_router(api_router, prefix=cfg.API_V1_STR)

    @application.get("/")
    def root():
        # Shelfora API root health entry
        return {"message": "Welcome to Shelfora API"}

    return application


app = create_app()

if __name__ == "__main__":
    import uvicorn
    if "--init-db" in sys.argv:
        init_db_schema()
        print("Database schema initialization completed.")
        sys.exit(0)
    uvicorn.run("main:app", host="127.0.0.1", port=settings.PORT, reload=True, reload_dirs=[str(_backend_dir)])
