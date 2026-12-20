import logging

from livekit.agents import llm

logger = logging.getLogger("voice-agent")

# Injected when retrieval finds nothing for this turn. The standing instruction
# lives in the core prompt's KNOWLEDGE GROUNDING rule; this notice only tells
# the model that this particular turn has no KB backing. It is deliberately
# conditional: most turns (booking choices, confirmations, digit dictation)
# legitimately have no KB match and must NOT be derailed into a transfer offer.
NO_KNOWLEDGE_NOTICE = (
    "[NO KNOWLEDGE FOUND FOR THIS TURN] No verified knowledge-base info "
    "matches this turn. ONLY IF the user is asking for a factual detail "
    "(fees, address, timings, course facts): say you don't have those exact "
    "details right now, offer to connect the support team, and do not "
    "invent facts. If the user is booking, confirming, choosing a slot, or "
    "dictating a name/phone number, continue normally -- this notice does "
    "not apply to booking turns."
)


async def handle_user_turn_completed(
    turn_ctx: llm.ChatContext,
    new_message: llm.ChatMessage,
    rag_engine: any,
) -> None:
    """Inject RAG context for the latest user turn, before the LLM responds.

    Deliberately keyword-free: intent, language, course selection, and booking
    confirmation are the prompt's job (see prompts/core_prompt.py and
    prompts/booking_prompt.py). This hook only grounds the turn in the
    knowledge base, or flags that there is nothing to ground it in.

    Retrieval failures must never propagate: the framework drops the user's
    turn entirely if this hook raises, so an embedding outage would turn
    into dead air on every turn. Log and continue ungrounded instead; the
    prompt's grounding rule still governs what the model may claim.
    """
    user_text = ""
    content = getattr(new_message, "content", "")
    if isinstance(content, list):
        user_text = " ".join([str(c) for c in content if isinstance(c, str)])
    else:
        user_text = str(content).strip()

    if not user_text or not rag_engine:
        return

    # Very short turns ("haan", "nahi", "yes") are conversation, not knowledge
    # queries: skip the embedding call and the miss notice entirely.
    if len(user_text.split()) <= 2:
        return

    try:
        result = await rag_engine.retrieve(user_text)
    except Exception as e:
        logger.warning("RAG retrieve failed; answering ungrounded this turn (%s: %s)", type(e).__name__, e)
        return

    if result.found:
        turn_ctx.items.insert(
            1,
            llm.ChatMessage(role="system", content=[result.context]),
        )
    else:
        logger.info("Router: RAG miss; injecting generic no-knowledge notice.")
        turn_ctx.items.insert(
            1,
            llm.ChatMessage(role="system", content=[NO_KNOWLEDGE_NOTICE]),
        )
