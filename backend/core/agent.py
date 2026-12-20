import logging
from typing import AsyncIterable, Callable, Optional

from livekit import rtc
from livekit.agents import llm, stt
from livekit.agents.voice import Agent

from core.router import handle_user_turn_completed

logger = logging.getLogger("voice-agent")


class InstituteVoiceAgent(Agent):
    """Voice agent whose conversational behaviour is prompt-driven.

    There is deliberately no code-side intent classification, language lock, or
    booking stage machine: the system prompt (grounding, per-turn language,
    booking confirmation semantics, closing) plus the function tools own the
    conversation. This class only wires RAG injection and activity reporting.
    """

    def __init__(
        self,
        fnc_ctx=None,
        rag_engine=None,
        on_user_activity: Optional[Callable[[str], None]] = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._fnc_ctx = fnc_ctx
        self._rag_engine = rag_engine
        self._on_user_activity = on_user_activity

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        """Called before the LLM generates a response."""
        await handle_user_turn_completed(turn_ctx, new_message, self._rag_engine)

    async def stt_node(
        self, audio: AsyncIterable[rtc.AudioFrame], model_settings: any
    ) -> AsyncIterable[stt.SpeechEvent]:
        logger.info("STT node started processing audio...")
        default_stt = super().stt_node(audio, model_settings)
        try:
            async for event in default_stt:
                if event.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                    if event.alternatives and event.alternatives[0].text:
                        text = event.alternatives[0].text.lower()
                        if self._on_user_activity:
                            self._on_user_activity(text)

                yield event
        except Exception as e:
            logger.error(f"Error in stt_node: {e}")
            raise
