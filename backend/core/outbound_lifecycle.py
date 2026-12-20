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
    """outbound_calls.failure_code values written by the voice agent's autocut
    (max duration / inactivity). Note "no_answer" above is a *status* written
    by the dial task for SIP outcomes, not a failure_code; the two columns
    share some strings by coincidence of vocabulary, not by design."""

    MAX_DURATION = "max_duration"  # cut off at the outbound max call seconds
    INACTIVITY = "inactivity"  # cut off after the caller went quiet


# Statuses a call cannot come back from. Includes the terminal SIP dial
# outcomes (busy/no_answer/declined/invalid_number), which the dial task
# writes as final rows with ended_at set.
TERMINAL_STATUSES = frozenset(
    {
        CallStatus.SUCCESS,
        CallStatus.FAILED,
        CallStatus.CANCELLED,
        CallStatus.BUSY,
        CallStatus.NO_ANSWER,
        CallStatus.DECLINED,
        CallStatus.INVALID_NUMBER,
    }
)

