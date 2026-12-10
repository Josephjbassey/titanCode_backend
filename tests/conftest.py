"""
TitanCode Technologies — Test Configuration (conftest.py)
==========================================================
Sets up the test infrastructure using a separate async engine
with NullPool to avoid connection conflicts with the app's
lifespan event.

Usage:
    pytest tests/ -v
"""

import os
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy import pool
from sqlalchemy.future import select

# Disable rate limiting during tests — all tests come from 127.0.0.1
# and would quickly exceed the 5/minute login limit.
os.environ["RATE_LIMIT_ENABLED"] = "false"
# Provide deterministic defaults for local/CI test bootstrapping when env vars are absent.
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_ci_only")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./titancode_test.db")
os.environ.setdefault("FIRST_SUPERUSER_PASSWORD", "TestAdminPass123!")

# ── passlib + bcrypt 4.x/5.x compatibility patch ─────────────────────
# passlib 1.7.4's detect_wrap_bug() tries to hash a 73-byte string to self-test
# bcrypt's 72-byte truncation behaviour.  bcrypt ≥ 4.0 raises ValueError instead
# of silently truncating, which breaks that self-test.  The patch skips the
# self-test so passlib initialises correctly with modern bcrypt.
try:
    import passlib.handlers.bcrypt as _passlib_bcrypt

    def _patched_detect_wrap_bug(self):
        pass

    _passlib_bcrypt._BcryptBackend.detect_wrap_bug = _patched_detect_wrap_bug  # type: ignore[attr-defined]
except Exception:
    pass

from app.core.config import settings
from app.core.celery_app import celery_app
from app.db.database import get_db
from app.db.models import User
from main import app

from unittest.mock import AsyncMock

celery_app.conf.task_always_eager = True
celery_app.conf.task_eager_propagates = True


@pytest.fixture(autouse=True)
def _mock_background_transports(monkeypatch, request):
    """Ensure tests run hermetically without contacting external mail/websocket/redis services."""
    # Tests marked real_background exercise the real enqueue helpers in app.core.tasks.
    if request.node.get_closest_marker("real_background") is None:
        monkeypatch.setattr("app.core.tasks.enqueue_websocket_task", lambda *args, **kwargs: None)
        monkeypatch.setattr("app.core.tasks.enqueue_email_task", lambda *args, **kwargs: None)
    # In-process caches must not leak between tests.
    from app.core import security as _security
    from app.api.v1.endpoints import financials as _financials
    _security.clear_revocation_cache()
    _financials.reset_settings_cache()
    monkeypatch.setattr("app.api.v1.endpoints.financials.enqueue_websocket_task", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.api.v1.endpoints.financials.enqueue_email_task", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.core.notifications.manager.send_personal_message", AsyncMock(return_value=None))
    try:
        from app.services.paystack_transfer_service import PaystackTransferService
        import uuid as _uuid
        monkeypatch.setattr(
            PaystackTransferService,
            "initiate_transfer",
            AsyncMock(side_effect=lambda *args, **kwargs: {"transfer_code": f"TRF_{_uuid.uuid4().hex[:12]}", "status": "success"}),
        )
        monkeypatch.setattr(
            PaystackTransferService,
            "get_or_create_recipient_from_bank_info",
            AsyncMock(side_effect=lambda *args, **kwargs: f"RCP_{_uuid.uuid4().hex[:12]}"),
        )
    except Exception:
        pass

# ── Separate test engine ───────────────────────────────────────────────
# NullPool disables connection pooling — each request gets a fresh
# connection and releases it immediately. This prevents conflicts
# between the app lifespan and test sessions.
test_engine = create_async_engine(
    settings.DATABASE_URL,
    poolclass=pool.NullPool,
)

TestSessionLocal = async_sessionmaker(
    test_engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# ── Create tables once per session ────────────────────────────────────
from app.db.models import Base
import asyncio as _asyncio


@pytest.fixture(scope="session", autouse=True)
def create_test_tables():
    """Create all database tables synchronously before the test session begins."""
    async def _create():
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        import bcrypt as _bcrypt
        pw_hash = _bcrypt.hashpw(settings.FIRST_SUPERUSER_PASSWORD.encode(), _bcrypt.gensalt()).decode()
        async with TestSessionLocal() as session:
            admin_emails = {settings.FIRST_SUPERUSER, "admin@titancode.com"}
            for email in admin_emails:
                existing = (await session.execute(
                    select(User).where(User.email == email)
                )).scalars().first()
                if not existing:
                    session.add(
                        User(
                            full_name="TitanCode Admin",
                            email=email,
                            password_hash=pw_hash,
                            role="CEO",
                            status="approved",
                        )
                    )
            await session.commit()

    try:
        loop = _asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        loop.run_until_complete(_create())
    else:
        _asyncio.run(_create())
    yield


# ── Override the database dependency ───────────────────────────────────
async def override_get_db():
    """Provide a test database session to endpoints."""
    async with TestSessionLocal() as session:
        yield session


app.dependency_overrides[get_db] = override_get_db

from app.db import database as db_database
db_database.AsyncSessionLocal = TestSessionLocal


# ── Async HTTP Client ─────────────────────────────────────────────────
@pytest_asyncio.fixture
async def client():
    """
    Provide an async HTTP client that sends requests directly to our
    FastAPI app (in-memory, no network needed).
    """
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
@pytest_asyncio.fixture
async def db_session():
    """Provide a fresh database session for a test function."""
    async with TestSessionLocal() as session:
        yield session


_TEST_ADMIN_EMAIL = "ci_admin@titancode.tech"
_TEST_ADMIN_PASSWORD = "TestAdminPass123!"


@pytest_asyncio.fixture
async def admin_token_headers(client: AsyncClient):
    """Provide headers with a valid admin JWT token.
    
    Seeds a dedicated test admin user (not the production superuser)
    so the fixture works regardless of what FIRST_SUPERUSER_PASSWORD is set to.
    """
    import bcrypt as _bcrypt
    pw_hash = _bcrypt.hashpw(_TEST_ADMIN_PASSWORD.encode(), _bcrypt.gensalt()).decode()

    async with TestSessionLocal() as session:
        existing = (await session.execute(
            select(User).where(User.email == _TEST_ADMIN_EMAIL)
        )).scalars().first()
        if not existing:
            admin = User(
                full_name="CI Test Admin",
                email=_TEST_ADMIN_EMAIL,
                password_hash=pw_hash,
                role="CEO",
                status="approved",
            )
            session.add(admin)
            await session.commit()

    response = await client.post("/api/v1/auth/login", data={
        "username": _TEST_ADMIN_EMAIL,
        "password": _TEST_ADMIN_PASSWORD,
    })
    data = response.json()
    assert "access_token" in data, f"CI admin login failed: {data}"
    return {"Authorization": f"Bearer {data['access_token']}"}


@pytest_asyncio.fixture
async def user_token_headers(client: AsyncClient):
    """Provide headers with a valid regular user JWT token."""
    # Register a temporary user
    email = f"test_{os.urandom(4).hex()}@test.com"
    await client.post("/api/v1/auth/register", json={
        "full_name": "Test User",
        "email": email,
        "password": "SecurePass123!",
    })
    # Approve the user so status checks allow authentication
    async with TestSessionLocal() as session:
        result = await session.execute(select(User).where(User.email == email))
        user = result.scalars().first()
        user.status = "approved"
        await session.commit()

    # Login
    response = await client.post("/api/v1/auth/login", data={
        "username": email,
        "password": "SecurePass123!",
    })
    token = response.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def pytest_collection_modifyitems(config, items):
    """Auto-assign test tiers for selective execution in CI."""
    for item in items:
        path = str(item.fspath)
        if "integration" in path:
            item.add_marker(pytest.mark.integration)
        elif "e2e" in path:
            item.add_marker(pytest.mark.e2e)
        else:
            item.add_marker(pytest.mark.unit)
