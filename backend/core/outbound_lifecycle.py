"""Failure taxonomy and retry arithmetic for outbound calls.

Three independent writers decide that a call failed -- the dial task, the voice
agent, and the reaper -- and all three must agree on which failures are worth
another attempt and how long to wait. That agreement lives here rather than in
any one of them.

The taxonomy replaces free-text error_message as the thing a retry decision is
made from. error_message stays as the human-readable reason; failure_code is what
code reads, so a wording change cannot silently turn a retryable failure into a
permanent one or the reverse.
"""

import datetime
import random
from enum import StrEnum
from typing import Callable, Optional

from core.config import settings


class CallStatus(StrEnum):
    """outbound_calls.status values. The single definition; writers must use
    these members instead of raw strings so a typo fails at import/run time
    rather than silently creating a status nothing reads."""

    PENDING = "pending"
    DIALING = "dialing"
    CALLING = "calling"
    ANSWERED = "answered"
    QUEUED = "queued"
    EXPIRED = "expired"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"


class FailureCode(StrEnum):
    """outbound_calls.failure_code values (see RETRYABLE_FAILURE_CODES)."""

    DIAL_ERROR = "dial_error"  # the SIP invite could not be placed
    NO_ANSWER = "no_answer"  # rung for 30s with nobody picking up
    AGENT_JOIN_FAILED = "agent_join_failed"  # invite existed, no agent joined
    REAPED_DIALING = "reaped_dialing"  # worker died before anything reported
    REAPED_CALLING = "reaped_calling"  # worker died mid-call, no log written
    MAX_DURATION = "max_duration"  # cut off at MAX_CALL_SECONDS
    INACTIVITY = "inactivity"  # cut off after the caller went quiet


# Failures that mean "try this number again later". All of them happen before or
# during a call that the callee either never joined or was cut out of, never a
# conversation that reached a natural end.
RETRYABLE_FAILURE_CODES = frozenset(FailureCode)

TERMINAL_STATUSES = frozenset(
    {CallStatus.SUCCESS, CallStatus.FAILED, CallStatus.CANCELLED}
)


def retry_delay_seconds(
    attempt_count: int,
    jitter: Optional[Callable[[float, float], float]] = None,
) -> Optional[int]:
    """Seconds to wait before the next dial, or None when the budget is spent.

    `attempt_count` counts dials already made, not retries: the claim increments
    it, so after the first failed dial it is 1 and the first backoff applies.
    That keeps one budget across every writer -- a call reaped after two dials
    has one attempt left regardless of who noticed.

    The jitter is additive and one-sided. It exists to keep a campaign that
    failed together from retrying together, not to change the operator's
    configured minimum delay.
    """
    if attempt_count <= 0:
        return None
    if attempt_count >= settings.max_dial_attempts:
        return None

    backoffs = settings.retry_backoff_seconds
    if not backoffs:
        return None

    # The last configured delay repeats if the budget is raised past the list.
    delay = backoffs[min(attempt_count - 1, len(backoffs) - 1)]
    jitter_seconds = settings.retry_jitter_seconds
    if jitter_seconds > 0:
        pick = jitter or random.uniform
        delay += pick(0, jitter_seconds)
    return int(delay)


def next_attempt_at(
    failure_code: str | FailureCode,
    attempt_count: int,
    now: Optional[datetime.datetime] = None,
    jitter: Optional[Callable[[float, float], float]] = None,
) -> Optional[str]:
    """ISO timestamp for the next dial, or None when this failure is final.

    Nothing here clamps the result into the calling window. The dispatcher is
    already window-gated, so a retry that comes due at 21:00 simply waits in
    "failed" until the window opens at 08:00 and is requeued by the first beat
    after that. Moving the timestamp would lie about when the retry became due.
    """
    if failure_code not in RETRYABLE_FAILURE_CODES:
        return None

    delay = retry_delay_seconds(attempt_count, jitter=jitter)
    if delay is None:
        return None

    base = now or datetime.datetime.now(datetime.timezone.utc)
    return (base + datetime.timedelta(seconds=delay)).isoformat()
