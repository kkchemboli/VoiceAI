import logging
import os
import time
from fastapi import FastAPI, HTTPException, Body, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from pydantic import BaseModel
from typing import List, Optional
import datetime
import asyncio
from services.calendar_api import Calendar, CalComCalendar
from services.celery_worker import app as celery_app
from services.dispatch_signal import request_dispatch
from services.whatsapp_service import send_ziper_whatsapp
from services.supabase_client import execute_query, get_supabase_client
from services.runtime_config import clear_sheet_url, get_sheet_url, set_sheet_url
from services.bulk_dialer import probe_sheet_url
from utils.distributed_lock import BULK_IMPORT_LOCK, is_lock_held, redis_client
from utils.normalizers import is_valid_indian_mobile, normalize_phone_e164
from core.config import settings
from core.outbound_lifecycle import CallStatus
from core.observability import (
    celery_task_headers,
    configure_logging,
    configure_otel,
    current_otel_context,
    init_sentry,
    metrics,
    new_correlation_id,
    observe_request,
    request_id_context,
    service_context,
    set_correlation,
    start_span,
)
import sys
import json
from dotenv import load_dotenv

load_dotenv()

configure_logging("api")
configure_otel("api")
init_sentry("api")
logger = logging.getLogger("voice-backend")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Initialize services
    app.state.startup_complete = False
    logger.info("Initializing backend services...")
    try:
        if calendar_service is None:
            logger.error("CAL_API_KEY not configured; calendar service unavailable (readiness will report not_ready).")
        elif hasattr(calendar_service, 'initialize'):
            await calendar_service.initialize()
            app.state.startup_complete = True
            logger.info("Services initialized successfully.")
    except Exception as e:
        logger.error(f"Failed to initialize services: {e}")
        
    yield
    
    # Shutdown: Clean up resources
    logger.info("Shutting down backend services...")
    # Add any explicit cleanup for database connections or sessions here
    logger.info("Shutdown complete.")

app = FastAPI(title="Voice Agent API", lifespan=lifespan)


@app.middleware("http")
async def request_observability(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or new_correlation_id()
    request_token = request_id_context.set(request_id)
    service_token = service_context.set("api")
    started = time.perf_counter()
    response = None
    try:
        with start_span(
            "http.request",
            {"http.request.method": request.method, "url.path": request.url.path},
        ) as span:
            response = await call_next(request)
            if span is not None:
                span.set_attribute("http.response.status_code", response.status_code)
        return response
    except Exception:
        metrics.increment("http_requests_5xx_total")
        raise
    finally:
        duration_ms = (time.perf_counter() - started) * 1000
        if response is not None:
            # Low-cardinality metric label: the matched FastAPI route template
            # (e.g. "/api/knowledge/{filename}") instead of the raw request path,
            # which would otherwise explode label cardinality with per-request IDs.
            route = getattr(request.scope.get("route"), "path", None)
            observe_request(request.method, route or request.url.path, response.status_code, duration_ms)
            response.headers["X-Request-ID"] = request_id
            trace_id, _ = current_otel_context()
            response.headers["X-Trace-ID"] = trace_id if trace_id != "-" else request_id
        request_id_context.reset(request_token)
        service_context.reset(service_token)


async def _redis_health() -> tuple[bool, str]:
    """Ping Redis without blocking the event loop; used by readiness checks."""
    try:
        await asyncio.to_thread(redis_client.ping)
        return True, "ok"
    except Exception as exc:
        logger.warning("Redis readiness check failed: %s", exc)
        return False, "unreachable"


@app.get("/health/live")
async def liveness_check():
    """Confirm that the API process is running and able to serve requests."""
    return {"status": "ok"}


@app.get("/health/ready")
async def readiness_check():
    """Report whether startup dependencies have completed initialization."""
    startup_complete = getattr(app.state, "startup_complete", False)
    redis_ok, redis_status = await _redis_health()
    ready = startup_complete and redis_ok
    payload = {
        "status": "ready" if ready else "not_ready",
        "dependencies": {
            "calendar": "initialized" if startup_complete else "initializing",
            "supabase": "configured" if SUPABASE_URL and SUPABASE_KEY else "optional_or_unconfigured",
            "redis": redis_status,
        },
    }
    if not ready:
        return JSONResponse(status_code=503, content=payload)
    return payload


# Enable CORS for frontend development
cors_origins = list(settings.cors_allowed_origins)
cors_allow_all = cors_origins == ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if cors_allow_all else cors_origins,
    allow_credentials=not cors_allow_all,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Supabase Setup
SUPABASE_URL = settings.supabase_url
SUPABASE_KEY = settings.supabase_key

supabase = get_supabase_client()
if supabase:
    logger.info("Connected to Supabase")
else:
    logger.info("Supabase not configured or unavailable")

# Calendar Service Setup
timezone = settings.timezone
cal_api_key = settings.cal_api_key

from prompts import (
    DEFAULT_GREETING,
    DEFAULT_OUTBOUND_GREETING,
    DEFAULT_SYSTEM_PROMPT,
    OUTBOUND_SYSTEM_PROMPT,
)

DEFAULT_PROMPT = DEFAULT_SYSTEM_PROMPT
DEFAULT_OUTBOUND_PROMPT = OUTBOUND_SYSTEM_PROMPT


cal_api_key = settings.cal_api_key
cal_event_id = settings.cal_event_id

if cal_api_key:
    calendar_service = CalComCalendar(
        api_key=cal_api_key, timezone=timezone, event_id=cal_event_id
    )
else:
    # Deferred failure: the API still boots (health/readiness report the
    # problem) instead of dying at import for every endpoint.
    logger.error("CAL_API_KEY is not configured; calendar endpoints will be unavailable and readiness will report not_ready.")
    calendar_service = None


# Models and Schemas


class ConfigUpdate(BaseModel):
    system_prompt: Optional[str] = None
    opening_greeting: Optional[str] = None
    outbound_system_prompt: Optional[str] = None
    outbound_opening_greeting: Optional[str] = None


class KnowledgeUpdate(BaseModel):
    content: str


class CallRequest(BaseModel):
    phone_number: str


class BatchCallRequest(BaseModel):
    phone_numbers: List[str]

class SheetUrlUpdate(BaseModel):
    url: str


# WhatsApp caps a message at 4096 characters.
ALERT_MESSAGE_MAX_CHARS = 4000


@app.post("/internal/alerts")
async def relay_alerts(payload: dict = Body(...)):
    """Alertmanager webhook: send firing and resolved alerts to DEFAULT_TRANSFER_NUMBER over Ziper.

    Under /internal, not /api, so the frontend proxy (which forwards only /api/) never exposes it.
    A failed send returns 502 so Alertmanager retries the notification.
    """
    lines = []
    for alert in payload.get("alerts", []):
        labels, notes = alert.get("labels", {}), alert.get("annotations", {})
        head = f"[{alert.get('status', 'firing').upper()}] {labels.get('alertname', 'alert')} ({labels.get('severity', '-')})"
        lines.append("\n".join(x for x in (head, notes.get("summary"), notes.get("description")) if x))
    if not lines:
        return {"sent": 0}
    message = "\n\n".join(lines)[:ALERT_MESSAGE_MAX_CHARS]
    if not await send_ziper_whatsapp(settings.default_transfer_number, message):
        raise HTTPException(status_code=502, detail="WhatsApp alert not delivered")
    return {"sent": len(lines)}


def _validated_phone(raw: str) -> str | None:
    """Normalize + validate a manually entered number, or None if invalid."""
    cleaned = normalize_phone_e164(raw)
    return cleaned if is_valid_indian_mobile(cleaned) else None


@app.post("/api/outbound/call")
async def trigger_outbound_call(request: CallRequest):
    """Persist a single outbound call for the dispatcher to dial."""
    if not supabase:
        raise HTTPException(status_code=503, detail="Supabase is required for queued outbound calls")
    phone_number = _validated_phone(request.phone_number)
    if phone_number is None:
        raise HTTPException(status_code=422, detail=f"Invalid phone number: {request.phone_number!r}. Enter a 10-digit Indian mobile number.")
    try:
        response = await execute_query(
            supabase.table("outbound_calls").insert({
                "phone_number": phone_number,
                "status": CallStatus.PENDING,
            })
        )
        call_record_id = response.data[0]["id"]
        set_correlation(call_id=str(call_record_id))
        # dispatch_pending_calls is the only producer of dial tasks; it dials this row once a line is free.
        request_dispatch()
        return {"success": True, "call_id": call_record_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/outbound/batch")
async def trigger_batch_calls(request: BatchCallRequest):
    """Persist multiple outbound calls for the dispatcher to dial.

    Every number is validated (and duplicates within the payload dropped)
    before anything is inserted, so a bad entry rejects the whole batch
    with a 422 instead of stranding earlier rows. If an insert still fails
    mid-batch, already-inserted rows are dispatched before the error.
    """
    if not supabase:
        raise HTTPException(status_code=503, detail="Supabase is required for queued outbound calls")
    cleaned_numbers: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    for raw in request.phone_numbers:
        cleaned = _validated_phone(raw)
        if cleaned is None:
            invalid.append(str(raw))
        elif cleaned not in seen:
            seen.add(cleaned)
            cleaned_numbers.append(cleaned)
    if invalid:
        shown = ", ".join(repr(x) for x in invalid[:5])
        raise HTTPException(
            status_code=422,
            detail=f"Invalid phone number(s): {shown}. Each entry must be a 10-digit Indian mobile number; nothing was queued.",
        )
    call_ids = []
    try:
        for phone_number in cleaned_numbers:
            response = await execute_query(
                supabase.table("outbound_calls").insert({
                    "phone_number": phone_number,
                    "status": CallStatus.PENDING,
                })
            )
            call_ids.append(response.data[0]["id"])
    except Exception as e:
        if call_ids:
            request_dispatch()
        raise HTTPException(status_code=500, detail=str(e))
    request_dispatch()
    return {"success": True, "call_ids": call_ids, "count": len(call_ids)}


@app.get("/api/outbound/queue")
async def get_outbound_queue():
    """Get the status of outbound calls"""
    if supabase:
        try:
            response = await execute_query(
                supabase.table("outbound_calls")
                .select("*")
                .order("created_at", desc=True)
                .limit(20)
            )
            transformed = []
            for item in response.data:
                transformed.append({
                    "id": str(item["id"]),
                    "phone": item["phone_number"],
                    "status": item["status"],
                    "timestamp": item["created_at"],
                    "error": item.get("error_message")
                })
            return transformed
        except Exception as e:
            logger.exception("Error fetching outbound queue from Supabase")
            return []

    # Fallback when Supabase is not available
    return []


@app.post("/api/outbound/bulk-dial")
async def trigger_bulk_dialer():
    """Enqueue the campaign lead import, which inserts leads as pending rows for the dispatcher."""
    if not await get_sheet_url():
        raise HTTPException(
            status_code=400,
            detail="GOOGLE_SHEET_URL is not configured. Set it from the admin panel or provide GOOGLE_SHEET_URL in the .env file.",
        )
    if is_lock_held(redis_client, BULK_IMPORT_LOCK):
        raise HTTPException(status_code=409, detail="A bulk import is already running.")
    task = celery_app.send_task(
        "services.celery_worker.import_campaign_leads",
        headers=celery_task_headers(),
    )
    return {"success": True, "task_id": task.id, "message": "Campaign lead import enqueued in background."}


@app.post("/api/config/sheet-url")
async def update_sheet_url(update: SheetUrlUpdate):
    """Save the GOOGLE_SHEET_URL to runtime config (never mutates .env).

    Validates by actually fetching the CSV export once, so a bad link or a
    sheet that is not shared publicly fails here with a usable message
    instead of later, inside the Celery import task.
    """
    url = update.url.strip()
    if not url.startswith("https://docs.google.com/spreadsheets/"):
        raise HTTPException(
            status_code=400,
            detail="Only Google Sheets URLs are allowed (https://docs.google.com/spreadsheets/...).",
        )

    ok, message = await probe_sheet_url(url)
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    try:
        await set_sheet_url(url)
    except Exception as e:
        logger.error(f"Could not persist sheet URL: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=503,
            detail="Sheet URL validated but could not be saved (runtime config store unavailable). Nothing was changed; try again once it is back.",
        )
    return {"status": "success", "message": "Google Sheet URL updated and saved."}


@app.delete("/api/config/sheet-url")
async def delete_sheet_url():
    """Clear the runtime-saved sheet URL so the deployment env value applies."""
    try:
        await clear_sheet_url()
    except Exception as e:
        logger.error(f"Could not clear sheet URL: {type(e).__name__}: {e}")
        raise HTTPException(status_code=503, detail="Runtime config store unavailable; sheet URL was not cleared.")
    return {"status": "success", "message": "Saved Google Sheet URL cleared; the environment value (if any) now applies."}


@app.get("/api/knowledge/status")
async def get_knowledge_status():
    """Report what the agent will actually retrieve from.

    This used to list .txt/.pdf files in the backend directory. Those are gone,
    so it always returned an empty list while looking like a working feature.
    It now reports the Supabase rows that are the real source of truth.

    sheet_url stays in this response because outboundService.getSheetUrl() reads
    it from here. The Sheet is the outbound call list, not knowledge, so that
    coupling is wrong -- but moving it is a frontend contract change, not dead
    code removal.
    """
    if not supabase:
        raise HTTPException(
            status_code=503, detail="Knowledge store unavailable (Supabase not configured)"
        )

    # `language` and `content` only. `updated_at` was verified to exist and be
    # populated on 2026-09-27, so it is not selected for being unknown, but for
    # being unowned: nothing here creates or migrates this table, and PostgREST
    # fails the whole query on one unknown column, so depending on a column this
    # repo does not own would turn a table recreation into a broken endpoint.
    sources = []
    try:
        response = await execute_query(
            supabase.table("knowledge_base").select("language, content")
        )
        for row in response.data or []:
            content = row.get("content") or ""
            if not content.strip():
                continue
            sources.append(
                {
                    "language": row.get("language") or "en",
                    "characters": len(content),
                    "source": "supabase",
                }
            )
    except Exception as e:
        logger.exception("Error reading knowledge sources")
        return {
            "sources": [],
            "source_of_truth": "supabase.knowledge_base",
            "total_sources": 0,
            "sheet_url": await get_sheet_url(),
            "error": str(e),
        }

    return {
        "sources": sources,
        "source_of_truth": "supabase.knowledge_base",
        "total_sources": len(sources),
        "sheet_url": await get_sheet_url(),
    }


    # Removed: POST /api/knowledge/upload and DELETE /api/knowledge/file/{name}.
    # Both existed only to manage local TXT/PDF files, and knowledge now lives
    # exclusively in Supabase (see GET/POST /api/knowledge below), so they had
    # no reader left. Uploads reported success while writing to an ephemeral
    # container filesystem nothing consulted.
    #
    # The delete endpoint was worse than dead: it accepted any bare filename in
    # the backend directory with no extension allowlist, and the API is proxied
    # unauthenticated through frontend/nginx.conf on a published port. So
    # DELETE /api/knowledge/file/main.py removed the API's own entrypoint, and
    # with restart: unless-stopped the container could not come back. Removed
    # rather than patched, since the capability it provided is gone.


@app.get("/api/config")
async def get_config():
    """Fetch agent configuration (system prompt and opening greeting)"""
    config = {
        "system_prompt": DEFAULT_PROMPT,
        "opening_greeting": DEFAULT_GREETING,
        "outbound_system_prompt": DEFAULT_OUTBOUND_PROMPT,
        "outbound_opening_greeting": DEFAULT_OUTBOUND_GREETING,
    }
    
    if not supabase:
        return config

    try:
        response = await execute_query(
            supabase.table("agent_config").select("key", "value")
        )

        if response.data:
            for item in response.data:
                key = item.get("key")
                value = item.get("value")
                if key in config:
                    config[key] = value

        return config
    except Exception as e:
        logger.exception("Error fetching config")
        config["error"] = str(e)
        return config


@app.post("/api/config")
async def update_config(config: ConfigUpdate):
    """Update agent configuration"""
    if not supabase:
        raise HTTPException(status_code=503, detail="Supabase not configured")

    try:
        updates = []
        if config.system_prompt is not None:
            updates.append({"key": "system_prompt", "value": config.system_prompt})
        if config.opening_greeting is not None:
            updates.append({"key": "opening_greeting", "value": config.opening_greeting})
        if config.outbound_system_prompt is not None:
            updates.append({"key": "outbound_system_prompt", "value": config.outbound_system_prompt})
        if config.outbound_opening_greeting is not None:
            updates.append({"key": "outbound_opening_greeting", "value": config.outbound_opening_greeting})

        for item in updates:
            await execute_query(supabase.table("agent_config").upsert(item))

        return {"status": "success", "message": "Configuration updated"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/logs")
async def get_logs(page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=500)):
    """Fetch call logs with pagination"""
    if not supabase:
        return {"data": [], "total": 0}

    try:
        start = (page - 1) * page_size
        end = start + page_size - 1
        response = await execute_query(
            supabase.table("call_logs")
            .select("*", count="exact")
            .order("created_at", desc=True)
            .range(start, end)
        )
        transformed = []
        for log in response.data:
            created = datetime.datetime.fromisoformat(
                log["created_at"].replace("Z", "+00:00")
            )
            transformed.append(
                {
                    "id": log["id"],
                    "date": created.strftime("%Y-%m-%d"),
                    "time": created.strftime("%I:%M %p"),
                    "phone": log.get("phone_number", ""),
                    "customer": log.get("customer_name", ""),
                    "summary": log.get("summary", ""),
                    "duration": log.get("duration", ""),
                    "status": log.get("status", "completed"),
                    "transcript": log.get("transcript", ""),
                }
            )
        return {"data": transformed, "total": response.count}
    except Exception as e:
        logger.exception("Error fetching logs")
        return {"data": [], "total": 0}


@app.get("/api/appointments")
async def get_appointments(year: int = None, month: int = None):
    """Fetch confirmed appointments from the calendar"""
    logger = logging.getLogger("calendar-api")

    if year is not None and month is not None:
        target_date = datetime.datetime(year, month, 1, tzinfo=datetime.timezone.utc)
    else:
        target_date = datetime.datetime.now(datetime.timezone.utc)

    start_time = target_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end_time = (start_time + datetime.timedelta(days=32)).replace(day=1)

    if calendar_service is None:
        return []

    try:
        bookings = await calendar_service.list_bookings(
            start_time=start_time, end_time=end_time
        )
        transformed = []
        for b in bookings:
            attendees = b.get("attendees", [])
            transformed.append(
                {
                    "start": b.get("start"),
                    "attendee": {
                        "name": attendees[0].get("name", "Unknown")
                        if attendees
                        else "Unknown",
                        "phone": attendees[0].get("phoneNumber", "")
                        if attendees
                        else "",
                    },
                    "seats_booked": len(attendees),
                }
            )
        logger.info(f"Fetched {len(transformed)} bookings from Cal.com")
        return transformed
    except Exception as e:
        logger.error(f"Error fetching appointments from Cal.com: {e}")
        return []


@app.get("/api/knowledge")
async def get_knowledge(lang: str = "en"):
    """Fetch knowledge base content.

    Supabase is the only knowledge store. There is no local file mirror: it used
    to be written on every save and read as a fallback, which meant the agent
    could be serving a stale on-disk copy instead of what the admin just saved.
    """
    if not supabase:
        raise HTTPException(
            status_code=503, detail="Knowledge store unavailable (Supabase not configured)"
        )

    try:
        response = await execute_query(
            supabase.table("knowledge_base")
            .select("content")
            .eq("language", lang)
        )
        if response.data and len(response.data) > 0:
            return {"content": response.data[0]["content"]}
        return {"content": ""}
    except Exception as e:
        logger.exception("Error fetching knowledge")
        return {"content": "", "error": str(e)}


@app.post("/api/knowledge/{lang}")
async def update_knowledge(lang: str, data: KnowledgeUpdate):
    """Update knowledge base content in Supabase.

    Takes effect for the next call: the agent reconciles its index against
    Supabase on entry, so no restart or cache purge is needed.
    """
    if not supabase:
        raise HTTPException(
            status_code=503, detail="Knowledge store unavailable (Supabase not configured)"
        )

    try:
        await execute_query(
            supabase.table("knowledge_base").upsert(
                {"language": lang, "content": data.content}, on_conflict="language"
            )
        )
        return {
            "status": "success",
            "message": f"Knowledge base ({lang}) updated; live on the next call.",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



if __name__ == "__main__":
    import uvicorn

    # Disable reload for maximum stability on Windows during testing
    uvicorn.run(
        "main:app", 
        host="0.0.0.0", 
        port=8000, 
        reload=False
    )
