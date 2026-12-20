"""Service integration adapters for Supabase, WhatsApp, and Groq Summarizer."""
from .supabase_service import fetch_agent_config_from_supabase, record_outbound_call_failure, record_outbound_call_result, save_call_log_to_supabase
from .whatsapp_service import send_ziper_whatsapp, send_wabridge_whatsapp
from .summary_service import generate_call_summary

__all__ = [
    "fetch_agent_config_from_supabase",
    "save_call_log_to_supabase",
    "record_outbound_call_result",
    "record_outbound_call_failure",
    "send_ziper_whatsapp",
    "send_wabridge_whatsapp",
    "generate_call_summary",
]
