from dotenv import load_dotenv

load_dotenv()

import asyncio
import datetime
import json
import logging
import os
import time
from typing import Optional

from rag import RAGEngine, KnowledgeDoc
from services.calendar_api import CalComCalendar, FakeCalendar
from tools.transfer_functions import TransferFunctions

from livekit.agents import AutoSubscribe, JobContext, JobProcess, WorkerOptions, cli, llm
from livekit.agents.telemetry import set_tracer_provider
from livekit.agents.voice import AgentSession
from livekit.agents.voice.events import (
    UserInputTranscribedEvent,
    UserStateChangedEvent,
    AgentStateChangedEvent,
    ConversationItemAddedEvent,
)
import livekit.plugins.openai as openai
import livekit.plugins.sarvam as sarvam
import livekit.plugins.silero as silero
from livekit import rtc
from core.config import settings
from core.observability import (
    attach_otel_context,
    configure_logging,
    configure_otel,
    configure_otel_tracing,
    detach_otel_context,
    extract_otel_context,
    init_sentry,
    metrics,
    set_correlation,
    start_health_server,
    start_span,
)

# Core, Prompts, Services, Tools, Utils Imports
from core.patches import apply_audio_patches
from core.agent import ExpertInstituteAgent
from core.autocut import is_closing_assistant_message, hang_up_call, autocut_monitor
from prompts import DEFAULT_GREETING, DEFAULT_SYSTEM_PROMPT, OUTBOUND_SYSTEM_PROMPT, format_outbound_prompt
from services import (
    fetch_agent_config_from_supabase,
    save_call_log_to_supabase,
    record_outbound_call_result,
    send_ziper_whatsapp,
    send_wabridge_whatsapp,
    generate_call_summary,
)
from services.dispatch_signal import request_dispatch
from tools import create_calendar_tools
from utils import _normalize_phone_e164

# Apply stability audio monkey patches immediately on load
apply_audio_patches()

logger = logging.getLogger("voice-agent")
configure_logging("voice-agent")
configure_otel("voice-agent")
otel_tracer_provider = configure_otel_tracing("voice-agent")
if otel_tracer_provider is not None:
    # LiveKit emits the LLM, tool, turn, and session spans. Give it the same
    # provider that exports to the collector so Langfuse receives a complete
    # voice-agent trace after collector sampling.
    set_tracer_provider(otel_tracer_provider)
init_sentry("voice-agent")

OPENAI_LLM_MODEL = settings.openai_llm_model


def is_legacy_prompt(prompt_text: Optional[str]) -> bool:
    """Detect if a prompt string is a stale dump of the old ~900-line legacy system prompt."""
    if not prompt_text or not prompt_text.strip():
        return False
    lower = prompt_text.lower()
    legacy_signatures = [
        "updated 2026",
        "step 1 – overview",
        "step 2 – outcome",
        "phase 1: greeting (updated 2026)",
        "avoid bookish hindi",
        "प्रशिक्षण",
    ]
    return any(sig in lower for sig in legacy_signatures)


def prewarm(proc: JobProcess):
    logger.debug("Prewarm started")
    try:
        proc.userdata["vad"] = silero.VAD.load(
            activation_threshold=0.5,
            min_speech_duration=0.25,
            min_silence_duration=0.3,
            prefix_padding_duration=0.3,
        )
        logger.info("Silero VAD loaded successfully")
    except Exception as e:
        logger.exception("Silero VAD load failed")
    pass


async def entrypoint(ctx: JobContext):
    job_meta: dict = {}
    if ctx.job.metadata:
        try:
            job_meta = json.loads(ctx.job.metadata)
        except (json.JSONDecodeError, TypeError):
            job_meta = {}
    set_correlation(
        call_id=str(job_meta.get("callId") or "-"),
        room_id=ctx.room.name,
    )
    otel_token = attach_otel_context(
        extract_otel_context(
            {
                "traceparent": job_meta.get("traceparent", ""),
                "tracestate": job_meta.get("tracestate", ""),
            }
        )
    )
    call_trace = None
    call_trace_token = None
    if otel_tracer_provider is not None:
        from opentelemetry import context as otel_context, trace

        call_trace = trace.get_tracer("voice-agent").start_span("voice.call")
        call_trace.set_attribute("langfuse.observation.type", "agent")
        call_trace.set_attribute("langfuse.observation.name", "voice.call")
        call_trace.set_attribute("langfuse.session.id", ctx.room.name)
        call_trace.set_attribute("call.id", str(job_meta.get("callId") or "-"))
        call_trace.set_attribute("room.id", ctx.room.name)
        call_trace_token = otel_context.attach(trace.set_span_in_context(call_trace))

    def finish_call_trace(error: Exception | None = None) -> None:
        if call_trace is not None:
            if error is not None:
                from opentelemetry.trace import Status, StatusCode

                call_trace.record_exception(error)
                call_trace.set_status(Status(StatusCode.ERROR, str(error)))
            call_trace.end()
        if call_trace_token is not None:
            from opentelemetry import context as otel_context

            otel_context.detach(call_trace_token)
        detach_otel_context(otel_token)

    async def flush_trace() -> None:
        """Flush a completed call trace before the LiveKit job is reclaimed."""
        if otel_tracer_provider is not None:
            await asyncio.to_thread(otel_tracer_provider.force_flush, 10_000)

    ctx.add_shutdown_callback(flush_trace)

    participant_identity = None

    async def finish_job() -> None:
        """Every job, however it ends: record the result, then wake the dispatcher.

        One callback, in this order, because LiveKit runs shutdown callbacks concurrently:
        a dispatch that ran before the write would still count this line as busy.
        """
        # Only a call someone actually answered has a result for the agent to write.
        if job_meta.get("callId") and participant_identity:
            try:
                await record_outbound_call_result(str(job_meta["callId"]))
            except Exception as e:
                logger.error(f"Could not record outbound call result: {e}")
        await asyncio.to_thread(request_dispatch)  # this agent slot is free for the next lead

    ctx.add_shutdown_callback(finish_job)

    metrics.increment("voice_calls_started_total")

    logger.info("Job assigned to voice worker", extra={"room_name": ctx.room.name})
    logger.debug("Voice entrypoint started", extra={"room_name": ctx.room.name})
    try:
        logger.info(f"Connecting to room {ctx.room.name}")
        await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)
        logger.info("Connected to LiveKit room", extra={"room_name": ctx.room.name})

        call_start_time = datetime.datetime.now()

        # RAG Initialization
        openai_api_key = settings.openai_api_key
        if openai_api_key and "rag" not in ctx.proc.userdata:
            try:
                # Construction is per-process and idempotent. The knowledge
                # content itself is loaded per call from Supabase further down,
                # so an admin edit takes effect on the next call without a
                # restart and without this block needing to know where the
                # content comes from.
                ctx.proc.userdata["rag"] = RAGEngine(openai_api_key=openai_api_key)
                logger.info("Knowledge engine initialised for this process")
            except Exception as e:
                logger.error(f"RAG: Initialization failed: {type(e).__name__}: {e}")
    except Exception as e:
        logger.exception("Voice connection failed")
        finish_call_trace(e)
        return

    agent_config = await fetch_agent_config_from_supabase()

    recipient_name = "Student"
    target_course = "our technical programs"

    if job_meta:
        try:
            recipient_name = job_meta.get("recipientName", recipient_name)
            target_course = job_meta.get("targetCourse", target_course)

            generic_vals = ["our technical programs", "our training programs", "technical programs", "training programs", "none", "unknown"]
            if not target_course or target_course.lower().strip() in generic_vals:
                target_course = "our mobile repairing course"
            else:
                if "course" not in target_course.lower() and "program" not in target_course.lower():
                    target_course = f"our {target_course} course"
                else:
                    target_course = f"our {target_course}"

            logger.info(f"Metadata detected: Calling {recipient_name} for {target_course}")
        except Exception as e:
            logger.warning(f"Metadata provided but failed to parse: {e}")

    is_generic_name = recipient_name.lower().strip() in ["student", "unknown", "none", "prospect", ""]
    room_name = ctx.room.name.lower()
    is_outbound = "outbound" in room_name

    if is_outbound:
        logger.info("OUTBOUND call detected. Using refined outbound persona.")
        db_outbound_prompt = agent_config.get("outbound_system_prompt")
        if is_legacy_prompt(db_outbound_prompt):
            logger.info("Stale legacy outbound prompt detected in Supabase; using modular OUTBOUND_SYSTEM_PROMPT.")
            base_prompt = OUTBOUND_SYSTEM_PROMPT
        else:
            base_prompt = db_outbound_prompt if (db_outbound_prompt and db_outbound_prompt.strip()) else OUTBOUND_SYSTEM_PROMPT
        system_prompt = format_outbound_prompt(base_prompt, recipient_name, target_course, is_generic_name)

        db_outbound_greeting = agent_config.get("outbound_opening_greeting")
        if db_outbound_greeting and db_outbound_greeting.strip():
            greeting_text = db_outbound_greeting.replace("[Name]", recipient_name).replace("[Course]", target_course)
        else:
            if is_generic_name:
                greeting_text = f"Hello! I'm Neha calling from Expert Institute, New Delhi. I'm calling because we received an inquiry regarding {target_course}. Is this a good time to speak?"
            else:
                greeting_text = f"Hi, am I speaking with {recipient_name}?"
    else:
        logger.info("INBOUND call detected. Using standard configuration.")
        db_system_prompt = agent_config.get("system_prompt")
        if is_legacy_prompt(db_system_prompt):
            logger.info("Stale legacy inbound prompt detected in Supabase; using modular DEFAULT_SYSTEM_PROMPT.")
            system_prompt = DEFAULT_SYSTEM_PROMPT
        else:
            system_prompt = db_system_prompt if (db_system_prompt and db_system_prompt.strip()) else DEFAULT_SYSTEM_PROMPT
        greeting_text = agent_config.get("opening_greeting", DEFAULT_GREETING)


    # Reconcile the live index with what is actually in Supabase right now.
    # ensure_index is idempotent: in the overwhelmingly common case where
    # nothing changed this is one hash and one string compare, with no OpenAI
    # call and no Redis round trip. An admin edit is picked up on the very next
    # call, so no TTL or periodic invalidation is needed.
    knowledge_docs = [
        KnowledgeDoc(language=d.get("language") or "en", content=d["content"])
        for d in agent_config.get("knowledge_docs", [])
        if d.get("content")
    ]
    rag_engine: Optional[RAGEngine] = ctx.proc.userdata.get("rag")
    if knowledge_docs and rag_engine:
        await rag_engine.ensure_index(knowledge_docs)
        logger.info(
            f"RAG index reconciled: {len(knowledge_docs)} source(s), "
            f"{rag_engine.chunk_count} chunks, fp={rag_engine.kb_hash}"
        )

    initial_ctx = llm.ChatContext()
    initial_ctx.add_message(role="system", content=system_prompt)

    timezone = "Asia/Kolkata"
    try:
        from zoneinfo import ZoneInfo
        tz_info = ZoneInfo(timezone)
    except Exception as e:
        tz_info = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

    cal_event_id = os.getenv("CAL_EVENT_ID")
    try:
        cal_event_id = int(cal_event_id) if cal_event_id else None
    except ValueError:
        cal_event_id = None

    if cal_api_key := os.getenv("CAL_API_KEY", None):
        cal = CalComCalendar(api_key=cal_api_key, timezone=timezone, event_id=cal_event_id)
    else:
        cal = FakeCalendar(timezone=timezone)
    await cal.initialize()

    _slots_map = {}
    _slots_normalized = {}
    booking_info = {"booked": False, "name": "", "phone": "", "date": "", "time": ""}

    llm_node = openai.LLM(model=OPENAI_LLM_MODEL, temperature=0.1)
    stt_node = sarvam.STT(model="saaras:v3", language="unknown", mode="codemix")
    tts_node = sarvam.TTS(
        target_language_code="hi-IN",
        model="bulbul:v3",
        speaker="roopa",
        pace=1.05,
        speech_sample_rate=22050,
        temperature=0.6,
        output_audio_bitrate="64k",
        min_buffer_size=150,
        max_chunk_length=150,
    )

    user_phone = "Unknown"
    room_name = ctx.room.name
    if room_name.startswith("+"):
        user_phone = room_name.split("_")[0].replace("+", "")
    elif "_" in room_name:
        user_phone = room_name.split("_")[0]

    fnc_ctx = TransferFunctions(ctx, user_phone)

    AUTOCUT_TIMEOUT = 60
    last_user_speech_time = [time.monotonic()]
    autocut_triggered = [False]
    agent_is_speaking = [False]
    user_is_speaking = [False]
    summary_sent = [False]

    def reset_autocut_timer(reason: str = "activity"):
        last_user_speech_time[0] = time.monotonic()
        logger.info(f"AUTOCUT: timer reset due to {reason}.")

    async def close_after_assistant_closing():
        await asyncio.sleep(0.5)
        if ctx.room.isconnected():
            await hang_up_call(ctx, session, autocut_triggered, "assistant closing detected")

    agent = ExpertInstituteAgent(
        instructions=initial_ctx.messages()[0].text_content,
        llm=llm_node,
        stt=stt_node,
        tts=tts_node,
        fnc_ctx=fnc_ctx,
        rag_engine=rag_engine,
        on_user_activity=lambda text: reset_autocut_timer("final STT transcript"),
    )

    calendar_tools = create_calendar_tools(
        cal, tz_info, _slots_map, _slots_normalized, booking_info, agent_state=agent.state
    )

    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=stt_node,
        llm=llm_node,
        tts=tts_node,
        tools=fnc_ctx.flatten() + calendar_tools,
        turn_handling={
            "endpointing": {"min_delay": 0.6},
            "interruption": {"min_duration": 0.5},
            "preemptive_generation": {"enabled": False},
        },
    )

    @session.on("conversation_item_added")
    def on_conversation_item_added(event: ConversationItemAddedEvent):
        from livekit.agents.llm.chat_context import ChatMessage
        if isinstance(event.item, ChatMessage) and event.item.role == "assistant":
            transcript = " ".join(c for c in event.item.content if isinstance(c, str))
            logger.info("Agent transcript received", extra={"transcript": transcript})
            logger.info(f"Agent (LLM) says: {transcript}")
            agent_is_speaking[0] = False
            reset_autocut_timer("assistant response finished")

            if is_closing_assistant_message(transcript):
                logger.info("AUTOCUT: Exact assistant closing phrase detected.")
                asyncio.create_task(close_after_assistant_closing())

    @session.on("agent_state_changed")
    def on_agent_state_changed(event: AgentStateChangedEvent):
        if event.new_state == "speaking":
            agent_is_speaking[0] = True
            logger.info("Agent STARTED speaking...")
        elif event.new_state == "idle":
            agent_is_speaking[0] = False
            logger.info("Agent STOPPED speaking.")
            reset_autocut_timer("agent became idle")

    @session.on("user_state_changed")
    def on_user_state_changed(event: UserStateChangedEvent):
        if event.new_state == "speaking":
            user_is_speaking[0] = True
            reset_autocut_timer("user started speaking")
            logger.info("!!! INTERRUPTION: User started speaking...")
        elif event.new_state in ("listening", "idle"):
            user_is_speaking[0] = False

    @session.on("user_input_transcribed")
    def on_user_input_transcribed(event: UserInputTranscribedEvent):
        if event.is_final:
            logger.info("User transcript received")
            user_is_speaking[0] = False
            reset_autocut_timer("user_input_transcribed event")

    @ctx.room.on("track_subscribed")
    def on_track_subscribed(track: rtc.Track, publication: rtc.TrackPublication, participant: rtc.RemoteParticipant):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            logger.info(f"Successfully SUBSCRIBED to audio track from {participant.identity}")

    logger.debug("Waiting for user to answer")
    try:
        participant = await asyncio.wait_for(
            ctx.wait_for_participant(), timeout=settings.outbound_ringing_timeout_seconds + 10
        )
        participant_identity = participant.identity
        logger.info(f"User answered! Identity: {participant_identity}")
    except asyncio.TimeoutError:
        logger.warning("No answer detected before the ringing timeout.")

    await session.start(agent, room=ctx.room)
    logger.info("Voice session started; preparing greeting")

    if not greeting_text or greeting_text == DEFAULT_GREETING:
        greeting_text = DEFAULT_GREETING

    try:
        if is_outbound:
            await asyncio.sleep(2.0)
        session.say(greeting_text, allow_interruptions=True)
    except Exception as e:
        logger.warning(f"Could not send initial greeting: {e}")

    reset_autocut_timer("greeting sent")

    async def send_summary():
        if summary_sent[0]:
            return

        call_end_time = datetime.datetime.now()
        duration_seconds = int((call_end_time - call_start_time).total_seconds())
        minutes = duration_seconds // 60
        seconds = duration_seconds % 60
        call_duration = f"{minutes}m {seconds}s"

        user_phone_normalized = None
        if participant_identity and "sip_" in participant_identity:
            user_phone_normalized = _normalize_phone_e164(participant_identity.replace("sip_", ""))

        admin_summary_text = await generate_call_summary(session.history.messages(), user_phone_normalized, booking_info)
        if not admin_summary_text:
            admin_summary_text = "Call completed but summary could not be generated."

        customer_name = booking_info.get("name", "")
        await save_call_log_to_supabase(
            user_phone=user_phone_normalized or "",
            customer_name=customer_name,
            summary=admin_summary_text,
            duration=call_duration,
            is_booked=bool(booking_info.get("booked")),
            room_name=ctx.room.name,
        )

        admin_phone = os.getenv("DEFAULT_TRANSFER_NUMBER")
        await send_ziper_whatsapp(admin_phone, admin_summary_text)

        if user_phone_normalized:
            await send_wabridge_whatsapp(user_phone_normalized)

        summary_sent[0] = True

    async def safe_shutdown():
        try:
            await send_summary()
        except Exception as e:
            logger.error(f"Error during shutdown summary: {e}")

    ctx.add_shutdown_callback(safe_shutdown)

    logger.info("Greeting phase finished. Entrypoint persistence active.")

    try:
        await autocut_monitor(
            ctx,
            session,
            last_user_speech_time,
            autocut_triggered,
            agent_is_speaking,
            user_is_speaking,
            timeout_seconds=AUTOCUT_TIMEOUT,
            max_call_seconds=settings.outbound_max_call_seconds if is_outbound else None,
        )
    except Exception as e:
        logger.error(f"Error in autocut monitor: {e}")
    finally:
        logger.info("Room disconnected or autocut triggered - Entrypoint exiting.")
        finish_call_trace()
        await flush_trace()


if __name__ == "__main__":
    required_env = [
        "LIVEKIT_URL" if not settings.livekit_url else None,
        "LIVEKIT_API_KEY" if not settings.livekit_api_key else None,
        "LIVEKIT_API_SECRET" if not settings.livekit_api_secret else None,
        "OPENAI_API_KEY" if not settings.openai_api_key else None,
    ]
    required_env = [name for name in required_env if name]
    missing_env = [name for name in required_env if not os.getenv(name)]
    if missing_env:
        missing_text = ", ".join(missing_env)
        raise RuntimeError(
            f"Missing required voice-agent environment variables: {missing_text}. Set them in your deployment environment before starting the agent."
        )

    logger.info(
        "Starting voice-agent service with model=%s; service is ready for independent scaling.",
        OPENAI_LLM_MODEL,
    )
    # Worker capacity, and how it actually behaves.
    #
    # WorkerOptions is an alias for ServerOptions in livekit-agents 1.5.x, and
    # that dataclass has no max_concurrent_jobs. Concurrency works like this:
    #
    #   * job_executor_type defaults to PROCESS on Linux, so each call runs in
    #     its own child process and ctx.proc.userdata is per process.
    #   * num_idle_processes is the WARM POOL SIZE, not a cap. The pool spawns
    #     beyond it on demand. Keeping it warm means a burst does not pay
    #     process spawn plus prewarm on the first calls.
    #   * There is no fixed ceiling. Load is sampled from CPU and compared to
    #     load_threshold; above it the worker reports itself unavailable and
    #     LiveKit routes calls elsewhere. So the real ceiling is CPU, and
    #     raising the pool size past saturation just deepens the queue.
    #
    # To scale beyond one pod, add replicas rather than raising this number.
    logger.info(
        "Voice worker capacity: num_idle_processes=%d (warm pool), load_threshold=%.2f "
        "(CPU admission control, no hard cap)",
        settings.voice_num_idle_processes,
        settings.voice_load_threshold,
    )
    metrics.increment("voice_agent_starts_total")
    start_health_server(port=int(os.getenv("HEALTH_PORT", "9011")))
    # Leads held while no agent was running (deploy, crash) go out once this worker is up.
    request_dispatch()

    cli.run_app(
        WorkerOptions(
            agent_name=settings.voice_agent_name,
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            num_idle_processes=settings.voice_num_idle_processes,
            load_threshold=settings.voice_load_threshold,
        )
    )
