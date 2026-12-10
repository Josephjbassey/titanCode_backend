"""
TitanCode Technologies — Application Entry Point
==================================================
This is the main FastAPI application file. It:

1. Creates the FastAPI app instance with the project title for Swagger UI.
2. Configures CORS, rate limiting, and request logging middleware.
3. Registers all API routers.
4. Runs startup logic via the `lifespan` context manager:
   - Initializes structured JSON logging.
   - Optionally seeds the default CEO admin account.
5. Provides a health check endpoint at GET /.

To run locally:
    uvicorn main:app --reload

To run with Docker:
    docker-compose up -d --build
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.future import select
from sqlalchemy import text
from redis.asyncio import Redis

from app.core.config import settings
from app.core import security
from app.core.tasks import drain_background_tasks
from app.core.logging_config import setup_logging
from app.core.rate_limiter import limiter, rate_limit_exceeded_handler
from app.core.middleware import RequestLoggingMiddleware, SecurityHeadersMiddleware
from app.core.observability import init_sentry
from app.db.database import engine, AsyncSessionLocal
from app.db.models import User, IntegrationConfig
from app.core.domain_enums import UserRole, ApprovalStatus
from app.api.v1.endpoints import auth, users, departments, applications, projects, tasks, wallets, notifications, files, meetings, products, revenue, financials, webhooks, client, billing, leads, dashboard, activity, kyc
from app.api.v1.endpoints.integrations import router as integrations_router
from app.api.v1.endpoints.public import router as public_router

from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

# Configure a logger for startup events
logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════
# DATABASE SEED: Default Admin Account
# ═══════════════════════════════════════════════════════════════════════
async def seed_default_admin():
    """
    Create the default CEO admin account if it doesn't already exist.

    Credentials (from MVP Architecture doc, Section 9):
        Email:    admin@titancode.com
        Password: Provided via FIRST_SUPERUSER_PASSWORD environment variable
        Role:     CEO
        Status:   approved (active from the start)

    This runs once on every server startup but is idempotent —
    it checks for the existing account before inserting.
    """
    async with AsyncSessionLocal() as session:
        # Check if the admin account already exists
        stmt = select(User).where(User.email == settings.FIRST_SUPERUSER)
        result = await session.execute(stmt)
        existing = result.scalars().first()

        if not existing:
            admin = User(
                full_name="TitanCode Admin",
                email=settings.FIRST_SUPERUSER,
                password_hash=security.get_password_hash(settings.FIRST_SUPERUSER_PASSWORD),
                role=UserRole.CEO.value,
                status=ApprovalStatus.APPROVED.value,
            )
            session.add(admin)
            await session.commit()
            logger.info("Default admin account created: %s", settings.FIRST_SUPERUSER)
        else:
            logger.info("Default admin account already exists, skipping seed.")


# ═══════════════════════════════════════════════════════════════════════
# DATABASE SEED: Known Integration Configs
# ═══════════════════════════════════════════════════════════════════════
KNOWN_INTEGRATIONS = ["hubspot", "slack", "paystack", "flutterwave", "stripe", "didit", "crisp"]


async def seed_integration_configs():
    """
    Upsert a row in integration_configs for each known external service.
    Runs on every startup but is idempotent — existing rows are not overwritten.
    Initial credentials come from .env settings; toggle is_active via the admin API.
    """
    from app.core.config import settings
    import json

    env_credentials: dict[str, dict] = {
        "hubspot": {"access_token": settings.HUBSPOT_ACCESS_TOKEN} if settings.HUBSPOT_ACCESS_TOKEN else {},
        "slack": {"webhook_url": settings.SLACK_WEBHOOK_URL} if settings.SLACK_WEBHOOK_URL else {},
    }

    async with AsyncSessionLocal() as session:
        for name in KNOWN_INTEGRATIONS:
            result = await session.execute(
                select(IntegrationConfig).where(IntegrationConfig.service_name == name)
            )
            if not result.scalars().first():
                creds = env_credentials.get(name, {})
                session.add(
                    IntegrationConfig(
                        service_name=name,
                        is_active=True,
                        credentials_json=json.dumps(creds) if creds else None,
                    )
                )
        await session.commit()
    logger.info("Integration configs seeded for: %s", ", ".join(KNOWN_INTEGRATIONS))


# ═══════════════════════════════════════════════════════════════════════
# APPLICATION LIFESPAN (Startup & Shutdown)
# ═══════════════════════════════════════════════════════════════════════
@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Modern FastAPI lifespan handler (replaces deprecated @app.on_event).

    Startup (before `yield`):
        1. Seed the default admin account.

    Shutdown (after `yield`):
        1. Close the shared Redis client if it was created.
        2. Dispose the database engine to close all connections cleanly.
    """
    # ── Startup ─────────────────────────────────────────────────────
    # Step 1: Initialize structured JSON logging (must be first)
    setup_logging()

    init_sentry()

    # Step 2: enforce secure bootstrap posture for non-development environments.
    if not settings.is_dev_environment and settings.AUTO_SEED_DEFAULT_ADMIN:
        logger.warning("AUTO_SEED_DEFAULT_ADMIN is enabled in %s; disable after initial bootstrap.", settings.ENVIRONMENT)

    # Step 2: Seed the default admin account only when explicitly enabled
    if settings.AUTO_SEED_DEFAULT_ADMIN:
        await seed_default_admin()
    else:
        logger.info(
            "Skipping default admin seed because AUTO_SEED_DEFAULT_ADMIN is disabled for ENVIRONMENT=%s",
            settings.ENVIRONMENT,
        )

    # Step 3: Seed known integration configs (idempotent)
    await seed_integration_configs()

    yield  # ← Application runs here, handling requests

    # ── Shutdown ────────────────────────────────────────────────────
    # Give in-flight background work (payouts, emails, notifications) a moment to finish.
    await drain_background_tasks(timeout=10)
    await close_redis_client()
    await engine.dispose()


# ═══════════════════════════════════════════════════════════════════════
# CREATE THE FASTAPI APPLICATION
# ═══════════════════════════════════════════════════════════════════════
app = FastAPI(
    title=settings.PROJECT_NAME,                         # Shows in Swagger UI header
    openapi_url=f"{settings.API_V1_STR}/openapi.json" if settings.is_dev_environment else None,
    docs_url="/docs" if settings.is_dev_environment else None,
    redoc_url="/redoc" if settings.is_dev_environment else None,
    lifespan=lifespan,                                   # Attach startup/shutdown logic
)

# ── Rate Limiting Middleware ────────────────────────────────────────────
# SlowAPI protects against brute-force and abuse.
# Default: 60 requests/minute per IP. Auth endpoints get stricter limits.
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

# ── Request Logging Middleware ──────────────────────────────────────────
# Logs every HTTP request with timing, status code, and client IP.
# Also adds X-Process-Time header to responses.
app.add_middleware(RequestLoggingMiddleware)

# ── Security Headers Middleware ─────────────────────────────────────────
# Adds X-Content-Type-Options, X-Frame-Options, X-XSS-Protection, and
# (in production) Strict-Transport-Security to every response.
# Registered before CORS so it runs inside the CORS layer.
app.add_middleware(SecurityHeadersMiddleware)

# ── CORS Middleware (Outermost) ─────────────────────────────────────────
# Cross-Origin Resource Sharing: allows frontend origins to make requests.
# Placed outermost so preflight OPTIONS requests are handled immediately.
if settings.cors_origins_list:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,   # Allow cookies / auth headers
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-Requested-With", "Accept", "Origin"],
    )

# ── Register API Routers ───────────────────────────────────────────────
# Each router handles a group of related endpoints.
# prefix: all routes are prefixed with /api/v1/<resource>
# tags:   groups endpoints in the Swagger UI sidebar
app.include_router(auth.router, prefix=f"{settings.API_V1_STR}/auth", tags=["auth"])
app.include_router(users.router, prefix=f"{settings.API_V1_STR}/users", tags=["users"])
app.include_router(departments.router, prefix=f"{settings.API_V1_STR}/departments", tags=["departments"])
app.include_router(applications.router, prefix=f"{settings.API_V1_STR}/applications", tags=["applications"])
app.include_router(projects.router, prefix=f"{settings.API_V1_STR}/projects", tags=["projects"])
app.include_router(tasks.router, prefix=f"{settings.API_V1_STR}/tasks", tags=["tasks"])
app.include_router(wallets.router, prefix=f"{settings.API_V1_STR}/wallets", tags=["wallets"])
app.include_router(notifications.router, prefix=f"{settings.API_V1_STR}/notifications", tags=["notifications"])
app.include_router(files.router, prefix=f"{settings.API_V1_STR}/files", tags=["files"])
app.include_router(meetings.router, prefix=f"{settings.API_V1_STR}/meetings", tags=["meetings"])
app.include_router(products.router, prefix=f"{settings.API_V1_STR}/products", tags=["products"])
app.include_router(revenue.router, prefix=f"{settings.API_V1_STR}/revenue", tags=["revenue"])
app.include_router(financials.router, prefix=f"{settings.API_V1_STR}/financials", tags=["financials"])
# This router handles specialized webhooks, like payment success notifications from Paystack/Flutterwave.
app.include_router(webhooks.router, prefix=f"{settings.API_V1_STR}/webhooks", tags=["webhooks"])
app.include_router(client.router, prefix=f"{settings.API_V1_STR}/client", tags=["client"])
app.include_router(billing.router, prefix=f"{settings.API_V1_STR}/billing", tags=["billing"])
app.include_router(leads.router, prefix=f"{settings.API_V1_STR}/leads", tags=["leads"])
app.include_router(dashboard.router, prefix=f"{settings.API_V1_STR}/dashboard", tags=["dashboard"])
app.include_router(activity.router, prefix=f"{settings.API_V1_STR}/activity", tags=["activity"])
app.include_router(kyc.router, prefix=f"{settings.API_V1_STR}/kyc", tags=["kyc"])
app.include_router(integrations_router, prefix=f"{settings.API_V1_STR}/admin/integrations", tags=["Integrations"])
app.include_router(public_router, prefix=f"{settings.API_V1_STR}/public", tags=["Public"])


# ═══════════════════════════════════════════════════════════════════════
# HEALTH CHECK ENDPOINT
# ═══════════════════════════════════════════════════════════════════════
# Reused by /health/ready so readiness pings do not open a new Redis
# connection on every call.
_redis_client: Redis | None = None


async def get_redis_client() -> Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _redis_client


async def close_redis_client() -> None:
    global _redis_client
    if _redis_client is not None:
        close = getattr(_redis_client, "aclose", None) or getattr(_redis_client, "close")
        await close()
        _redis_client = None


@app.get("/health/live", tags=["health"])
async def liveness_check():
    return {"status": "alive", "service": settings.PROJECT_NAME}


@app.get("/health/ready", tags=["health"])
async def readiness_check():
    """
    Readiness check: Postgres and Redis must both respond.

    Used by monitoring tools to verify dependencies. The Redis client is
    reused across calls. Render should health-check /health/live or /
    instead of this path so pings do not burn command quota.
    """
    async with AsyncSessionLocal() as session:
        await session.execute(text("SELECT 1"))

    redis_client = await get_redis_client()
    await redis_client.ping()

    return {"status": "healthy", "service": settings.PROJECT_NAME}


@app.get("/", tags=["health"])
async def health_check_root():
    """Cheap liveness endpoint: no database or Redis I/O."""
    return {"status": "healthy", "service": settings.PROJECT_NAME}
