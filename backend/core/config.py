"""Shared runtime configuration for the API, voice agent, and Celery services."""

import os
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv

load_dotenv()


def _optional_int(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _int_or(value: Optional[str], fallback: int) -> int:
    parsed = _optional_int(value)
    return fallback if parsed is None else parsed


def _bool_or(value: Optional[str], fallback: bool) -> bool:
    if value is None:
        return fallback
    return value.strip().lower() in {"1", "true", "yes"}


def _float_or(value: Optional[str], fallback: float) -> float:
    if not value:
        return fallback
    try:
        return float(value)
    except ValueError:
        return fallback


@dataclass(frozen=True)
class Settings:
    timezone: str
    cors_allowed_origins: tuple[str, ...]
    supabase_url: Optional[str]
    supabase_key: Optional[str]
    redis_url: str
    livekit_url: Optional[str]
    livekit_api_key: Optional[str]
    livekit_api_secret: Optional[str]
    livekit_sip_outbound_trunk_id: Optional[str]
    livekit_sip_room: str
    openai_api_key: Optional[str]
    openai_llm_model: str
    cal_api_key: Optional[str]
    cal_event_id: Optional[int]
    google_sheet_url: Optional[str]
    default_transfer_number: Optional[str]
    sarvam_api_key: Optional[str]
    sarvam_stt_model: str
    sarvam_tts_model: str
    sarvam_tts_speaker: str
    sarvam_tts_pace: float
    llm_temperature: float
    tts_temperature: float
    groq_api_key: Optional[str]
    groq_llm_model: str
    # Allowed outbound calling window, in settings.timezone.
    calling_window_start_hour: int
    calling_window_end_hour: int
    # FakeCalendar is never substituted silently: without CAL_API_KEY the
    # process fails to start unless this is explicitly enabled.
    allow_fake_calendar: bool
    cal_attendee_email_domain: str
    zipper_access_token: Optional[str]
    zipper_instance_id: Optional[str]
    wabridge_auth_key: Optional[str]
    wabridge_app_key: Optional[str]
    wabridge_device_id: Optional[str]
    wabridge_template_id: Optional[str]
    wabridge_media_type: str
    # LiveKit worker capacity. livekit-agents 1.5.x has no hard concurrency cap:
    # num_idle_processes is the size of the warm job-process pool, and load
    # beyond that is shed by CPU-based admission control at load_threshold.
    voice_num_idle_processes: int
    voice_load_threshold: float
    # LiveKit agent name – give each VM a unique name so the dispatcher
    # routes jobs only to the VM that registered that name.
    voice_agent_name: str
    # Outbound call limits, enforced by LiveKit SIP and again by the agent's own timer.
    outbound_ringing_timeout_seconds: int
    outbound_max_call_seconds: int

    @classmethod
    def from_env(cls) -> "Settings":
        origins = os.getenv(
            "CORS_ALLOWED_ORIGINS",
            "http://localhost:5173,http://localhost:3000",
        )
        window_start = _int_or(os.getenv("CALLING_WINDOW_START_HOUR"), 8)
        window_end = _int_or(os.getenv("CALLING_WINDOW_END_HOUR"), 20)
        if not (0 <= window_start < window_end <= 24):
            raise ValueError(
                f"Invalid calling window {window_start}-{window_end}: "
                "need CALLING_WINDOW_START_HOUR < CALLING_WINDOW_END_HOUR within 0..24"
            )
        return cls(
            timezone=os.getenv("TZ", "Asia/Kolkata"),
            cors_allowed_origins=tuple(origin.strip() for origin in origins.split(",") if origin.strip()),
            supabase_url=os.getenv("SUPABASE_URL"),
            supabase_key=os.getenv("SUPABASE_KEY"),
            redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            livekit_url=os.getenv("LIVEKIT_URL"),
            livekit_api_key=os.getenv("LIVEKIT_API_KEY"),
            livekit_api_secret=os.getenv("LIVEKIT_API_SECRET"),
            livekit_sip_outbound_trunk_id=os.getenv("LIVEKIT_SIP_OUTBOUND_TRUNK_ID"),
            livekit_sip_room=os.getenv("LIVEKIT_SIP_ROOM", "outbound-call"),
            openai_api_key=os.getenv("OPENAI_API_KEY"),
            openai_llm_model=os.getenv("OPENAI_LLM_MODEL", "gpt-4.1-mini"),
            cal_api_key=os.getenv("CAL_API_KEY"),
            cal_event_id=_optional_int(os.getenv("CAL_EVENT_ID")),
            google_sheet_url=os.getenv("GOOGLE_SHEET_URL"),
            default_transfer_number=os.getenv("DEFAULT_TRANSFER_NUMBER"),
            sarvam_api_key=os.getenv("SARVAM_API_KEY"),
            sarvam_stt_model=os.getenv("SARVAM_STT_MODEL", "saaras:v3"),
            sarvam_tts_model=os.getenv("SARVAM_TTS_MODEL", "bulbul:v3"),
            sarvam_tts_speaker=os.getenv("SARVAM_TTS_SPEAKER", "roopa"),
            sarvam_tts_pace=_float_or(os.getenv("SARVAM_TTS_PACE"), 1.05),
            llm_temperature=_float_or(os.getenv("LLM_TEMPERATURE"), 0.1),
            tts_temperature=_float_or(os.getenv("TTS_TEMPERATURE"), 0.6),
            groq_api_key=os.getenv("GROQ_API_KEY"),
            groq_llm_model=os.getenv("GROQ_LLM_MODEL", "openai/gpt-oss-120b"),
            calling_window_start_hour=window_start,
            calling_window_end_hour=window_end,
            allow_fake_calendar=_bool_or(os.getenv("ALLOW_FAKE_CALENDAR"), False),
            cal_attendee_email_domain=os.getenv("CAL_ATTENDEE_EMAIL_DOMAIN", "example.com"),
            zipper_access_token=os.getenv("ZIPER_ACCESS_TOKEN") or os.getenv("ZIPER_API_TOKEN"),
            zipper_instance_id=os.getenv("ZIPER_INSTANCE_ID"),
            wabridge_auth_key=os.getenv("WABRIDGE_AUTH_KEY"),
            wabridge_app_key=os.getenv("WABRIDGE_APP_KEY"),
            wabridge_device_id=os.getenv("WABRIDGE_DEVICE_ID"),
            wabridge_template_id=os.getenv("WABRIDGE_TEMPLATE_ID"),
            wabridge_media_type=os.getenv("WABRIDGE_MEDIA_TYPE", "text"),
            voice_num_idle_processes=max(
                0, _int_or(os.getenv("VOICE_NUM_IDLE_PROCESSES"), 4)
            ),
            voice_load_threshold=_float_or(os.getenv("VOICE_LOAD_THRESHOLD"), 0.7),
            outbound_ringing_timeout_seconds=_int_or(os.getenv("OUTBOUND_RINGING_TIMEOUT_SECONDS"), 30),
            outbound_max_call_seconds=_int_or(os.getenv("OUTBOUND_MAX_CALL_SECONDS"), 600),
            voice_agent_name=os.getenv("VOICE_AGENT_NAME", "outbound_caller"),
        )


settings = Settings.from_env()
