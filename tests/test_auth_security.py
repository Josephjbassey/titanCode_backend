"""
TitanCode Technologies — Auth Security Regression Tests (E1)
============================================================
Tests critical security controls:
  1. Logout revokes the JTI — same token is rejected on next request
  2. Refresh token rotation — a used refresh token cannot be reused
  3. Flutterwave webhook rejects requests with an invalid HMAC signature

Redis is mocked via monkeypatch so these run without a Redis instance.
SQLite is used for the test DB — tables are created via create_all.
"""

import hashlib
import hmac
import json
import os
import uuid
import pytest
import pytest_asyncio
from unittest.mock import AsyncMock
from httpx import AsyncClient
from sqlalchemy.future import select

os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
os.environ.setdefault("SECRET_KEY", "test_secret_key_for_ci_only")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./titancode_security_test.db")
os.environ.setdefault("FIRST_SUPERUSER_PASSWORD", "TestAdmin1!")  # must be ≤72 bytes for bcrypt
os.environ.setdefault("FLUTTERWAVE_WEBHOOK_SECRET", "test_flw_secret_for_ci")
# Make sure the FLW secret is visible in the running app settings at import time
os.environ["FLUTTERWAVE_WEBHOOK_SECRET"] = "test_flw_secret_for_ci"

from app.db.models import Base, User
from tests.conftest import TestSessionLocal, test_engine


# ── Helpers ──────────────────────────────────────────────────────────────

async def _register_and_login(client: AsyncClient) -> tuple[str, str]:
    """Register a fresh user, approve them, and return (access_token, refresh_token)."""
    email = f"security_test_{uuid.uuid4().hex[:8]}@test.com"
    password = "SecurePass123!"

    await client.post("/api/v1/auth/register", json={
        "full_name": "Security Tester",
        "email": email,
        "password": password,
    })

    # Approve the user so login succeeds
    async with TestSessionLocal() as session:
        result = await session.execute(select(User).where(User.email == email))
        user = result.scalars().first()
        user.status = "approved"
        await session.commit()

    resp = await client.post("/api/v1/auth/login", data={
        "username": email,
        "password": password,
    })
    assert resp.status_code == 200, f"Login failed: {resp.text}"
    data = resp.json()
    return data["access_token"], data["refresh_token"]


# ── Create all DB tables for this test module ────────────────────────────
@pytest_asyncio.fixture(scope="session", autouse=True)
async def create_test_tables():
    """Create all SQLAlchemy models in the SQLite test DB before any test runs."""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# ── In-memory revocation store for tests ─────────────────────────────────
# Replaces the real Redis calls in security.revoke_token / is_token_revoked

class _FakeRevocationStore:
    def __init__(self):
        self._store: dict[str, bool] = {}

    async def revoke(self, jti: str, ttl: int) -> None:
        self._store[jti] = True

    async def is_revoked(self, jti: str) -> bool:
        return self._store.get(jti, False)


@pytest.fixture
def fake_revocation_store():
    return _FakeRevocationStore()


@pytest.fixture(autouse=True)
def patch_redis_revocation(fake_revocation_store, monkeypatch):
    """Patch security.revoke_token and security.is_token_revoked to use in-memory store."""
    monkeypatch.setattr(
        "app.core.security.revoke_token",
        AsyncMock(side_effect=lambda jti, ttl: fake_revocation_store.revoke(jti, ttl)),
    )
    monkeypatch.setattr(
        "app.core.security.is_token_revoked",
        AsyncMock(side_effect=lambda jti: fake_revocation_store.is_revoked(jti)),
    )
    # Also patch via the auth module's imported reference
    monkeypatch.setattr(
        "app.api.v1.endpoints.auth.security.revoke_token",
        AsyncMock(side_effect=lambda jti, ttl: fake_revocation_store.revoke(jti, ttl)),
    )
    monkeypatch.setattr(
        "app.api.v1.endpoints.auth.security.is_token_revoked",
        AsyncMock(side_effect=lambda jti: fake_revocation_store.is_revoked(jti)),
    )


# ═══════════════════════════════════════════════════════════════════════════
# TEST 1 — Logout revokes the access token
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_logout_revokes_access_token(client: AsyncClient):
    """
    After logout, the same access token must be rejected with 401.

    Flow:
      1. Register + login → receive access token
      2. GET /auth/profile → 200 (token valid)
      3. POST /auth/logout → 200
      4. GET /auth/profile again with same token → 401 (token blacklisted)
    """
    access_token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {access_token}"}

    # Step 2: token works before logout
    resp = await client.get("/api/v1/auth/profile", headers=headers)
    assert resp.status_code == 200, f"Expected 200 before logout, got {resp.status_code}: {resp.text}"

    # Step 3: logout
    resp = await client.post("/api/v1/auth/logout", headers=headers)
    assert resp.status_code == 200, f"Logout failed: {resp.text}"

    # Step 4: same token must now be rejected
    resp = await client.get("/api/v1/auth/profile", headers=headers)
    assert resp.status_code == 401, (
        f"Expected 401 after logout but got {resp.status_code}. "
        "Token revocation is not working correctly."
    )


# ═══════════════════════════════════════════════════════════════════════════
# TEST 2 — Refresh token rotation prevents reuse
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_refresh_token_rotation_prevents_reuse(client: AsyncClient):
    """
    After a refresh token is used once, attempting to use it again must return 401.

    Flow:
      1. Register + login → get refresh_token_1
      2. POST /auth/refresh with refresh_token_1 → 200 → get refresh_token_2
      3. POST /auth/refresh with refresh_token_1 again → 401 (token rotated/revoked)
    """
    _, refresh_token = await _register_and_login(client)

    # Step 2: first use of refresh token — should succeed
    resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})
    assert resp.status_code == 200, f"First refresh failed: {resp.text}"

    # Step 3: reuse the same refresh token — must be rejected
    resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})
    assert resp.status_code == 401, (
        f"Expected 401 on refresh token reuse but got {resp.status_code}. "
        "Token rotation is not working correctly."
    )


# ═══════════════════════════════════════════════════════════════════════════
# TEST 3 — Flutterwave webhook rejects invalid HMAC signatures
# ═══════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_flutterwave_invalid_signature_rejected(client: AsyncClient, monkeypatch):
    """
    A Flutterwave webhook POST with a wrong HMAC-SHA256 signature must return 400 or 401.

    The correct signature is: HMAC-SHA256(secret, raw_body).
    Sending a garbage signature must be rejected before any processing.
    """
    # Patch settings so the webhook handler has a secret configured
    from app.core.config import settings as app_settings
    monkeypatch.setattr(app_settings, "FLUTTERWAVE_WEBHOOK_SECRET", "test_flw_secret_for_ci")
    monkeypatch.setattr(app_settings, "FLUTTERWAVE_SECRET_KEY", "test_flw_secret_for_ci")

    payload = json.dumps({
        "event": "charge.completed",
        "data": {
            "id": 123456,
            "status": "successful",
            "amount": 10000,
            "currency": "NGN",
            "meta": {"project_id": "1"},
        }
    }).encode()

    # Send a completely wrong signature
    wrong_signature = "deadbeef" * 8  # 64 hex chars but wrong value

    resp = await client.post(
        "/api/v1/webhooks/flutterwave",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "verif-hash": wrong_signature,
        },
    )
    # Flutterwave handler returns 401 on invalid HMAC (by design — see webhooks.py:187)
    assert resp.status_code in (400, 401), (
        f"Expected 400 or 401 for invalid Flutterwave HMAC but got {resp.status_code}. "
        "Webhook signature validation is not working correctly."
    )


@pytest.mark.asyncio
async def test_flutterwave_valid_signature_accepted(client: AsyncClient, monkeypatch):
    """
    A Flutterwave webhook POST with the correct HMAC-SHA256 signature must NOT return 400/401.
    (It may return other codes if project lookup fails, but HMAC must pass.)
    """
    secret = "test_flw_secret_for_ci"
    from app.core.config import settings as app_settings
    monkeypatch.setattr(app_settings, "FLUTTERWAVE_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(app_settings, "FLUTTERWAVE_SECRET_KEY", secret)

    payload = json.dumps({
        "event": "charge.completed",
        "data": {
            "id": 999999,
            "status": "successful",
            "amount": 5000,
            "currency": "NGN",
            "meta": {"project_id": "99999"},
        }
    }).encode()

    correct_sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

    resp = await client.post(
        "/api/v1/webhooks/flutterwave",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "verif-hash": correct_sig,
        },
    )
    # Must not be 400/401 (signature rejection)
    assert resp.status_code not in (400, 401), (
        f"Valid Flutterwave HMAC was incorrectly rejected with {resp.status_code}: {resp.text}"
    )
