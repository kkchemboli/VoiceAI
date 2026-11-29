"""Wake the outbound dispatcher from processes that are not Celery workers.

Importing services.celery_worker would start a worker health server and switch logging,
so the voice agent sends the task by name through a bare client instead.
"""
import logging

from celery import Celery

from core.config import settings

logger = logging.getLogger("dispatch-signal")

DISPATCH_TASK = "services.celery_worker.dispatch_pending_calls"

_client = Celery("dispatch-signal", broker=settings.redis_url)


def request_dispatch() -> None:
    """Ask the dispatcher to fill free lines. Never raises: a lost wake-up must not break a call."""
    try:
        _client.send_task(DISPATCH_TASK)
    except Exception as error:
        logger.error("Could not request dispatch: %s", error)
