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
    # Write failures propagate: callers must not report a save that did not
    # persist (the previous warn-only behaviour told the admin "saved" while
    # the importer kept using the old URL).
    _redis.set(SHEET_URL_KEY, url)


def _clear_sync() -> None:
    _redis.delete(SHEET_URL_KEY)


async def get_sheet_url() -> str:
    """Return the Google Sheet URL: runtime-saved Redis value first, then env."""
    stored = await asyncio.to_thread(_get_sync)
    if stored:
        logger.debug("sheet URL source: runtime config (redis)")
        return stored
    logger.debug("sheet URL source: environment fallback")
    return settings.google_sheet_url or ""


async def set_sheet_url(url: str) -> None:
    """Persist the Google Sheet URL in Redis (shared by every process).

    Raises on Redis failure so the API can report the save as failed instead
    of claiming success for a URL the importer will never see.
    """
    await asyncio.to_thread(_set_sync, url)
    logger.info("Google Sheet URL updated in runtime config")


async def clear_sheet_url() -> None:
    """Remove the runtime-saved URL, falling back to the env value (if any).

    This is the explicit escape hatch from a stale admin-saved URL pinning
    precedence over a corrected deployment env value.
    """
    await asyncio.to_thread(_clear_sync)
    logger.info("Runtime Google Sheet URL cleared; env fallback applies")
