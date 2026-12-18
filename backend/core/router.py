import logging

from livekit.agents import llm

logger = logging.getLogger("voice-agent")

# Injected when retrieval finds nothing for this turn. The standing instruction
# lives in the core prompt's KNOWLEDGE GROUNDING rule; this notice only tells
# the model that this particular turn has no KB backing, so it must not invent
# fees, addresses, timings, or other facts and should offer the support team.
NO_KNOWLEDGE_NOTICE = (
    "[NO KNOWLEDGE FOUND FOR THIS TURN] You do not have verified details for "
    "this question in front of you. Do not invent facts. Politely say you "
    "don't have those exact details right now, and offer to connect the "
    "caller with the support team who can provide full information."
)


async def handle_user_turn_completed(
    turn_ctx: llm.ChatContext,
    new_message: llm.ChatMessage,
    rag_engine: any,
    agent: any = None,
) -> None:
    """Inject RAG context for the latest user turn, before the LLM responds.

    Deliberately keyword-free: intent, language, course selection, and booking
    confirmation are the prompt's job (see prompts/core_prompt.py and
    prompts/booking_prompt.py). This hook only grounds the turn in the
    knowledge base, or flags that there is nothing to ground it in.
    """
    user_text = ""
    content = getattr(new_message, "content", "")
    if isinstance(content, list):
        user_text = " ".join([str(c) for c in content if isinstance(c, str)])
    else:
        user_text = str(content).strip()

    if not user_text or not rag_engine:
        return

    result = await rag_engine.retrieve(user_text)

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
