"""Background execution without Celery: payouts, retries and Redis usage.

Covers the follow-ups from the automated review of PR #41:
  * payouts must not run inside the API request when no Celery worker is running;
  * failed emails / websocket notifications are retried (bounded) and the final
    failure is logged;
and the Redis-saving caches added alongside them.
"""

import asyncio
import logging
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.core import security, tasks
from app.core.tasks import drain_background_tasks, run_with_retries
from app.db.models import Project, User


# ── run_with_retries ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_run_with_retries_succeeds_after_transient_failures():
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("temporary")

    assert await run_with_retries("flaky", flaky, max_attempts=3, base_delay=0) is True
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_run_with_retries_is_bounded_and_logs_final_failure(caplog):
    calls = []

    async def always_fails():
        calls.append(1)
        raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger="app.core.tasks"):
        ok = await run_with_retries(
            "always_fails", always_fails, max_attempts=3, base_delay=0, log_context={"user_id": 7}
        )

    assert ok is False
    assert len(calls) == 3  # exactly 3 attempts, no more
    messages = [r.getMessage() for r in caplog.records]
    assert sum("retrying" in m for m in messages) == 2
    final = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(final) == 1
    assert "failed permanently" in final[0].getMessage()
    assert final[0].task_name == "always_fails"


@pytest.mark.asyncio
async def test_run_with_retries_backs_off_exponentially(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(tasks.asyncio, "sleep", fake_sleep)

    async def always_fails():
        raise RuntimeError("boom")

    await run_with_retries("x", always_fails, max_attempts=4, base_delay=1.5)
    assert sleeps == [1.5, 3.0, 6.0]


# ── emails and websocket notifications ───────────────────────────────

@pytest.mark.real_background
@pytest.mark.asyncio
async def test_email_is_retried_when_the_provider_fails(monkeypatch):
    monkeypatch.setattr(tasks, "BACKGROUND_BASE_DELAY_SECONDS", 0)
    send = AsyncMock(side_effect=[False, False, True])  # two failures, then success
    monkeypatch.setattr(tasks, "send_email", send)

    tasks.enqueue_email_task("a@example.com", "Hello", "Body")
    await drain_background_tasks()

    assert send.await_count == 3


@pytest.mark.real_background
@pytest.mark.asyncio
async def test_email_gives_up_after_three_attempts_and_logs(monkeypatch, caplog):
    monkeypatch.setattr(tasks, "BACKGROUND_BASE_DELAY_SECONDS", 0)
    send = AsyncMock(return_value=False)
    monkeypatch.setattr(tasks, "send_email", send)

    with caplog.at_level(logging.ERROR, logger="app.core.tasks"):
        tasks.enqueue_email_task("a@example.com", "Hello", "Secret body text")
        await drain_background_tasks()

    assert send.await_count == 3
    final = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(final) == 1
    assert "Secret body text" not in final[0].getMessage()
    assert "Secret body text" not in str(final[0].__dict__)  # bodies are never logged


@pytest.mark.real_background
@pytest.mark.asyncio
async def test_websocket_notification_is_retried(monkeypatch):
    monkeypatch.setattr(tasks, "BACKGROUND_BASE_DELAY_SECONDS", 0)
    send = AsyncMock(side_effect=[RuntimeError("redis down"), RuntimeError("redis down"), None])
    monkeypatch.setattr("app.core.notifications.manager.send_personal_message", send)

    tasks.enqueue_websocket_task(5, {"type": "system", "title": "t", "message": "m"})
    await drain_background_tasks()

    assert send.await_count == 3
    # The delivery path asks the manager to raise on failure so retries can happen.
    assert send.await_args.kwargs["raise_on_failure"] is True


@pytest.mark.real_background
@pytest.mark.asyncio
async def test_websocket_notification_gives_up_after_three_attempts(monkeypatch, caplog):
    monkeypatch.setattr(tasks, "BACKGROUND_BASE_DELAY_SECONDS", 0)
    send = AsyncMock(side_effect=RuntimeError("redis down"))
    monkeypatch.setattr("app.core.notifications.manager.send_personal_message", send)

    with caplog.at_level(logging.ERROR, logger="app.core.tasks"):
        tasks.enqueue_websocket_task(5, {"type": "system"})
        await drain_background_tasks()

    assert send.await_count == 3
    assert any("failed permanently" in r.getMessage() for r in caplog.records)


@pytest.mark.real_background
@pytest.mark.asyncio
async def test_enqueue_does_not_use_celery_or_redis_when_worker_disabled(monkeypatch):
    """With START_CELERY_WORKER=false nothing may be sent to the Celery broker."""
    assert tasks.celery_worker_enabled() is False
    delay = AsyncMock()
    monkeypatch.setattr(tasks.send_async_email, "delay", delay)
    monkeypatch.setattr(tasks.send_websocket_notification, "delay", delay)
    monkeypatch.setattr(tasks, "send_email", AsyncMock(return_value=True))
    monkeypatch.setattr("app.core.notifications.manager.send_personal_message", AsyncMock())

    tasks.enqueue_email_task("a@example.com", "s", "b")
    tasks.enqueue_websocket_task(1, {"type": "system"})
    await drain_background_tasks()

    delay.assert_not_called()


# ── payouts ──────────────────────────────────────────────────────────

@pytest.mark.real_background
@pytest.mark.asyncio
async def test_enqueue_payout_returns_immediately_and_runs_in_background(monkeypatch):
    from app.tasks import financials

    started = asyncio.Event()
    release = asyncio.Event()
    finished = []

    async def slow_payout(project_id, idempotency_key=None, externally_triggered=False):
        started.set()
        await release.wait()
        finished.append(project_id)
        return True

    monkeypatch.setattr(financials, "_process_payout_calculation_async", slow_payout)
    legacy_delay = AsyncMock()
    monkeypatch.setattr(financials.process_payout_calculation, "delay", legacy_delay)

    financials.enqueue_payout(42)  # must not wait for the payout

    assert finished == []  # the caller was not blocked
    await asyncio.wait_for(started.wait(), timeout=2)
    release.set()
    await drain_background_tasks()
    assert finished == [42]
    legacy_delay.assert_not_called()


@pytest.mark.real_background
@pytest.mark.asyncio
async def test_enqueue_payout_retries_then_gives_up(monkeypatch, caplog):
    from app.tasks import financials

    monkeypatch.setattr(financials, "PAYOUT_BASE_DELAY_SECONDS", 0)
    attempts = []

    async def failing_payout(project_id, idempotency_key=None, externally_triggered=False):
        attempts.append(project_id)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(financials, "_process_payout_calculation_async", failing_payout)

    with caplog.at_level(logging.ERROR, logger="app.core.tasks"):
        financials.enqueue_payout(9)
        await drain_background_tasks()

    assert attempts == [9, 9, 9]
    assert any("failed permanently" in r.getMessage() for r in caplog.records)


@pytest.mark.real_background
@pytest.mark.asyncio
async def test_project_completion_returns_200_even_if_payout_fails(
    client, db_session, admin_token_headers, monkeypatch
):
    from app.tasks import financials

    monkeypatch.setattr(financials, "PAYOUT_BASE_DELAY_SECONDS", 0)
    attempts = []

    async def failing_payout(project_id, idempotency_key=None, externally_triggered=False):
        attempts.append(project_id)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(financials, "_process_payout_calculation_async", failing_payout)

    owner = User(
        email=f"owner_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="pw",
        full_name="Owner",
        role="Member",
    )
    db_session.add(owner)
    await db_session.commit()
    project = Project(
        name=f"Payout Project {uuid.uuid4().hex[:6]}",
        client_id=owner.id,
        status="active",
        budget=Decimal("500.00"),
    )
    db_session.add(project)
    await db_session.commit()
    await db_session.refresh(project)

    response = await client.put(
        f"/api/v1/projects/update?project_id={project.id}",
        json={"status": "completed"},
        headers=admin_token_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"

    await drain_background_tasks()
    assert attempts == [project.id] * 3


@pytest.mark.real_background
@pytest.mark.asyncio
async def test_payment_webhook_queues_payout_in_background(db_session, monkeypatch):
    from app.services.webhook_service import WebhookService
    from app.tasks import financials

    queued = []
    monkeypatch.setattr(financials, "enqueue_payout", lambda project_id, *a, **k: queued.append(project_id))
    legacy_delay = AsyncMock()
    monkeypatch.setattr(financials.process_payout_calculation, "delay", legacy_delay)

    owner = User(
        email=f"wh_{uuid.uuid4().hex[:8]}@example.com",
        password_hash="pw",
        full_name="Webhook Owner",
        role="Member",
    )
    db_session.add(owner)
    await db_session.commit()
    project = Project(
        name=f"Webhook Project {uuid.uuid4().hex[:6]}",
        client_id=owner.id,
        status="active",
        budget=Decimal("100.00"),
    )
    db_session.add(project)
    await db_session.commit()
    await db_session.refresh(project)
    project_id = project.id
    await db_session.rollback()  # end the implicit transaction; the service opens its own

    await WebhookService.process_project_payment_success(
        db_session,
        provider="paystack",
        event_id=f"evt_{uuid.uuid4().hex[:8]}",
        project_id=project_id,
        amount=Decimal("100.00"),
        payload_hash="hash",
    )

    assert queued == [project_id]
    legacy_delay.assert_not_called()


# ── Redis-saving caches ──────────────────────────────────────────────

class _FakeRedis:
    """Counts commands so tests can assert how often Redis is contacted."""

    instances = 0
    commands = 0
    revoked: set = set()

    @classmethod
    def reset(cls):
        cls.instances = 0
        cls.commands = 0
        cls.revoked = set()

    @classmethod
    def from_url(cls, *args, **kwargs):
        cls.instances += 1
        return cls()

    async def exists(self, key):
        type(self).commands += 1
        return 1 if key in type(self).revoked else 0

    async def setex(self, key, ttl, value):
        type(self).commands += 1
        type(self).revoked.add(key)

    async def aclose(self):
        return None


@pytest.mark.asyncio
async def test_token_revocation_lookup_is_cached(monkeypatch):
    _FakeRedis.reset()
    monkeypatch.setattr("redis.asyncio.Redis", _FakeRedis)
    jti = uuid.uuid4().hex

    for _ in range(25):  # 25 authenticated requests with the same token
        assert await security.is_token_revoked(jti) is False

    assert _FakeRedis.commands == 1  # not 25


@pytest.mark.asyncio
async def test_revoking_a_token_takes_effect_immediately_despite_the_cache(monkeypatch):
    _FakeRedis.reset()
    monkeypatch.setattr("redis.asyncio.Redis", _FakeRedis)
    jti = uuid.uuid4().hex

    assert await security.is_token_revoked(jti) is False  # cached as "not revoked"
    await security.revoke_token(jti, 600)
    assert await security.is_token_revoked(jti) is True  # no 30s grace period


@pytest.mark.asyncio
async def test_revocation_cache_does_not_cache_redis_failures(monkeypatch):
    class _Down(_FakeRedis):
        async def exists(self, key):
            type(self).commands += 1
            raise ConnectionError("redis down")

    _Down.reset()
    monkeypatch.setattr("redis.asyncio.Redis", _Down)
    jti = uuid.uuid4().hex

    assert await security.is_token_revoked(jti) is False  # fail open, as before
    assert await security.is_token_revoked(jti) is False
    assert _Down.commands == 2  # a failed lookup is retried, not cached


@pytest.mark.asyncio
async def test_financial_settings_are_read_from_redis_once_per_ttl(monkeypatch):
    from app.api.v1.endpoints import financials

    reads = []

    class _SettingsRedis:
        @classmethod
        def from_url(cls, *a, **k):
            return cls()

        async def get(self, key):
            reads.append(key)
            return None  # nothing stored: defaults are used

        async def aclose(self):
            return None

    monkeypatch.setattr(financials, "Redis", _SettingsRedis)

    for _ in range(10):
        await financials._get_active_settings()

    assert len(reads) == 1  # not 10
