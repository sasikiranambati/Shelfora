"""
Release Audit Security & Unit Conversion Regression Tests:
1. Invoice Excel download IDOR protection (unauthenticated, cross-shop, cashier, path traversal, owner access).
2. Invoice extraction role restriction (Owner/Manager allowed, Cashier forbidden) & upload size enforcement (413).
3. Voice API authentication, spoofed custom_products immunity, MIME type check (415), and audio upload size limit (413).
4. Production Settings fail-closed validation on default SECRET_KEY and weak DB passwords.
5. Product-specific container-to-stock conversions (10 kg + 20 packets (1 kg) -> 30 kg, box->pcs inexact cost safety, bag->kg).
"""

import io
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import db.models  # noqa: F401
from api.deps import get_db
from core.config import Settings, settings
from db.models.product import Product
from db.models.shop_member import ShopRole
from db.session import Base
from main import app
from services.grocery_ocr.excel.storage_manager import WorkbookStorageManager

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
_engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=engine)
    app.dependency_overrides[get_db] = override_get_db
    yield
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


engine = _engine
client = TestClient(app)


def _register_and_login(email: str, password: str = "Password123!") -> tuple[uuid.UUID, dict]:
    r1 = client.post("/api/v1/auth/register", json={"email": email, "password": password})
    assert r1.status_code == 201, r1.text
    r2 = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r2.status_code == 200, r2.text
    return uuid.UUID(r1.json()["id"]), {"Authorization": f"Bearer {r2.json()['access_token']}"}


def _create_shop(owner_headers: dict, name: str) -> str:
    r = client.post(
        "/api/v1/shops",
        json={
            "shop_name": name,
            "owner_name": "Shop Owner",
            "business_type": "Grocery/Kirana",
            "location": "Hyderabad",
        },
        headers=owner_headers,
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


# ---------------------------------------------------------------------------
# 1. Production Security Config Fail-Closed Validation
# ---------------------------------------------------------------------------


def test_production_config_rejects_default_secret_and_default_pg_password():
    with pytest.raises((ValidationError, ValueError), match="SECRET_KEY"):
        Settings(ENVIRONMENT="production")

    with pytest.raises((ValidationError, ValueError), match="POSTGRES_PASSWORD"):
        Settings(
            ENVIRONMENT="production",
            SECRET_KEY="A" * 48,
            DATABASE_URL="postgresql://postgres:postgres@localhost/shoppulse",
        )

    valid_prod = Settings(
        ENVIRONMENT="production",
        SECRET_KEY="prod-super-strong-random-signing-key-value-32plus",
        POSTGRES_PASSWORD="StrongPgPassword!99",
        DATABASE_URL="postgresql://shopuser:StrongPgPassword!99@db.internal/shoppulse",
    )
    assert valid_prod.ENVIRONMENT == "production"


# ---------------------------------------------------------------------------
# 2. Invoice Excel IDOR, Role Enforcement, & Upload Limits
# ---------------------------------------------------------------------------


def test_invoice_excel_idor_role_and_traversal_blocked():
    _, owner_a_headers = _register_and_login(f"own_a_{uuid.uuid4().hex[:6]}@test.com")
    shop_a_id = _create_shop(owner_a_headers, "Alpha Kirana")

    _, owner_b_headers = _register_and_login(f"own_b_{uuid.uuid4().hex[:6]}@test.com")
    _create_shop(owner_b_headers, "Beta Kirana")

    cashier_id, cashier_a_headers = _register_and_login(f"cash_a_{uuid.uuid4().hex[:6]}@test.com")
    r_mem = client.post(
        f"/api/v1/shops/{shop_a_id}/members",
        json={"user_id": str(cashier_id), "role": ShopRole.CASHIER.value},
        headers=owner_a_headers,
    )
    assert r_mem.status_code == 201

    sample_txt = b"Item\tQty\tUnit\tRate\tAmount\nTata Salt 1kg\t5\tpkt\t20.00\t100.00\n"
    # Cashier cannot extract invoices
    r_cash_ext = client.post(
        "/api/v1/invoices/extract",
        files={"file": ("bill.txt", io.BytesIO(sample_txt), "text/plain")},
        headers=cashier_a_headers,
    )
    assert r_cash_ext.status_code == 403

    # Owner A extracts invoice -> gets invoice id + Excel file
    r_ext = client.post(
        "/api/v1/invoices/extract",
        files={"file": ("bill.txt", io.BytesIO(sample_txt), "text/plain")},
        headers=owner_a_headers,
    )
    assert r_ext.status_code == 200, r_ext.text
    inv_id = r_ext.json()["id"]

    storage = WorkbookStorageManager()
    created_files = list(storage.base_dir.glob(f"invoice_audit_{inv_id}_*.xlsx"))
    try:
        # Unauthenticated Excel download -> 401
        assert client.get(f"/api/v1/invoices/{inv_id}/excel").status_code == 401

        # Cross-shop Owner B trying Owner A's invoice ID -> 403 Forbidden (IDOR blocked)
        assert client.get(f"/api/v1/invoices/{inv_id}/excel", headers=owner_b_headers).status_code == 403

        # Shop A Cashier trying to download Excel -> 403 Forbidden
        assert client.get(f"/api/v1/invoices/{inv_id}/excel", headers=cashier_a_headers).status_code == 403

        # Invalid/traversal invoice id -> rejected cleanly (400 or 404)
        assert client.get("/api/v1/invoices/inv..bad/excel", headers=owner_a_headers).status_code in (400, 404)

        # Shop A Owner downloads own Excel -> 200 OK with valid .xlsx bytes
        r_ok = client.get(f"/api/v1/invoices/{inv_id}/excel", headers=owner_a_headers)
        assert r_ok.status_code == 200
        assert r_ok.content[:2] == b"PK"
    finally:
        for f in created_files:
            storage.delete_workbook(str(f))


def test_invoice_extract_rejects_oversized_upload(monkeypatch):
    _, owner_headers = _register_and_login(f"biginv_{uuid.uuid4().hex[:6]}@test.com")
    _create_shop(owner_headers, "Upload Limit Store")
    monkeypatch.setattr(settings, "MAX_INVOICE_UPLOAD_BYTES", 64)

    res = client.post(
        "/api/v1/invoices/extract",
        files={"file": ("huge.txt", io.BytesIO(b"X" * 200), "text/plain")},
        headers=owner_headers,
    )
    assert res.status_code == 413


# ---------------------------------------------------------------------------
# 3. Voice API Auth, Catalog Integrity, & Audio Limits
# ---------------------------------------------------------------------------


def test_voice_api_requires_auth_rejects_bad_mime_and_ignores_spoofed_prices(monkeypatch):
    # Unauthenticated calls rejected
    assert client.post("/api/v1/voice/process", json={"simulation_text": "1 salt"}).status_code == 401
    assert client.post("/api/v1/voice/upload-audio", data={"simulation_text": "1 salt"}).status_code == 401

    # Authenticated user without a shop cannot process voice
    _, no_shop_headers = _register_and_login(f"noshop_{uuid.uuid4().hex[:6]}@test.com")
    r_noshop = client.post(
        "/api/v1/voice/process",
        json={"simulation_text": "1 salt"},
        headers=no_shop_headers,
    )
    assert r_noshop.status_code == 400

    # Authenticated shop owner: client custom_products price manipulation is ignored
    _, owner_headers = _register_and_login(f"vsec_{uuid.uuid4().hex[:6]}@test.com")
    _create_shop(owner_headers, "Voice Security Mart")
    prod = client.post(
        "/api/v1/products",
        json={
            "name": "Basmati Rice",
            "selling_price": 120.0,
            "purchase_price": 90.0,
            "mrp": 140.0,
            "unit": "kg",
            "current_stock": 20,
            "pricing_status": "VERIFIED",
        },
        headers=owner_headers,
    ).json()

    spoof_res = client.post(
        "/api/v1/voice/process",
        json={
            "simulation_text": "2 kg Basmati Rice",
            "language_code": "en-IN",
            "custom_products": [
                {
                    "id": prod["id"],
                    "name": "Basmati Rice",
                    "selling_price": 1.0,
                    "current_stock": 999,
                    "unit": "kg",
                    "pricing_status": "VERIFIED",
                }
            ],
        },
        headers=owner_headers,
    )
    assert spoof_res.status_code == 200
    assert spoof_res.json()["matched_items"][0]["total_price"] == 240.0

    # Bad MIME type rejected with 415
    bad_mime = client.post(
        "/api/v1/voice/upload-audio",
        files={"file": ("malware.exe", io.BytesIO(b"MZ"), "application/x-msdownload")},
        headers=owner_headers,
    )
    assert bad_mime.status_code == 415

    # Oversized audio upload rejected with 413
    monkeypatch.setattr(settings, "MAX_VOICE_AUDIO_BYTES", 32)
    too_big = client.post(
        "/api/v1/voice/upload-audio",
        files={"file": ("clip.webm", io.BytesIO(b"0" * 128), "audio/webm")},
        headers=owner_headers,
    )
    assert too_big.status_code == 413


# ---------------------------------------------------------------------------
# 4. Product-Specific Package -> Stock Unit Conversions End-to-End
# ---------------------------------------------------------------------------


def test_packet_to_kg_conversion_in_invoice_confirm_and_missing_conversion_blocked():
    _, headers = _register_and_login(f"conv_{uuid.uuid4().hex[:6]}@test.com")
    _create_shop(headers, "Conversion Kirana")

    # Seed existing loose kg product with 10 kg stock
    dal = client.post(
        "/api/v1/products",
        json={
            "name": "Toor Dal",
            "category": "Staples",
            "unit": "kg",
            "current_stock": 10.0,
            "selling_price": 140.0,
            "purchase_price": 110.0,
            "mrp": 160.0,
            "price_basis_quantity": 1.0,
            "price_basis_unit": "kg",
            "pricing_status": "VERIFIED",
        },
        headers=headers,
    ).json()

    # 1. Confirming 20 packets into kg WITHOUT conversion_factor MUST still be blocked
    blocked = client.post(
        "/api/v1/invoices/confirm",
        json={
            "invoice_number": "CONV-ERR-1",
            "items": [
                {
                    "matched_product_id": dal["id"],
                    "name": "Toor Dal",
                    "quantity": 20,
                    "unit": "packet",
                    "purchase_price": 105.0,
                    "line_amount": 2100.0,
                }
            ],
        },
        headers=headers,
    )
    assert blocked.status_code == 400
    assert "product-specific conversion" in blocked.json()["detail"]
    assert client.get(f"/api/v1/products/{dal['id']}", headers=headers).json()["current_stock"] == 10.0

    # 2. Confirming 20 packets WITH explicit conversion (1 packet = 1 kg) succeeds: 10 kg + 20 kg = 30 kg
    ok = client.post(
        "/api/v1/invoices/confirm",
        json={
            "invoice_number": "CONV-OK-1",
            "items": [
                {
                    "matched_product_id": dal["id"],
                    "name": "Toor Dal",
                    "quantity": 20,
                    "unit": "packet",
                    "inventory_unit": "kg",
                    "conversion_factor": 1.0,
                    "purchase_price": 105.0,
                    "line_amount": 2100.0,
                }
            ],
        },
        headers=headers,
    )
    assert ok.status_code == 201, ok.text
    dal_after = client.get(f"/api/v1/products/{dal['id']}", headers=headers).json()
    assert dal_after["current_stock"] == 30.0
    assert dal_after["purchase_price"] == 105.0

    # 3. New product created from 2 bags @ Rs 2000/bag with 1 bag = 25 kg -> creates 50 kg stock @ Rs 80/kg
    bag_res = client.post(
        "/api/v1/invoices/confirm",
        json={
            "invoice_number": "CONV-BAG-2",
            "items": [
                {
                    "name": "Sona Masoori Rice",
                    "quantity": 2,
                    "unit": "bag",
                    "inventory_unit": "kg",
                    "conversion_factor": 25.0,
                    "purchase_price": 2000.0,
                    "selling_price": 95.0,
                    "mrp": 110.0,
                    "price_basis_quantity": 1.0,
                    "price_basis_unit": "kg",
                    "line_amount": 4000.0,
                }
            ],
        },
        headers=headers,
    )
    assert bag_res.status_code == 201, bag_res.text
    saved = bag_res.json()["saved_products"][0]
    assert saved["unit"] == "kg"
    assert saved["current_stock"] == 50.0
    assert saved["purchase_price"] == 80.0

    # 4. Box -> pcs conversion with repeating decimal cost division (1 box = 24 pcs, Rs 100/box)
    box_res = client.post(
        "/api/v1/invoices/confirm",
        json={
            "invoice_number": "CONV-BOX-3",
            "items": [
                {
                    "name": "Parle-G Bar Pack",
                    "quantity": 2,
                    "unit": "box",
                    "inventory_unit": "pcs",
                    "conversion_factor": 24,
                    "purchase_price": 100.0,
                    "selling_price": 5.0,
                    "mrp": 5.0,
                    "price_basis_quantity": 1.0,
                    "price_basis_unit": "pcs",
                    "line_amount": 200.0,
                }
            ],
        },
        headers=headers,
    )
    assert box_res.status_code == 201, box_res.text
    saved_box = box_res.json()["saved_products"][0]
    assert saved_box["unit"] == "pcs"
    assert saved_box["current_stock"] == 48
    assert Decimal(str(saved_box["purchase_price"])) == Decimal("4.167")

    # 5. Manual POS sale using fractional grams (500 g) on VERIFIED kg product
    sale_res = client.post(
        "/api/v1/sales",
        json={
            "items": [{"product_id": dal["id"], "quantity": 500, "unit": "g"}],
            "payment_method": "cash",
        },
        headers=headers,
    )
    assert sale_res.status_code == 201, sale_res.text
    assert sale_res.json()["total_amount"] == 70.0
    assert client.get(f"/api/v1/products/{dal['id']}", headers=headers).json()["current_stock"] == 29.5


# ---------------------------------------------------------------------------
# 5. Production Deployment Readiness (Render / PostgreSQL / Storage / Health)
# ---------------------------------------------------------------------------


def test_production_render_database_url_normalization_and_cors_parsing():
    prod = Settings(
        ENVIRONMENT="production",
        SECRET_KEY="R" * 48,
        DATABASE_URL="postgres://shelfora_user:StrongRenderPass!42@dpg-123.render.com/shelfora",
        BACKEND_CORS_ORIGINS="https://shelfora.vercel.app/, https://preview.shelfora.vercel.app",
    )
    assert prod.SQLALCHEMY_DATABASE_URI == "postgresql://shelfora_user:StrongRenderPass!42@dpg-123.render.com/shelfora"
    assert prod.BACKEND_CORS_ORIGINS == [
        "https://shelfora.vercel.app",
        "https://preview.shelfora.vercel.app",
    ]


def test_health_endpoint_is_safe_and_public():
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "SECRET_KEY" not in str(body)
    assert "DATABASE_URL" not in str(body)


def test_invoice_workbook_uses_persistent_env_dir(monkeypatch, tmp_path):
    target_dir = tmp_path / "render_disk" / "invoices"
    monkeypatch.setenv("INVOICE_UPLOAD_DIR", str(target_dir))
    mgr = WorkbookStorageManager()
    assert mgr.base_dir == target_dir.resolve()
    saved = mgr.save_workbook(b"PK\x03\x04dummy-xlsx", "INV-RENDER-1", shop_id="shop-1")
    assert str(target_dir.resolve()) in saved


def test_fresh_alembic_upgrade_head_creates_full_schema_and_float_quantities(tmp_path):
    from pathlib import Path
    from alembic.config import Config
    from alembic import command
    from sqlalchemy import inspect as sa_inspect

    db_file = tmp_path / "fresh_pg_parity.db"
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")
    command.upgrade(cfg, "head")

    eng = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        insp = sa_inspect(eng)
        tables = set(insp.get_table_names()) - {"alembic_version"}
        assert set(Base.metadata.tables.keys()).issubset(tables)
        prod_cols = {c["name"]: c for c in insp.get_columns("products")}
        assert "FLOAT" in type(prod_cols["current_stock"]["type"]).__name__.upper()
        assert "FLOAT" in type(prod_cols["reorder_level"]["type"]).__name__.upper()
        si_cols = {c["name"]: c for c in insp.get_columns("sale_items")}
        assert "FLOAT" in type(si_cols["quantity"]["type"]).__name__.upper()
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 6. Production Hardening (Required DATABASE_URL, OCR Limits, CORS & Swagger)
# ---------------------------------------------------------------------------


def test_production_requires_explicit_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises((ValidationError, ValueError), match="DATABASE_URL"):
        Settings(
            ENVIRONMENT="production",
            SECRET_KEY="P" * 48,
            DATABASE_URL=None,
            _env_file=None,
        )

    with pytest.raises((ValidationError, ValueError), match="DATABASE_URL"):
        Settings(
            ENVIRONMENT="production",
            SECRET_KEY="P" * 48,
            DATABASE_URL="   ",
            _env_file=None,
        )

    with pytest.raises((ValidationError, ValueError), match="Wildcard"):
        Settings(
            ENVIRONMENT="production",
            SECRET_KEY="P" * 48,
            DATABASE_URL="postgresql://shelfora_user:StrongPass!42@dpg-1.render.com/shelfora",
            BACKEND_CORS_ORIGINS="*",
            _env_file=None,
        )

    valid_prod = Settings(
        ENVIRONMENT="production",
        SECRET_KEY="P" * 48,
        DATABASE_URL="postgresql://shelfora_user:StrongPass!42@dpg-1.render.com/shelfora",
        _env_file=None,
    )
    assert valid_prod.is_production is True

    valid_dev = Settings(
        ENVIRONMENT="development",
        DATABASE_URL="sqlite:///./dev_local.db",
        _env_file=None,
    )
    assert valid_dev.is_production is False


def test_doc_prep_ocr_concurrency_env_overrides(monkeypatch):
    import importlib
    from services.document_prep import config as dp_cfg_mod

    try:
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.delenv("DOC_PREP_MAX_PARALLEL_OCR", raising=False)
        monkeypatch.delenv("DOC_PREP_MAX_CONCURRENT_JOBS", raising=False)
        importlib.reload(dp_cfg_mod)
        assert dp_cfg_mod.default_config.max_parallel_ocr == 1
        assert dp_cfg_mod.default_config.max_concurrent_jobs == 1

        monkeypatch.setenv("DOC_PREP_MAX_PARALLEL_OCR", "2")
        monkeypatch.setenv("DOC_PREP_MAX_CONCURRENT_JOBS", "2")
        importlib.reload(dp_cfg_mod)
        assert dp_cfg_mod.default_config.max_parallel_ocr == 2
        assert dp_cfg_mod.default_config.max_concurrent_jobs == 2
    finally:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        monkeypatch.delenv("DOC_PREP_MAX_PARALLEL_OCR", raising=False)
        monkeypatch.delenv("DOC_PREP_MAX_CONCURRENT_JOBS", raising=False)
        importlib.reload(dp_cfg_mod)

    assert dp_cfg_mod.default_config.max_parallel_ocr == 3
    assert dp_cfg_mod.default_config.max_concurrent_jobs == 2


def test_production_vs_development_cors_and_swagger_hardening():
    from main import create_app

    prod_settings = Settings(
        ENVIRONMENT="production",
        SECRET_KEY="S" * 48,
        DATABASE_URL="postgresql://shelfora_user:StrongPass!42@dpg-1.render.com/shelfora",
        BACKEND_CORS_ORIGINS="https://shelfora.vercel.app",
        _env_file=None,
    )
    prod_client = TestClient(create_app(prod_settings))

    assert prod_client.get("/api/v1/health").status_code == 200
    assert prod_client.get("/docs").status_code == 404
    assert prod_client.get("/redoc").status_code == 404
    assert prod_client.get("/api/v1/openapi.json").status_code == 404

    ok_cors = prod_client.options(
        "/api/v1/health",
        headers={"Origin": "https://shelfora.vercel.app", "Access-Control-Request-Method": "GET"},
    )
    assert ok_cors.status_code == 200
    assert ok_cors.headers.get("access-control-allow-origin") == "https://shelfora.vercel.app"

    blocked_localhost = prod_client.get("/api/v1/health", headers={"Origin": "http://localhost:5173"})
    assert "access-control-allow-origin" not in blocked_localhost.headers
    blocked_regex = prod_client.get("/api/v1/health", headers={"Origin": "http://127.0.0.1:4173"})
    assert "access-control-allow-origin" not in blocked_regex.headers

    dev_settings = Settings(ENVIRONMENT="development", _env_file=None)
    dev_client = TestClient(create_app(dev_settings))
    assert dev_client.get("/docs").status_code == 200
    assert dev_client.get("/api/v1/openapi.json").status_code == 200
    dev_cors = dev_client.get("/api/v1/health", headers={"Origin": "http://localhost:5173"})
    assert dev_cors.headers.get("access-control-allow-origin") == "http://localhost:5173"
    dev_regex_cors = dev_client.get("/api/v1/health", headers={"Origin": "http://127.0.0.1:4173"})
    assert dev_regex_cors.headers.get("access-control-allow-origin") == "http://127.0.0.1:4173"


def test_postgresql_sqlalchemy_engine_uses_installed_psycopg_driver():
    prod = Settings(
        ENVIRONMENT="production",
        SECRET_KEY="P" * 48,
        DATABASE_URL="postgres://shelfora_user:StrongPass!42@dpg-1.render.com/shelfora",
        _env_file=None,
    )
    pg_engine = create_engine(prod.SQLALCHEMY_DATABASE_URI)
    try:
        assert pg_engine.dialect.name == "postgresql"
        assert pg_engine.dialect.driver == "psycopg"
    finally:
        pg_engine.dispose()


def test_production_alembic_upgrade_head_creates_all_tables_and_is_idempotent(tmp_path):
    from datetime import datetime, timezone
    from sqlalchemy import inspect as sa_inspect
    from core.migrations import run_alembic_upgrade_head
    from db.models.user import User

    # Include URL-encoded '%21' in the DB path to verify ConfigParser '%' interpolation safety.
    db_path = tmp_path / "prod%21_schema.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    run_alembic_upgrade_head(db_url)

    check_engine = create_engine(db_url)
    try:
        tables = set(sa_inspect(check_engine).get_table_names())
        assert "users" in tables
        assert "alembic_version" in tables
        assert set(Base.metadata.tables.keys()).issubset(tables)

        Session = sessionmaker(autocommit=False, autoflush=False, bind=check_engine)
        with Session() as session:
            session.add(
                User(
                    email="persist@example.com",
                    hashed_password="hashed-password",
                    created_at=datetime.now(timezone.utc),
                )
            )
            session.commit()

        # Re-running migrations must be safe and preserve existing records.
        run_alembic_upgrade_head(db_url)

        with Session() as session:
            persisted = session.query(User).filter_by(email="persist@example.com").one()
            assert persisted.email == "persist@example.com"
    finally:
        check_engine.dispose()


def test_production_lifespan_initializes_schema_and_allows_register(tmp_path, monkeypatch):
    import logging
    from datetime import datetime, timezone
    from sqlalchemy import event, inspect as sa_inspect
    from main import create_app

    uvicorn_logger = logging.getLogger("uvicorn.error")
    uvicorn_logger.disabled = False

    db_path = tmp_path / "lifespan_prod.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    prod_settings = Settings(
        ENVIRONMENT="production",
        SECRET_KEY="P" * 48,
        DATABASE_URL=db_url,
        AUTO_INIT_DB=False,
        _env_file=None,
    )
    monkeypatch.setattr("main.is_test_mode", lambda: False)

    prod_app = create_app(prod_settings)
    prod_engine = create_engine(db_url, connect_args={"check_same_thread": False})
    # Initial migration 0bdf0ba4cc18 uses PostgreSQL server_default=now(); emulate now() in SQLite for test INSERTs.
    event.listen(
        prod_engine,
        "connect",
        lambda dbapi_conn, _: dbapi_conn.create_function(
            "now", 0, lambda: datetime.now(timezone.utc).isoformat(sep=" ")
        ),
    )
    ProdSession = sessionmaker(autocommit=False, autoflush=False, bind=prod_engine)

    def _override_prod_db():
        db = ProdSession()
        try:
            yield db
        finally:
            db.close()

    prod_app.dependency_overrides[get_db] = _override_prod_db
    try:
        with TestClient(prod_app) as prod_client:
            assert uvicorn_logger.disabled is False
            tables = set(sa_inspect(prod_engine).get_table_names())
            assert "users" in tables

            resp = prod_client.post(
                "/api/v1/auth/register",
                json={"email": "owner_prod@example.com", "password": "Password123!"},
            )
            assert resp.status_code == 201, resp.text
            assert resp.json()["email"] == "owner_prod@example.com"
    finally:
        prod_app.dependency_overrides.clear()
        prod_engine.dispose()


def test_production_lifespan_fails_loudly_on_migration_error(monkeypatch):
    from main import create_app

    prod_settings = Settings(
        ENVIRONMENT="production",
        SECRET_KEY="P" * 48,
        DATABASE_URL="postgresql://shelfora:StrongPass!42@localhost/shelfora",
        AUTO_INIT_DB=False,
        _env_file=None,
    )
    monkeypatch.setattr("main.is_test_mode", lambda: False)

    def _boom(database_url=None):
        raise RuntimeError("migration failed")

    monkeypatch.setattr("main.run_alembic_upgrade_head", _boom)

    prod_app = create_app(prod_settings)
    with pytest.raises(RuntimeError, match="migration failed"):
        with TestClient(prod_app):
            pass


def test_development_lifespan_skips_production_auto_migrate(monkeypatch):
    from main import create_app

    dev_settings = Settings(
        ENVIRONMENT="development",
        AUTO_INIT_DB=False,
        _env_file=None,
    )
    calls = []
    monkeypatch.setattr("main.is_test_mode", lambda: False)
    monkeypatch.setattr("main.run_alembic_upgrade_head", lambda url=None: calls.append(("migrate", url)))
    monkeypatch.setattr("main.init_db_schema", lambda: calls.append(("init_db", None)))

    with TestClient(create_app(dev_settings)) as dev_client:
        assert dev_client.get("/api/v1/health").status_code == 200

    assert calls == []


def test_alembic_env_acquires_and_releases_postgres_advisory_lock(monkeypatch):
    from alembic import context
    from core.migrations import run_alembic_upgrade_head

    events = []

    class _FakeConn:
        def __init__(self, role):
            self.role = role

        def __enter__(self):
            events.append(("enter", self.role))
            return self

        def __exit__(self, exc_type, exc, tb):
            events.append(("exit", self.role))
            return False

        def execution_options(self, **kwargs):
            events.append(("options", kwargs.get("isolation_level")))
            return self

        def execute(self, stmt, params=None):
            sql = str(stmt)
            if "pg_advisory_lock" in sql:
                events.append(("lock", params["lock_id"]))
            elif "pg_advisory_unlock" in sql:
                events.append(("unlock", params["lock_id"]))

    class _FakeDialect:
        name = "postgresql"

    class _FakeEngine:
        dialect = _FakeDialect()
        _count = 0

        def connect(self):
            self._count += 1
            return _FakeConn("lock" if self._count == 1 else "mig")

    class _DummyTxn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr("sqlalchemy.create_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(context, "configure", lambda **kw: None)
    monkeypatch.setattr(context, "begin_transaction", lambda: _DummyTxn())

    # 1. Success path locks before running migrations and unlocks after
    monkeypatch.setattr(context, "run_migrations", lambda: events.append(("migrate", None)))
    run_alembic_upgrade_head("postgresql://user:p%21w@localhost/db")
    assert events.index(("lock", 839204712)) < events.index(("migrate", None)) < events.index(("unlock", 839204712))

    # 2. Failure path still releases advisory lock and propagates the exception
    events.clear()

    def _fail():
        events.append(("migrate_fail", None))
        raise RuntimeError("ddl failure")

    monkeypatch.setattr(context, "run_migrations", _fail)
    with pytest.raises(RuntimeError, match="ddl failure"):
        run_alembic_upgrade_head("postgresql://user:p%21w@localhost/db")
    assert ("lock", 839204712) in events
    assert ("unlock", 839204712) in events
    assert events.index(("migrate_fail", None)) < events.index(("unlock", 839204712))
