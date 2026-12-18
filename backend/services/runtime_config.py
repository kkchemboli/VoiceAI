"""Runtime-editable configuration persisted in Redis.

The environment holds secrets and must never be mutated from an API endpoint.
Values an administrator may change at runtime (currently the Google Sheet URL)
live in Redis instead, because a JSON file on a container filesystem is not
shared between replicas and does not survive a rebuild.

Precedence: the Redis-stored value wins when present; the environment
(settings.google_sheet_url) is only the fallback for a fresh deployment where
no admin has saved a URL yet. The previous env-first order made admin saves
silently ineffective on the Celery worker (a separate process whose env still
held the file value) while the API process, whose os.environ the save mutated,
kept showing the new URL -- the UI and the importer diverged.
"""

import asyncio
import logging

import redis

from core.config import settings

logger = logging.getLogger("voice-agent")

SHEET_URL_KEY = "config:google_sheet_url"

# decode_responses=True: every value here is text. The RAG index cache needs a
# separate bytes-mode client because it stores raw float32. Short socket
# timeouts (matching distributed_lock) so a hung Redis fails fast in a thread
# instead of parking it indefinitely.
_redis = redis.from_url(
    settings.redis_url,
    decode_responses=True,
    socket_connect_timeout=2,
    socket_timeout=2,
)

_warned = False


def _warn_once(message: str) -> None:
    """Redis problems here are degraded, not fatal: never fail a call over it."""
    global _warned
    if not _warned:
        _warned = True
        logger.warning("runtime config: %s", message)


def _get_sync() -> str:
    try:
        return _redis.get(SHEET_URL_KEY) or ""
    except Exception as e:
        _warn_once(f"Redis unavailable, sheet URL falls back to env ({type(e).__name__}: {e})")
        return ""


def _set_sync(url: str) -> None:
    try:
        _redis.set(SHEET_URL_KEY, url)
    except Exception as e:
        _warn_once(f"could not persist sheet URL ({type(e).__name__}: {e})")


async def get_sheet_url() -> str:
    """Return the Google Sheet URL: runtime-saved Redis value first, then env."""
    stored = await asyncio.to_thread(_get_sync)
    if stored:
        return stored
    return settings.google_sheet_url or ""


async def set_sheet_url(url: str) -> None:
    """Persist the Google Sheet URL in Redis (shared by every process)."""
    await asyncio.to_thread(_set_sync, url)
    logger.info("Google Sheet URL updated in runtime config")
