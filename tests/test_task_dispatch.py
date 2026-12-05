"""In-process Celery fallback and cheap liveness checks."""

import time

import pytest
from httpx import AsyncClient

from app.core.tasks import celery_worker_enabled, dispatch_task


def test_celery_worker_disabled_by_default():
    assert celery_worker_enabled() is False


def test_dispatch_task_runs_in_process_when_worker_disabled():
    ran = {}

    def fake_task(*, value):
        ran["value"] = value

    dispatch_task(fake_task, value=42)
    for _ in range(50):
        if "value" in ran:
            break
        time.sleep(0.02)
    assert ran.get("value") == 42


@pytest.mark.asyncio
async def test_liveness_endpoints_do_not_need_redis(client: AsyncClient):
    root = await client.get("/")
    assert root.status_code == 200
    assert root.json()["status"] == "healthy"

    live = await client.get("/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "alive"
