import datetime
import logging

from core.outbound_lifecycle import CallStatus
from prompts.inbound_prompt import DEFAULT_SYSTEM_PROMPT, DEFAULT_GREETING
from services.supabase_client import execute_query, get_supabase_client

logger = logging.getLogger("voice-agent")


async def fetch_agent_config_from_supabase():
    """Fetch system_prompt, opening_greeting, and knowledge_base from Supabase."""
    supabase = get_supabase_client()
    if not supabase:
        logger.info("Supabase not configured, using default config")
        return {
            "system_prompt": DEFAULT_SYSTEM_PROMPT,
            "opening_greeting": DEFAULT_GREETING,
            "knowledge_docs": [],
        }

    try:
        config = {
            "system_prompt": DEFAULT_SYSTEM_PROMPT,
            "opening_greeting": DEFAULT_GREETING,
            "outbound_system_prompt": "",  # Empty by default to trigger fallback
            "outbound_opening_greeting": "",
            "knowledge_docs": [],
        }

        try:
            response = await execute_query(
                supabase.table("agent_config").select("key", "value")
            )
            if response.data:
                for item in response.data:
                    key = item.get("key")
                    value = item.get("value")
                    if key in config and value:
                        config[key] = value
        except Exception as e:
            logger.error(f"Error fetching config from agent_config table: {e}")

        # `content` and `language` only. `updated_at` exists (verified
        # 2026-09-27) and is left unselected on purpose: this repo does not
        # create or migrate the table, and one unknown column fails the whole
        # PostgREST query, which would blind the agent rather than drop a field.
        knowledge_response = await execute_query(
            supabase.table("knowledge_base").select("content, language")
        )
        if knowledge_response.data:
            config["knowledge_docs"] = [
                {
                    "language": (item.get("language") or "en"),
                    "content": item["content"],
                }
                for item in knowledge_response.data
                if item.get("content")
            ]

        logger.info("Successfully fetched config from Supabase")
        return config
    except Exception as e:
        logger.error(f"Error fetching config from Supabase: {e}")
        return {
            "system_prompt": DEFAULT_SYSTEM_PROMPT,
            "opening_greeting": DEFAULT_GREETING,
            "knowledge_docs": [],
        }


async def save_call_log_to_supabase(
    user_phone: str,
    customer_name: str,
    summary: str,
    duration: str,
    is_booked: bool,
    room_name: str,
):
    """Save call log record to Supabase call_logs table."""
    sb = get_supabase_client()
    if not sb:
        return

    try:
        await execute_query(
            sb.table("call_logs").insert(
                {
                    "phone_number": user_phone or "",
                    "customer_name": customer_name or "",
                    "summary": summary,
                    "duration": duration,
                    "status": "booked" if is_booked else "completed",
                    "metadata": {"room_name": room_name},
                }
            )
        )
        logger.info("Call log saved to Supabase")
    except Exception as e:
        logger.error(f"Error saving call log to Supabase: {e}")

async def record_outbound_call_failure(call_id: str, failure_code: str, error_message: str = "") -> bool:
    """Mark an answered outbound call failed (e.g. autocut ceiling/inactivity).

    Guarded on the live statuses, same as the success writer, so whichever
    writer lands first wins and a cutoff can never be relabelled success by
    the shutdown callback afterwards. Returns True when this caller won.
    """
    if not call_id:
        return False
    sb = get_supabase_client()
    if not sb:
        return False

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    response = await execute_query(
        sb.table("outbound_calls")
        .update(
            {
                "status": CallStatus.FAILED,
                "failure_code": str(failure_code),
                "error_message": error_message or str(failure_code),
                "ended_at": now,
            }
        )
        .eq("id", call_id)
        .in_("status", [CallStatus.CALLING, CallStatus.ANSWERED])
        .select("id")
    )
    return bool(getattr(response, "data", None))


async def record_outbound_call_result(call_id: str) -> None:
    """Mark an answered outbound call finished. Guarded so it never overwrites a dial failure."""
    sb = get_supabase_client()
    if not sb:
        return

    await execute_query(
        sb.table("outbound_calls")
        .update({"status": CallStatus.SUCCESS, "ended_at": datetime.datetime.now(datetime.timezone.utc).isoformat()})
        .eq("id", call_id)
        .in_("status", [CallStatus.CALLING, CallStatus.ANSWERED])
    )
