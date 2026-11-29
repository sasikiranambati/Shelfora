import json
import logging
from pathlib import Path
from typing import Annotated, Any, List, Optional
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

logger = logging.getLogger(__name__)
BACKEND_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_DEV_SECRET = "09d25e094faa6ca2556c818166b7a9563b93f7099f6f0f4caa6cf63b88e8d3e7"


class Settings(BaseSettings):
    ENVIRONMENT: str = "development"  # "development", "test", "staging", "production"
    PROJECT_NAME: str = "Shelfora API"
    API_V1_STR: str = "/api/v1"
    PORT: int = 8000
    BACKEND_CORS_ORIGINS: Annotated[List[str], NoDecode] = ["http://localhost:5173", "http://localhost:3000"]

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: Any) -> List[str]:
        if isinstance(v, list):
            return [str(o).strip().rstrip("/") for o in v if str(o).strip()]
        if isinstance(v, str):
            raw = v.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                return [str(o).strip().rstrip("/") for o in parsed if str(o).strip()]
            return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
        return v
    MAX_INVOICE_UPLOAD_BYTES: int = 25 * 1024 * 1024  # 25 MB
    MAX_VOICE_AUDIO_BYTES: int = 10 * 1024 * 1024  # 10 MB

    # Voice-to-Bill Settings
    VOICE_MODE: str = "mock"  # "mock" or "sarvam"
    SARVAM_API_KEY: Optional[str] = None

    # OpenMRP Settings (Material Requirements Planning platform — not Maximum Retail Price)
    OPENMRP_API_KEY: Optional[str] = None
    OPENMRP_ACCOUNT_ID: Optional[str] = None
    OPENMRP_API_VERSION: str = "1.0.forge-preview.3"

    # External Maximum Retail Price (MRP) lookup used by the invoice scanner.
    # MRP_PROVIDER: "openmrp" (default; OpenMRP publishes no MRP, so lookups report
    # MRP_UNAVAILABLE), "custom_http" (any JSON API whose documented MRP field is set
    # in MRP_API_MRP_FIELD), or "none".
    MRP_PROVIDER: str = "openmrp"
    MRP_LOOKUP_ENABLED: bool = True
    MRP_LOOKUP_TIME_BUDGET_SECONDS: float = 12.0
    MRP_API_BASE_URL: Optional[str] = None
    MRP_API_KEY: Optional[str] = None
    MRP_API_AUTH_HEADER: str = "Authorization"
    MRP_API_AUTH_SCHEME: str = "Bearer"
    MRP_API_BARCODE_PATH: Optional[str] = None
    MRP_API_SEARCH_PATH: Optional[str] = None
    MRP_API_SEARCH_PARAM: str = "q"
    MRP_API_RESULTS_FIELD: Optional[str] = None
    MRP_API_MRP_FIELD: Optional[str] = None
    MRP_API_NAME_FIELD: str = "name"
    MRP_API_BRAND_FIELD: str = "brand"
    MRP_API_BARCODE_FIELD: str = "barcode"
    MRP_API_TIMEOUT_SECONDS: float = 5.0

    POSTGRES_SERVER: str = "localhost"
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "postgres"
    POSTGRES_DB: str = "shoppulse"

    # JWT Settings
    SECRET_KEY: str = _DEFAULT_DEV_SECRET
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8  # 8 days
    
    DATABASE_URL: Optional[str] = None
    AUTO_INIT_DB: bool = False

    @property
    def is_production(self) -> bool:
        return (self.ENVIRONMENT or "development").strip().lower() == "production"

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        env = (self.ENVIRONMENT or "development").strip().lower()
        if env in ("production", "staging"):
            if not self.SECRET_KEY or self.SECRET_KEY == _DEFAULT_DEV_SECRET or len(self.SECRET_KEY.strip()) < 32:
                raise ValueError(
                    "SECURITY ERROR: SECRET_KEY must be explicitly overridden with a strong 32+ character value in production/staging."
                )
            if env == "production" and (not self.DATABASE_URL or not self.DATABASE_URL.strip()):
                raise ValueError(
                    "CONFIGURATION ERROR: DATABASE_URL must be explicitly configured when ENVIRONMENT=production. "
                    "SQLite fallback is disabled in production."
                )
            if any(o == "*" for o in (self.BACKEND_CORS_ORIGINS or [])):
                raise ValueError(
                    "SECURITY ERROR: Wildcard '*' is not allowed in BACKEND_CORS_ORIGINS in production/staging."
                )
            if self.DATABASE_URL and "postgres" in self.DATABASE_URL.lower():
                try:
                    parsed_pw = make_url(self.SQLALCHEMY_DATABASE_URI).password
                except Exception:
                    parsed_pw = None
                effective_pw = parsed_pw if parsed_pw is not None else self.POSTGRES_PASSWORD
                if not effective_pw or effective_pw == "postgres":
                    raise ValueError(
                        "SECURITY ERROR: POSTGRES_PASSWORD cannot remain default 'postgres' in production/staging."
                    )
        elif self.SECRET_KEY == _DEFAULT_DEV_SECRET:
            logger.warning("Using development fallback SECRET_KEY; override SECRET_KEY via environment before production deployment.")
        return self

    @property
    def SQLALCHEMY_DATABASE_URI(self) -> str:
        if self.DATABASE_URL:
            db_url = self.DATABASE_URL.strip()
            # Render / Heroku style postgres:// URLs must be normalized for SQLAlchemy 2.x
            if db_url.startswith("postgres://"):
                db_url = "postgresql://" + db_url[len("postgres://"):]
            # If relative sqlite path like sqlite:///./shoppulse.db, resolve against backend dir
            if db_url.startswith("sqlite:///./") or db_url.startswith("sqlite:///.\\"):
                rel_path = db_url.replace("sqlite:///.", "", 1).lstrip("/\\")
                abs_db_path = (BACKEND_DIR / rel_path).resolve().as_posix()
                return f"sqlite:///{abs_db_path}"
            return db_url
        
        # Default to local sqlite database in backend directory for zero-config startup
        default_db = (BACKEND_DIR / "shoppulse.db").resolve().as_posix()
        return f"sqlite:///{default_db}"

    model_config = SettingsConfigDict(
        env_file=[str(BACKEND_DIR / ".env"), ".env"],
        case_sensitive=True,
        extra="ignore"
    )


settings = Settings()

