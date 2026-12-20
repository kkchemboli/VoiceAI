import asyncio
import logging
from typing import Annotated, Optional

from livekit import agents, api
from livekit.agents import llm
from livekit.agents.llm import StopResponse
from livekit.agents.voice import RunContext
from core.config import settings
from core.observability import mark_current_span_error
from utils.normalizers import _normalize_phone_e164

logger = logging.getLogger("call-transfer")


class TransferFunctions(llm.ToolContext):
    def __init__(self, ctx: agents.JobContext, phone_number: str = None, on_end_call=None):
        super().__init__(tools=[])
        self.ctx = ctx
        self.phone_number = phone_number
        self._on_end_call = on_end_call

    @llm.function_tool(description="End the call. Call this ONLY after you have said your short goodbye and the conversation is naturally complete, or when the user has said goodbye / indicated they are done. Never call it mid-booking or while a question is unanswered.")
    async def end_call(self, ctx: RunContext):
        # Wait for the goodbye already generated this turn to finish playing
        # before hanging up, or TTS is cut off mid-sentence. Run the hangup
        # as a background task: closing the session from inside the tool
        # deadlocks against the pipeline awaiting this very tool. Raising
        # StopResponse suppresses the follow-up reply a string return would
        # otherwise trigger against the closing session.
        await ctx.wait_for_playout()
        logger.info("AI requested end_call after goodbye")
        if self._on_end_call is not None:
            asyncio.create_task(self._on_end_call())
        raise StopResponse()

    @llm.function_tool(description="Transfer the call to a human manager or support agent. Call this when the user requests a 'manager', 'senior', 'higher-up', or shows frustration that you cannot resolve. DO NOT call this for language choices.")
    async def transfer_call(self, destination: Annotated[Optional[str], "The phone number or SIP URI to transfer to."] = None):
        """
        Transfer the call to a different number.
        """
        logger.info(f"AI requested transfer to: {destination}")

        if destination is None or not str(destination).strip():
            destination = settings.default_transfer_number
            if not destination:
                mark_current_span_error(
                    "No default transfer destination configured",
                    attributes={"tool.name": "transfer_call"},
                )
                return "Error: No default transfer number configured in .env."

        if destination:
            destination = str(destination).strip()
            if destination.startswith("sip:") or destination.startswith("sips:") or destination.startswith("tel:"):
                pass
            elif destination.startswith("+") and destination[1:].isdigit():
                destination = f"tel:{destination}"
            elif destination.isdigit():
                destination = f"tel:+{destination}"
            else:
                # Word destinations ("support", "manager") normalize to
                # themselves and are not digits; they must fall through to
                # the configured default below, never become tel:+support.
                cleaned = _normalize_phone_e164(destination)
                if cleaned and cleaned.isdigit():
                    destination = f"tel:+{cleaned.lstrip('+')}"
                else:
                    destination = settings.default_transfer_number
                    if destination and not destination.startswith("tel:"):
                        destination = f"tel:{destination}" if destination.startswith("+") else f"tel:+{destination}"
                    if not destination:
                        mark_current_span_error(
                            "Transfer destination could not be formatted",
                            attributes={"tool.name": "transfer_call"},
                        )
                        return "Error: Could not format transfer destination."

        if not destination or not (destination.startswith("sip:") or destination.startswith("sips:") or destination.startswith("tel:")):
            logger.error(f"Invalid transfer destination after formatting: {destination}")
            mark_current_span_error(
                "Invalid transfer destination",
                attributes={"tool.name": "transfer_call"},
            )
            return "Error: Invalid transfer destination format."

        participant_identity = None
        
        for p in self.ctx.room.remote_participants.values():
            if p.identity.startswith("sip_"):
                participant_identity = p.identity
                break

        if not participant_identity and self.ctx.room.remote_participants:
            participant_identity = next(iter(self.ctx.room.remote_participants.values())).identity
            
        if not participant_identity and self.phone_number and self.phone_number.lower() != "unknown":
            participant_identity = f"sip_+{self.phone_number}"

        if not participant_identity:
            mark_current_span_error(
                "Transfer caller could not be identified",
                attributes={"tool.name": "transfer_call"},
            )
            return "Error: Could not identify the caller for transfer."

        try:
            logger.info(f"Transferring {participant_identity} to {destination}")
            lkapi = api.LiveKitAPI(
                settings.livekit_url,
                settings.livekit_api_key,
                settings.livekit_api_secret
            )
            try:
                await lkapi.sip.transfer_sip_participant(
                    api.TransferSIPParticipantRequest(
                        room_name=self.ctx.room.name,
                        participant_identity=participant_identity,
                        transfer_to=destination,
                        play_dialtone=False
                    )
                )
            finally:
                await lkapi.aclose()
            return "Transfer initiated successfully."
        except Exception as e:
            logger.error(f"Transfer failed: {e}")
            mark_current_span_error(
                "SIP transfer failed",
                error=e,
                attributes={"tool.name": "transfer_call"},
            )
            return f"Error executing transfer: {e}"
