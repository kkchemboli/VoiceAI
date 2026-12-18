"""Failure taxonomy for outbound calls.

Three independent writers decide that a call failed -- the dial task, the voice
agent, and the dispatcher sweep -- and all three must agree on the status and
failure_code values they write. Those values are defined here (CallStatus /
FailureCode) so a typo fails loudly instead of creating a status nothing reads.
error_message stays as the human-readable reason; failure_code is what code
reads, so a wording change cannot silently turn a retryable failure into a
permanent one or the reverse.
"""

from enum import StrEnum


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
    # Terminal SIP dial outcomes, written to status by the dial task via
    # DialFailedError (see SIP_STATUS_MAP in vobiz_outbound).
    BUSY = "busy"
    NO_ANSWER = "no_answer"
    DECLINED = "declined"
    INVALID_NUMBER = "invalid_number"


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

