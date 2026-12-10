"""
TitanCode Technologies — Worker Tasks
=============================================
Background tasks for email delivery and websocket notifications.
These tasks are designed to avoid blocking request/response lifecycles.
"""

import asyncio
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from celery.exceptions import MaxRetriesExceededError

from app.core.celery_app import celery_app
from app.core.config import settings
from app.core.email import send_email
from app.core.notifications import manager as notification_manager

# Logger instance for the background worker
logger = logging.getLogger(__name__)


def celery_worker_enabled() -> bool:
    """Return True when a live Celery worker should receive queued tasks."""
    return bool(settings.START_CELERY_WORKER)


def dispatch_task(task, *args, **kwargs) -> None:
    """Send *task* to Celery, or run it in a daemon thread when the worker is off.

    Call sites keep using enqueue_* helpers; this is the .delay fallback so
    emails and notifications still fire without a Redis-backed worker.
    """
    if celery_worker_enabled():
        task.delay(*args, **kwargs)
        return

    def _run():
        try:
            # Bound tasks inject `self` when called as a regular function.
            task(*args, **kwargs)
        except Exception:
            logger.exception(
                "In-process task failed",
                extra={"task": getattr(task, "name", getattr(task, "__name__", repr(task)))},
            )

    threading.Thread(
        target=_run,
        daemon=True,
        name=f"titancode-{getattr(task, 'name', 'task')}",
    ).start()


EMAIL_MAX_RETRIES = 5
WEBSOCKET_MAX_RETRIES = 5
MAX_RETRY_DELAY_SECONDS = 300

# ── In-process background execution (no Celery worker, no Redis broker) ──
# Used when START_CELERY_WORKER=false (the free-tier default). Work runs as an
# asyncio task on the web process's event loop, so nothing polls Redis.
BACKGROUND_MAX_ATTEMPTS = 3
BACKGROUND_BASE_DELAY_SECONDS = 1.0  # waits 1s, then 2s between 3 attempts

# Strong references so pending background tasks are not garbage collected.
_background_tasks: set = set()


async def run_with_retries(
    task_name: str,
    factory: Callable[[], Awaitable[Any]],
    *,
    max_attempts: Optional[int] = None,
    base_delay: Optional[float] = None,
    log_context: Optional[Dict[str, Any]] = None,
) -> bool:
    """Await factory() up to max_attempts times with exponential backoff.

    Returns True on success. After the last failed attempt the failure is
    logged at ERROR level and False is returned (this function never raises,
    except for cancellation). Do not put secrets or message bodies in log_context.
    """
    attempts = max(1, BACKGROUND_MAX_ATTEMPTS if max_attempts is None else max_attempts)
    delay_base = BACKGROUND_BASE_DELAY_SECONDS if base_delay is None else base_delay
    context = dict(log_context or {})

    for attempt in range(1, attempts + 1):
        try:
            await factory()
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if attempt >= attempts:
                logger.error(
                    "Background task failed permanently after %s attempts: %s",
                    attempts,
                    task_name,
                    exc_info=True,
                    extra={"task_name": task_name, "attempts": attempts, "error": str(exc), **context},
                )
                return False
            delay = min(delay_base * (2 ** (attempt - 1)), MAX_RETRY_DELAY_SECONDS)
            logger.warning(
                "Background task failed, retrying: %s",
                task_name,
                extra={
                    "task_name": task_name,
                    "attempt": attempt,
                    "max_attempts": attempts,
                    "retry_in_seconds": delay,
                    "error": str(exc),
                    **context,
                },
            )
            await asyncio.sleep(delay)
    return False  # pragma: no cover - the loop always returns


def schedule_background(
    task_name: str,
    factory: Callable[[], Awaitable[Any]],
    *,
    max_attempts: Optional[int] = None,
    base_delay: Optional[float] = None,
    log_context: Optional[Dict[str, Any]] = None,
) -> None:
    """Run factory() in the background with bounded retries and return immediately.

    Inside a running event loop (every FastAPI endpoint) this is an asyncio
    task, so the caller is never blocked. With no running loop (for example a
    sync script) a short-lived daemon thread with its own loop is used.
    """

    def _make():
        return run_with_retries(
            task_name,
            factory,
            max_attempts=max_attempts,
            base_delay=base_delay,
            log_context=log_context,
        )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        threading.Thread(
            target=lambda: asyncio.run(_make()),
            daemon=True,
            name=f"titancode-{task_name}",
        ).start()
        return

    task = loop.create_task(_make(), name=f"titancode-{task_name}")
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def drain_background_tasks(timeout: float = 10.0) -> None:
    """Wait (up to timeout seconds) for in-flight background tasks; used on shutdown and in tests."""
    pending = {t for t in _background_tasks if not t.done()}
    if not pending:
        return
    await asyncio.wait(pending, timeout=timeout)


async def _deliver_email(
    recipient_email: str,
    subject: str,
    body: str,
    html_content: Optional[str] = None,
) -> None:
    """Send one email; raise on failure so the caller can retry."""
    sent = await send_email(
        recipient_email=recipient_email,
        subject=subject,
        body=body,
        html_content=html_content,
    )
    if not sent:
        raise RuntimeError("Email provider returned unsuccessful status")


async def _deliver_websocket(user_id: int, message: Dict[str, Any]) -> None:
    """Publish one websocket notification; raise on failure so the caller can retry."""
    await notification_manager.send_personal_message(
        user_id=user_id, message=message, raise_on_failure=True
    )


def _run_async(coro):
    """Run async coroutine safely from sync Celery workers or eager test runners."""
    import concurrent.futures
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(coro)).result()

    try:
        cur_loop = asyncio.get_event_loop()
    except RuntimeError:
        cur_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(cur_loop)
    return cur_loop.run_until_complete(coro)


def _retry_delay(retries: int) -> int:
    """Exponential backoff with cap."""
    return min(2 ** max(retries, 0), MAX_RETRY_DELAY_SECONDS)


@celery_app.task(name="record_dead_letter")
def record_dead_letter(
    failed_task: str,
    payload: Dict[str, Any],
    error_message: str,
    retries: int,
    failed_at: Optional[str] = None,
) -> bool:
    """Persist dead-letter context in structured logs for auditing and alert admins."""
    timestamp = failed_at or datetime.now(timezone.utc).isoformat()
    logger.error(
        "Dead-lettered task after max retries",
        extra={
            "failed_task": failed_task,
            "payload": payload,
            "error": error_message,
            "retries": retries,
            "failed_at": timestamp,
        },
    )

    admin_email = getattr(settings, "FIRST_SUPERUSER", None)
    if admin_email:
        try:
            _run_async(
                send_email(
                    recipient_email=str(admin_email),
                    subject=f"[TitanCode Alert] Dead letter task: {failed_task}",
                    body=(
                        f"Task: {failed_task}\n"
                        f"Failed at: {timestamp}\n"
                        f"Retries: {retries}\n"
                        f"Error: {error_message}\n"
                        f"Payload: {payload}"
                    ),
                    html_content=None,
                )
            )
        except Exception:
            logger.exception("Failed to send dead-letter admin alert", extra={"failed_task": failed_task})
    return True


@celery_app.task(bind=True, name="send_async_email", max_retries=EMAIL_MAX_RETRIES)
def send_async_email(
    self,
    recipient_email: str,
    subject: str,
    body: str,
    html_content: Optional[str] = None,
) -> bool:
    """Send an email with retry/backoff and dead-letter fallback."""
    payload = {
        "recipient_email": recipient_email,
        "subject": subject,
        "body": body,
        "html_content": html_content,
    }

    try:
        sent = _run_async(
            send_email(
                recipient_email=recipient_email,
                subject=subject,
                body=body,
                html_content=html_content,
            )
        )
        if not sent:
            raise RuntimeError("Email provider returned unsuccessful status")
        logger.info("Email task completed", extra={"recipient_email": recipient_email})
        return True
    except Exception as exc:
        retry_count = int(self.request.retries)
        if retry_count >= EMAIL_MAX_RETRIES:
            record_dead_letter.delay(
                failed_task=self.name,
                payload=payload,
                error_message=str(exc),
                retries=retry_count,
            )
            logger.exception("Email task exhausted retries", extra={"recipient_email": recipient_email})
            return False

        delay_seconds = _retry_delay(retry_count)
        logger.warning(
            "Retrying email task",
            extra={
                "recipient_email": recipient_email,
                "retry": retry_count + 1,
                "countdown_seconds": delay_seconds,
            },
        )
        try:
            raise self.retry(exc=exc, countdown=delay_seconds)
        except MaxRetriesExceededError:
            record_dead_letter.delay(
                failed_task=self.name,
                payload=payload,
                error_message=str(exc),
                retries=retry_count,
            )
            logger.exception("Email task failed with MaxRetriesExceededError")
            return False


@celery_app.task(bind=True, name="send_websocket_notification", max_retries=WEBSOCKET_MAX_RETRIES)
def send_websocket_notification(self, user_id: int, message: Dict[str, Any]) -> bool:
    """Dispatch websocket messages asynchronously with retry/backoff."""
    payload = {"user_id": user_id, "message": message}
    try:
        _run_async(notification_manager.send_personal_message(user_id=user_id, message=message))
        logger.info("Websocket notification task completed", extra={"user_id": user_id})
        return True
    except Exception as exc:
        retry_count = int(self.request.retries)
        if retry_count >= WEBSOCKET_MAX_RETRIES:
            record_dead_letter.delay(
                failed_task=self.name,
                payload=payload,
                error_message=str(exc),
                retries=retry_count,
            )
            logger.exception("Websocket task exhausted retries", extra={"user_id": user_id})
            return False

        delay_seconds = _retry_delay(retry_count)
        logger.warning(
            "Retrying websocket notification task",
            extra={
                "user_id": user_id,
                "retry": retry_count + 1,
                "countdown_seconds": delay_seconds,
            },
        )
        try:
            raise self.retry(exc=exc, countdown=delay_seconds)
        except MaxRetriesExceededError:
            record_dead_letter.delay(
                failed_task=self.name,
                payload=payload,
                error_message=str(exc),
                retries=retry_count,
            )
            logger.exception("Websocket task failed with MaxRetriesExceededError")
            return False


def enqueue_email_task(
    recipient_email: str,
    subject: str,
    body: str,
    html_content: Optional[str] = None,
) -> None:
    """Send an email without blocking the API response.

    With a Celery worker: queue the Celery task. Without one (default): run in
    the background in-process, retrying up to BACKGROUND_MAX_ATTEMPTS times.
    """
    try:
        if celery_worker_enabled():
            dispatch_task(
                send_async_email,
                recipient_email=recipient_email,
                subject=subject,
                body=body,
                html_content=html_content,
            )
        else:
            schedule_background(
                "send_async_email",
                lambda: _deliver_email(recipient_email, subject, body, html_content),
                log_context={"recipient_email": recipient_email, "subject": subject},
            )
    except Exception:
        logger.exception(
            "Failed to enqueue email task",
            extra={"recipient_email": recipient_email, "subject": subject},
        )


def enqueue_websocket_task(user_id: int, message: Dict[str, Any]) -> None:
    """Push a websocket notification without blocking the API response (same modes as enqueue_email_task)."""
    try:
        if celery_worker_enabled():
            dispatch_task(send_websocket_notification, user_id=user_id, message=message)
        else:
            schedule_background(
                "send_websocket_notification",
                lambda: _deliver_websocket(user_id, message),
                log_context={"user_id": user_id},
            )
    except Exception:
        logger.exception("Failed to enqueue websocket task", extra={"user_id": user_id})
