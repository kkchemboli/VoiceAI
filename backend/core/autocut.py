import asyncio
import logging
import time

from core.livekit_rooms import delete_room
from core.outbound_lifecycle import FailureCode

logger = logging.getLogger("voice-agent")


async def hang_up_call(
    ctx,
    session,
    autocut_triggered: list,
    reason: str,
    failure_code: str | None = None,
    on_hangup=None,
):
    """End the call: record the outcome, close the session, delete the room.

    `on_hangup` runs BEFORE `session.aclose()`, and that ordering is the whole
    reason it exists. Closing the session fires the shutdown callbacks, and one
    of them (`send_summary` in agent.py) finalises the row as "success". A cutoff
    that is really a failure -- the max-duration ceiling, or an inactivity
    timeout -- has to be written to the database while the session is still open,
    or the shutdown callback overwrites it with success a moment later and the
    call is retried by nobody.

    `failure_code` is the reason code handed to `on_hangup`; None means "this is
    a normal ending", which is the natural goodbye, the callee hanging up, and
    the assistant's closing line.
    """
    if autocut_triggered[0]:
        return

    autocut_triggered[0] = True
    logger.info(f"AUTOCUT: {reason}. Ending call.")

    if on_hangup is not None:
        try:
            await on_hangup(failure_code)
        except Exception as e:
            logger.error(f"Could not record the call outcome before hangup: {e}")

    try:
        await session.aclose()
    except Exception as e:
        logger.warning(f"Could not close agent session during hangup: {e}")

    await delete_room(ctx.room.name)


async def autocut_monitor(
    ctx,
    session,
    last_user_speech_time: list,
    autocut_triggered: list,
    agent_is_speaking: list,
    user_is_speaking: list,
    timeout_seconds: int = 60,
    max_call_seconds: int | None = 0,
    call_started_at: float | None = None,
    on_hangup=None,
):
    """End the call on user inactivity, or at the hard duration ceiling.

    Two different deadlines with two different meanings:

    * inactivity -- nobody has said anything for `timeout_seconds`. The
      conversation is over, so a retry is worth making.
    * max duration -- `max_call_seconds` since the call was answered. This is a
      hard ceiling, not a natural ending: past it the call is cut off, so the
      row is written as a failure (`max_duration`) and is eligible for a retry
      under the normal backoff. Reporting it as success would make an
      over-running call look like a clean one.

    Both go through `hang_up_call` with a `failure_code`, so the outcome is
    written before the shutdown callback can relabel it.
    """
    started_at = call_started_at if call_started_at is not None else time.monotonic()

    while ctx.room.isconnected():
        await asyncio.sleep(5)

        if autocut_triggered[0]:
            continue

        if max_call_seconds and max_call_seconds > 0:
            elapsed = time.monotonic() - started_at
            if elapsed >= max_call_seconds:
                logger.warning(
                    f"AUTOCUT: call reached the {max_call_seconds}s ceiling "
                    f"({int(elapsed)}s elapsed). Ending call as a failed, "
                    "retryable attempt."
                )
                await hang_up_call(
                    ctx,
                    session,
                    autocut_triggered,
                    f"max call duration ({max_call_seconds}s) reached",
                    failure_code=FailureCode.MAX_DURATION,
                    on_hangup=on_hangup,
                )
                continue

        if agent_is_speaking[0] or user_is_speaking[0]:
            continue

        idle_seconds = time.monotonic() - last_user_speech_time[0]
        if idle_seconds >= timeout_seconds:
            logger.info(
                f"AUTOCUT: {int(idle_seconds)}s user inactivity. Ending call."
            )
            await hang_up_call(
                ctx,
                session,
                autocut_triggered,
                "inactivity timeout",
                failure_code=FailureCode.INACTIVITY,
                on_hangup=on_hangup,
            )
