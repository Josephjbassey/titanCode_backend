"""
TitanCode Technologies — Core Configuration
=============================================
This module loads all application settings from environment variables
using Pydantic's BaseSettings. Values are read from a `.env` file at
the project root so that secrets are never hardcoded in source code.

Usage:
    from app.core.config import settings
    print(settings.PROJECT_NAME)
"""

from typing import Optional
from pydantic import EmailStr, model_validator, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Application-wide settings, automatically populated from environment
    variables or the `.env` file.

    Attributes:
        PROJECT_NAME:               Display name shown in Swagger UI.
        API_V1_STR:                 URL prefix for all v1 API routes.
        SECRET_KEY:                 Used to sign/verify JWT tokens — keep this private!
        ALGORITHM:                  JWT signing algorithm (default: HS256).
        ACCESS_TOKEN_EXPIRE_MINUTES: Lifespan of an access token in minutes.
        REFRESH_TOKEN_EXPIRE_DAYS:  Lifespan of a refresh token in days.
        BACKEND_CORS_ORIGINS:       List of allowed frontend origins for CORS.
        DATABASE_URL:               Async PostgreSQL connection string
                                    (e.g. postgresql+asyncpg://user:pass@host/db).
    """

    ENVIRONMENT: str = "development"

    PROJECT_NAME: str = "TitanCode Technologies Backend Service"

    # Admin Seeding
    FIRST_SUPERUSER: EmailStr = "admin@titancode.tech"
    FIRST_SUPERUSER_PASSWORD: Optional[str] = None
    AUTO_SEED_DEFAULT_ADMIN: bool = True

    API_V1_STR: str = "/api/v1"

    # ── Security ────────────────────────────────────────────────────────
    SECRET_KEY: str                          # Required — loaded from .env
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15    # Short-lived access tokens
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7       # Longer-lived refresh tokens

    # ── Frontend & CORS ────────────────────────────────────────────────
    FRONTEND_URL: str = "http://localhost:3000"
    # Stored as comma-separated or JSON array in .env
    BACKEND_CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173,http://localhost:8000,http://127.0.0.1:3000,http://127.0.0.1:5173"

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse CORS origins whether stored as a JSON array or comma-separated string."""
        raw = self.BACKEND_CORS_ORIGINS
        origins: list[str] = []
        if isinstance(raw, str):
            raw_str = raw.strip()
            if raw_str.startswith("[") and raw_str.endswith("]"):
                try:
                    import json
                    parsed = json.loads(raw_str)
                    if isinstance(parsed, list):
                        origins = [str(o).strip() for o in parsed if str(o).strip()]
                except Exception:
                    pass
            if not origins:
                origins = [origin.strip() for origin in raw_str.split(",") if origin.strip()]
        elif isinstance(raw, list):
            origins = [str(o).strip() for o in raw if str(o).strip()]

        # Ensure local development origins are always included in development
        if self.ENVIRONMENT == "development":
            defaults = [
                "http://localhost:5173",
                "http://localhost:3000",
                "http://localhost:8000",
                "http://127.0.0.1:5173",
                "http://127.0.0.1:3000",
                "http://127.0.0.1:8000",
                "http://localhost:4173",
            ]
            for d in defaults:
                if d not in origins:
                    origins.append(d)
        return origins

    # ── Database ────────────────────────────────────────────────────────
    DATABASE_URL: str                        # Required — loaded from .env
    REDIS_URL: str = "redis://redis:6379/0"  # Default for Docker

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def assemble_async_db_url(cls, v: str) -> str:
        """Ensure the connection string uses the asyncpg driver and clean parameters for asyncpg."""
        if isinstance(v, str):
            v = v.strip().strip("'\"")
            if v.startswith("postgres://"):
                v = v.replace("postgres://", "postgresql+asyncpg://", 1)
            elif v.startswith("postgresql://") and not v.startswith("postgresql+asyncpg://"):
                v = v.replace("postgresql://", "postgresql+asyncpg://", 1)
            
            # Normalize query parameters for asyncpg (asyncpg rejects sslmode and channel_binding)
            if "?" in v:
                base, query = v.split("?", 1)
                import urllib.parse
                params = urllib.parse.parse_qsl(query)
                clean_params = []
                has_ssl = False
                for k, val in params:
                    if k in ("sslmode", "ssl"):
                        clean_params.append(("ssl", val))
                        has_ssl = True
                    elif k == "channel_binding":
                        continue  # asyncpg does not support channel_binding
                    else:
                        clean_params.append((k, val))
                if not has_ssl and ("neon.tech" in base or "supabase" in base):
                    clean_params.append(("ssl", "require"))
                v = f"{base}?{urllib.parse.urlencode(clean_params)}"
        return v

    # ── AWS S3 / Object Storage (Optional) ─────────────────────────────
    AWS_ENDPOINT_URL_S3: Optional[str] = None
    AWS_ACCESS_KEY_ID: Optional[str] = None
    AWS_SECRET_ACCESS_KEY: Optional[str] = None
    S3_BUCKET: Optional[str] = None
    S3_REGION: str = "us-east-1"
    USE_S3: bool = False                     # Toggle between Local and S3

    # ── Email Configuration (SMTP) ──────────────────────────────────────
    SMTP_TLS: bool = True
    SMTP_PORT: Optional[int] = 587
    SMTP_HOST: Optional[str] = None
    SMTP_USER: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    EMAILS_FROM_EMAIL: Optional[str] = "info@titancode.tech"
    EMAILS_FROM_NAME: Optional[str] = "TitanCode Technologies"
    
    # ── Payment Gateways (Paystack Transfers, Flutterwave & Stripe) ─────
    PAYSTACK_SECRET_KEY: Optional[str] = None
    PAYSTACK_PUBLIC_KEY: Optional[str] = None
    FLUTTERWAVE_SECRET_KEY: Optional[str] = None
    FLUTTERWAVE_WEBHOOK_SECRET: Optional[str] = None
    STRIPE_SECRET_KEY: Optional[str] = None
    STRIPE_WEBHOOK_SECRET: Optional[str] = None

    # ── Didit KYC (Identity Verification) ───────────────────────────────
    DIDIT_CLIENT_ID: Optional[str] = None
    DIDIT_CLIENT_SECRET: Optional[str] = None
    DIDIT_WEBHOOK_SECRET: Optional[str] = None

    # ── Google OAuth ────────────────────────────────────────────────────
    GOOGLE_CLIENT_ID: Optional[str] = None

    # ── Observability ─────────────────────────────────────────────────────
    SENTRY_DSN: Optional[str] = None
    SENTRY_TRACES_SAMPLE_RATE: float = 0.0

    # ── Miscellaneous ───────────────────────────────────────────────────
    VERSION: str = "1.0.0"
    RATE_LIMIT_ENABLED: bool = True
    # Start a Celery worker in start.sh / use Redis as a live broker.
    # Default false: request-path tasks run in-process and Redis is not polled.
    START_CELERY_WORKER: bool = False
    STORAGE_TYPE: str = "local"
    UPLOAD_DIR: str = "uploads"
    MAX_UPLOAD_SIZE_MB: int = 10
    
    # ── External Integrations (HubSpot CRM, Slack, Support) ─────────────
    HUBSPOT_ACCESS_TOKEN: Optional[str] = None
    SLACK_WEBHOOK_URL: Optional[str] = None
    GITHUB_ISSUES_URL: str = "https://github.com/titancode/titancode/issues"
    SLACK_IT_CHANNEL: str = "https://slack.com/app_redirect?channel=it-support"
    CALENDLY_URL: Optional[str] = None

    # Tell Pydantic to read variables from the .env file
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @property
    def is_dev_environment(self) -> bool:
        """Return True for local/dev/test/staging environments where bootstrap defaults are allowed."""
        return self.ENVIRONMENT.lower() in {"dev", "development", "local", "test", "testing", "staging"}

    @model_validator(mode="after")
    def validate_secure_bootstrap_defaults(self):
        """Fail fast when insecure bootstrap defaults are used outside dev/test."""
        if self.AUTO_SEED_DEFAULT_ADMIN and not self.FIRST_SUPERUSER_PASSWORD:
            raise ValueError("FIRST_SUPERUSER_PASSWORD is required when AUTO_SEED_DEFAULT_ADMIN=true")

        default_bootstrap_password = "TitanCodeAdmin123!"
        if (
            not self.is_dev_environment
            and self.AUTO_SEED_DEFAULT_ADMIN
            and self.FIRST_SUPERUSER_PASSWORD == default_bootstrap_password
        ):
            raise ValueError("Default bootstrap password is not allowed outside development/test environments")

        return self


# Singleton instance — import this throughout the app
settings = Settings()
