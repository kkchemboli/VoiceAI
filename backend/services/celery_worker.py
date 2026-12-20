import asyncio
import datetime
import logging
import os
import pytz
from celery import Celery, signals
from dotenv import load_dotenv

from services.supabase_client import get_supabase_client
from services.bulk_dialer import run_bulk_dialer
from services.vobiz_outbound import DialFailedError, NoAgentAvailableError, NotDialedError, make_outbound_call
from core.config import settings
from core.outbound_lifecycle import CallStatus
from core.observability import (
    attach_otel_context,
    celery_task_headers,
    configure_logging,
    configure_otel,
    correlation_context,
    detach_otel_context,
    extract_otel_context,
    init_sentry,
    metrics,
    start_health_server,
    start_span,
)
from utils.distributed_lock import (
    BULK_IMPORT_LOCK,
    BULK_IMPORT_LOCK_TTL_SECONDS,
    acquire_lock,
    redis_client,
    release_lock,
    wait_for_lock,
)

load_dotenv()

logger = logging.getLogger("celery-worker")
# celery-worker and celery-dialer share this image; SERVICE_NAME tells them apart in telemetry.
SERVICE_NAME = os.getenv("SERVICE_NAME", "celery-worker")


# Worker-only setup runs from Celery signals, not at import: the API imports this module
# to send tasks, and import-time setup used to label the API's metrics as celery-worker.
@signals.worker_init.connect
def _init_worker(**_):
    configure_logging(SERVICE_NAME)
    init_sentry(SERVICE_NAME)
    start_health_server(port=int(os.getenv("HEALTH_PORT", "9010")))


@signals.worker_process_init.connect
def _init_worker_process(**_):
    # Each forked pool process gets its own meter provider, so its own service.instance.id.
    configure_otel(SERVICE_NAME)

redis_url = settings.redis_url
app = Celery("campaign_worker", broker=redis_url)
app.conf.update(
    task_track_started=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    # Dial tasks block while the phone rings; keep them off the queue that runs import and dispatch.
    task_routes={"services.celery_worker.process_outbound_call": {"queue": "dial"}},
)

# No beat schedule: dispatch runs on events (new leads, a call or dial ending, an agent
# starting) plus one-shot follow-ups for the cases no event reports. See dispatch_pending_calls.
app.conf.timezone = 'UTC'

SUPABASE_URL = settings.supabase_url
SUPABASE_KEY = settings.supabase_key

# A call still "calling" or "answered" this long after dialed_at means a worker or
# the agent died before writing the result. Comfortably longer than any real call.
STUCK_CALL_AGE_SECONDS = 900  # 15 minutes

# The SIP plan's channel limit. Calls queued, ringing or live never exceed it.
MAX_CONCURRENT_CALLS = int(os.getenv("MAX_CONCURRENT_CALLS", "3"))
# Celery drops a dial task not started within this, and a follow-up dispatch then puts
# its row back to "pending" and dials it again. A queued row counts as a line in use, so
# keep this short: a healthy task starts within seconds.
DIAL_TASK_EXPIRES_SECONDS = 120

# Only one dispatch counts and claims lines at a time, or two runs could each fill every free line.
DISPATCH_LOCK = "dispatch:lock"
DISPATCH_LOCK_TTL_SECONDS = 60  # far longer than a run; frees the lock if a worker dies holding it
WINDOW_OPEN_KEY = "dispatch:window-open-scheduled"
try:
    IST = pytz.timezone(settings.timezone)
except Exception:
    logger.warning("Unknown timezone %r; falling back to UTC for calling window.", settings.timezone)
    IST = pytz.timezone("UTC")

supabase = get_supabase_client()


def in_calling_window() -> bool:
    """True while within the configured calling window (settings.timezone)."""
    now_local = datetime.datetime.now(IST)
    return settings.calling_window_start_hour <= now_local.hour < settings.calling_window_end_hour


@app.task(bind=True)
def import_campaign_leads(self):
    """Import leads from the campaign sheet as pending rows. dispatch_pending_calls dials them."""
    token = attach_otel_context(extract_otel_context(self.request.headers))
    try:
        with correlation_context(task_id=self.request.id):
            logger.info("Campaign lead import triggered (task_id=%s)...", self.request.id)
            metrics.increment("celery_tasks_started_total")

            lock_token = acquire_lock(redis_client, BULK_IMPORT_LOCK, BULK_IMPORT_LOCK_TTL_SECONDS)
            if lock_token is None:
                logger.info("Another bulk import is already running (task_id=%s). Skipping.", self.request.id)
                return {"imported": 0, "skipped": "already_running"}

            try:
                with start_span(
                    "celery.import_campaign_leads",
                    {"celery.task_id": self.request.id},
                ) as span:
                    call_ids = asyncio.run(run_bulk_dialer())
                    if span is not None:
                        span.set_attribute("celery.leads_imported", len(call_ids))
                if call_ids:
                    dispatch_pending_calls.delay()
                logger.info("Campaign lead import completed (task_id=%s)", self.request.id)
                return {"imported": len(call_ids)}
            except Exception as error:
                logger.exception("Campaign lead import failed (task_id=%s)", self.request.id)
                raise
            finally:
                release_lock(redis_client, BULK_IMPORT_LOCK, lock_token)
    finally:
        detach_otel_context(token)


def record_inflight_gauges() -> None:
    """Gauge calls that are dialled but have no result yet, so a crashed worker or agent is visible.

    Deliberately NOT auto-recovered. Resetting a stuck row to "pending" would
    re-dial a number that may have already connected and been transferred, so a
    stuck call is a human decision, not a retry. See SERVICE_CONTRACTS.yaml.

    Age is measured from dialed_at, falling back to created_at for rows dialled
    before that column existed.
    """
    try:
        response = (
            supabase.table("outbound_calls")
            .select("id, created_at, dialed_at")
            .in_("status", [CallStatus.CALLING, CallStatus.ANSWERED])
            .execute()
        )
    except Exception as error:
        # Observability must never take down the dispatcher.
        logger.warning("Could not read in-flight calls for gauges: %s", error)
        return

    rows = response.data or []
    metrics.record("voice_calls_inflight_total", float(len(rows)))

    now = datetime.datetime.now(datetime.timezone.utc)
    oldest = 0.0
    for row in rows:
        started = row.get("dialed_at") or row.get("created_at")
        if not started:
            continue
        try:
            stamp = datetime.datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=datetime.timezone.utc)
        oldest = max(oldest, (now - stamp).total_seconds())

    metrics.record("voice_calls_inflight_oldest_seconds", oldest)
    # Dispatch runs only on events, so the age above freezes between runs. Export when the
    # oldest one started; the alert computes its age live (time() - this) and still fires.
    metrics.record("voice_calls_inflight_oldest_started_epoch", now.timestamp() - oldest if rows else 0.0)
    if oldest > STUCK_CALL_AGE_SECONDS:
        logger.error(
            "%d call(s) dialled with no result yet; oldest is %.0fs old. These need manual "
            "inspection -- do NOT reset them to pending, that re-dials the number.",
            len(rows),
            oldest,
        )


def expire_stale_queued() -> int:
    """Put rows whose dial task Celery already dropped back to "pending"; the number never rang."""
    cutoff = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(seconds=DIAL_TASK_EXPIRES_SECONDS + 60)
    ).isoformat()
    expired = (
        supabase.table("outbound_calls")
        .update({"status": CallStatus.PENDING})
        .eq("status", CallStatus.QUEUED)
        .lt("queued_at", cutoff)
        .execute()
    ).data or []
    if expired:
        logger.warning("%d queued call(s) lost their dial task; returned to pending.", len(expired))
    return len(expired)


def count_lines_in_use() -> int:
    """Rows that can still hold a SIP line. Older ones are stuck rows (a dead worker or agent), not live calls."""
    now = datetime.datetime.now(datetime.timezone.utc)

    def since(seconds: int) -> str:
        return (now - datetime.timedelta(seconds=seconds)).isoformat()

    ringing = (
        supabase.table("outbound_calls").select("id").eq("status", CallStatus.CALLING)
        .gt("dialed_at", since(settings.outbound_ringing_timeout_seconds + 60)).execute()
    ).data or []
    live = (
        supabase.table("outbound_calls").select("id").eq("status", CallStatus.ANSWERED)
        .gt("answered_at", since(settings.outbound_max_call_seconds + 60)).execute()
    ).data or []
    return len(ringing) + len(live)


@app.task(bind=True)
def dispatch_pending_calls(self, follow_up=None, call_id=None):
    """Fill free SIP lines from the pending queue. Runs on events, never on a clock.

    Triggered by: new leads (API, import), a dial ending without an answer, an agent
    job ending, an agent starting, and the follow-ups scheduled below for what no event
    reports (window opening, a lost dial task, a call whose agent died).

    A follow-up dispatches only if what it covers happened ("expiry": a dial task was
    lost; "answered": the agent never reported call_id's end). Otherwise a follow-up
    would redial no-agent leads on its own, turning into a retry loop.
    """
    token = attach_otel_context(extract_otel_context(self.request.headers))
    try:
        with correlation_context(task_id=self.request.id):
            logger.info("Dispatch requested (task_id=%s)...", self.request.id)
            metrics.increment("celery_tasks_started_total")

            if not in_calling_window():
                schedule_window_open()
                logger.info("Outside of allowed calling window (%02d:00 - %02d:00 %s). Skipping.", settings.calling_window_start_hour, settings.calling_window_end_hour, settings.timezone)
                return {"dispatched": 0}

            if not supabase:
                logger.error("Supabase client is not initialized. Cannot dispatch calls.")
                return {"dispatched": 0}

            if follow_up == "answered":
                row = supabase.table("outbound_calls").select("status").eq("id", call_id).execute().data
                if not row or row[0]["status"] != CallStatus.ANSWERED:
                    return {"dispatched": 0}  # the agent reported the end, and its event already dispatched

            lock_token = wait_for_lock(redis_client, DISPATCH_LOCK, DISPATCH_LOCK_TTL_SECONDS, wait_seconds=30)
            if lock_token is None:
                # Another run is stuck holding the lock; this event must not be dropped.
                raise self.retry(countdown=5, max_retries=12)
            try:
                if follow_up == "expiry" and not expire_stale_queued():
                    return {"dispatched": 0}  # the dial task was not lost
                return _dispatch_locked()
            finally:
                release_lock(redis_client, DISPATCH_LOCK, lock_token)
    finally:
        detach_otel_context(token)


def _count_rows(*, statuses=None, status=None) -> int:
    """Count matching rows without fetching the full queue."""
    query = supabase.table("outbound_calls").select("id", count="exact")
    if statuses is not None:
        query = query.in_("status", statuses)
    if status is not None:
        query = query.eq("status", status)
    response = query.limit(0).execute()
    count = getattr(response, "count", None)
    if count is None:
        return len(response.data or [])
    return count


def _claim_outbound_calls(room: int) -> list:
    """Claim up to `room` eligible rows, atomically when the RPC is available.

    The RPC is the primary path. If its migration has not been applied yet, fall
    back to the previous per-row conditional claim: still safe against two
    workers starting the same call, just not a single atomic batch.
    """
    try:
        return supabase.rpc("claim_outbound_calls", {"p_limit": room}).execute().data or []
    except Exception as error:
        logger.warning("claim_outbound_calls RPC unavailable, using legacy claim: %s", error)
        rows = (
            supabase.table("outbound_calls")
            .select("id")
            .in_("status", [CallStatus.PENDING, CallStatus.EXPIRED])
            .order("created_at")
            .limit(room)
            .execute()
        ).data or []
        claimed = []
        for row in rows:
            won = (
                supabase.table("outbound_calls")
                .update({"status": CallStatus.QUEUED, "queued_at": utc_now()})
                .eq("id", row["id"])
                .in_("status", [CallStatus.PENDING, CallStatus.EXPIRED])
                .execute()
            ).data or []
            if won:
                claimed.append({"id": row["id"]})
        return claimed


def _dispatch_locked() -> dict:
    """Count free lines and claim that many rows. Caller holds DISPATCH_LOCK."""
    try:
        expire_stale_queued()
        pending_count = _count_rows(statuses=[CallStatus.PENDING, CallStatus.EXPIRED])
        queued_count = _count_rows(status=CallStatus.QUEUED)
        # A worker that crashes mid-burst leaves rows stuck in "pending".
        # This is THE backlog signal for the "last call" debuggability
        # guarantee — gauge what the dispatcher actually sees on each
        # run, so alerts measure truth, not a fabricated queue depth.
        metrics.record("voice_calls_pending_total", float(pending_count))
        metrics.record("voice_calls_queued_gauge", float(queued_count))

        record_inflight_gauges()

        room = max(0, MAX_CONCURRENT_CALLS - queued_count - count_lines_in_use())
        if room <= 0:
            logger.info("Dispatched 0 pending call(s).")
            return {"dispatched": 0}

        # Atomically claim only the next eligible calls in the DB. The RPC marks them queued
        # and returns them, so concurrent dispatchers cannot start the same call.
        claimed = _claim_outbound_calls(room)

        dispatched = 0
        for record in claimed:
            call_id = record["id"]
            task = process_outbound_call.apply_async(
                args=[call_id],
                headers=celery_task_headers(call_id=str(call_id)),
                expires=DIAL_TASK_EXPIRES_SECONDS,
            )
            # If the task is lost, no event says so: this follow-up returns the row to pending and redials it.
            dispatch_pending_calls.apply_async(kwargs={"follow_up": "expiry"}, countdown=DIAL_TASK_EXPIRES_SECONDS + 65)
            dispatched += 1
            logger.info(
                "Enqueued outbound call task (call_id=%s, task_id=%s)",
                call_id,
                task.id,
            )
        logger.info("Dispatched %d pending call(s).", dispatched)
        return {"dispatched": dispatched}
    except Exception as error:
        logger.exception("Error dispatching campaign queue: %s", error)
        return {"dispatched": 0}


def schedule_window_open() -> None:
    """Queue one dispatch for the next window opening; no event fires when the window opens."""
    now = datetime.datetime.now(IST)
    opens = now.replace(hour=settings.calling_window_start_hour, minute=0, second=5, microsecond=0)
    if now >= opens:
        opens += datetime.timedelta(days=1)
    ttl = int((opens - now).total_seconds()) + 1
    # One scheduled run is enough; later events outside the window find the key and skip.
    if redis_client.set(WINDOW_OPEN_KEY, "1", nx=True, ex=ttl):
        dispatch_pending_calls.apply_async(eta=opens)
        logger.info("Scheduled dispatch for window opening at %s", opens.isoformat())


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@app.task(
    bind=True,
    autoretry_for=(NotDialedError,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
    # The task only lives until the call is answered, so ringing time plus API slack bounds it.
    soft_time_limit=settings.outbound_ringing_timeout_seconds + 60,
    time_limit=settings.outbound_ringing_timeout_seconds + 90,
)
def process_outbound_call(self, call_id: str):
    """Claim one outbound call and dial it. Retries only when the number was never dialled."""
    if not supabase:
        raise RuntimeError("Supabase client is not initialized")

    if not in_calling_window():
        # Hand it back; the dispatch below sees the closed window and books the 08:00 run.
        supabase.table("outbound_calls").update({"status": CallStatus.PENDING}).eq("id", call_id).eq("status", CallStatus.QUEUED).execute()
        dispatch_pending_calls.delay()
        logger.info("Outside calling window, deferring (call_id=%s)", call_id)
        return {"status": "deferred", "call_id": call_id}

    try:
        response = supabase.table("outbound_calls").select("*").eq("id", call_id).limit(1).execute()
    except Exception as error:
        raise NotDialedError(str(error)) from error
    if not response.data:
        logger.warning("Outbound call record not found (call_id=%s)", call_id)
        return {"status": "missing", "call_id": call_id}

    record = response.data[0]
    if record.get("status") != CallStatus.QUEUED:
        logger.info(
            "Skipping outbound call that is no longer queued (call_id=%s, status=%s)",
            call_id,
            record.get("status"),
        )
        return {"status": "skipped", "call_id": call_id}

    try:
        claimed = (
            supabase.table("outbound_calls")
            .update({"status": CallStatus.CALLING, "dialed_at": utc_now()})
            .eq("id", call_id)
            .eq("status", CallStatus.QUEUED)
            .execute()
        )
    except Exception as error:
        raise NotDialedError(str(error)) from error
    if not claimed.data:
        logger.info("Outbound call was claimed by another worker (call_id=%s)", call_id)
        return {"status": "skipped", "call_id": call_id}

    parent_ctx = extract_otel_context(self.request.headers)
    token = attach_otel_context(parent_ctx)
    try:
        with correlation_context(call_id=str(call_id), task_id=self.request.id):
            with start_span(
                "celery.process_outbound_call",
                {"celery.task_id": self.request.id, "call.id": str(call_id)},
                context=parent_ctx,
            ) as span:
                try:
                    asyncio.run(
                        make_outbound_call(
                            record["phone_number"],
                            record.get("name", "Student"),
                            record.get("course", "our training programs"),
                            call_id=str(call_id),
                        )
                    )
                except NoAgentAvailableError as error:
                    # Every agent is full and the number never rang: back to the dispatcher, no retry used.
                    supabase.table("outbound_calls").update(
                        {"status": CallStatus.PENDING, "dialed_at": None}
                    ).eq("id", call_id).eq("status", CallStatus.CALLING).execute()
                    logger.info("No agent free, call returned to pending (call_id=%s): %s", call_id, error)
                    return {"status": "no_agent", "call_id": call_id}
                except NotDialedError as error:
                    out_of_retries = self.request.retries >= self.max_retries
                    # Hand the row back to the retry that Celery is about to schedule.
                    supabase.table("outbound_calls").update(
                        {"status": CallStatus.FAILED, "error_message": str(error)}
                        if out_of_retries
                        else {"status": CallStatus.QUEUED, "dialed_at": None}
                    ).eq("id", call_id).eq("status", CallStatus.CALLING).execute()
                    metrics.increment("voice_calls_error_total")
                    logger.warning("Outbound call not dialled (call_id=%s): %s", call_id, error)
                    if out_of_retries:
                        dispatch_pending_calls.delay()  # the line is free again
                    raise
                except DialFailedError as error:
                    supabase.table("outbound_calls").update(
                        {
                            "status": error.status,
                            "sip_status": error.sip_status,
                            "error_message": str(error),
                            "ended_at": utc_now(),
                        }
                    ).eq("id", call_id).execute()
                    dispatch_pending_calls.delay()  # the line is free again
                    logger.info("Outbound call not answered (call_id=%s, status=%s)", call_id, error.status)
                    return {"status": error.status, "call_id": call_id}
                except Exception as error:
                    # Unknown failure after the claim: the phone may have rung, so never retry.
                    supabase.table("outbound_calls").update(
                        {"status": CallStatus.FAILED, "error_message": str(error), "ended_at": utc_now()}
                    ).eq("id", call_id).execute()
                    metrics.increment("voice_calls_error_total")
                    logger.exception("Outbound call failed (call_id=%s, task_id=%s)", call_id, self.request.id)
                    dispatch_pending_calls.delay()  # the line is free again
                    raise
                if span is not None:
                    span.set_attribute("celery.task.status", "answered")
            # Guarded: on a very short call the agent may already have written the final result.
            supabase.table("outbound_calls").update(
                {"status": CallStatus.ANSWERED, "sip_status": "200", "answered_at": utc_now()}
            ).eq("id", call_id).eq("status", CallStatus.CALLING).execute()
            # The agent wakes the dispatcher when the call ends. If the agent dies first, nothing
            # does; by this time the call is past its LiveKit limit and no longer counts as a line in use.
            dispatch_pending_calls.apply_async(
                kwargs={"follow_up": "answered", "call_id": call_id},
                countdown=settings.outbound_max_call_seconds + 65,
            )
            logger.info("Outbound call answered (call_id=%s, task_id=%s)", call_id, self.request.id)
            return {"status": CallStatus.ANSWERED, "call_id": call_id}
    finally:
        detach_otel_context(token)
