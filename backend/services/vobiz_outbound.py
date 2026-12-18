import asyncio
import os
import sys
import time
import uuid
import json
import logging
from dotenv import load_dotenv
from google.protobuf.duration_pb2 import Duration
from livekit import api

from core.config import settings

from core.observability import current_traceparent, set_correlation

logger = logging.getLogger("outbound-call")

load_dotenv()


# SIP final response code -> outbound_calls.status. Anything unlisted is "failed".
SIP_STATUS_MAP = {
    "486": "busy", "600": "busy",
    "408": "no_answer", "480": "no_answer", "487": "no_answer",
    "603": "declined",
    "404": "invalid_number", "484": "invalid_number", "604": "invalid_number",
}


class NotDialedError(Exception):
    """Failed before the SIP dial request was sent, so the number never rang. Safe to retry."""


class NoAgentAvailableError(NotDialedError):
    """No agent took the job in time (all full), so the number never rang. Wait for a free agent; not a fault."""


# An agent joins within a few seconds when one is free; past this, every agent is full.
AGENT_JOIN_TIMEOUT_SECONDS = 15


async def wait_for_agent(lkapi, room_name: str) -> None:
    """Return once an agent is in the room, so nobody answers to silence."""
    deadline = time.monotonic() + AGENT_JOIN_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            res = await lkapi.room.list_participants(api.ListParticipantsRequest(room=room_name))
            if any(p.kind == api.ParticipantInfo.Kind.AGENT for p in res.participants):
                return
        except api.TwirpError as error:
            if error.code != "not_found":  # the room appears only once the dispatch lands
                raise NotDialedError(str(error)) from error
        except Exception as error:
            # A network blip before dialling must stay retryable, not fail a lead that never rang.
            raise NotDialedError(str(error)) from error
        await asyncio.sleep(0.5)
    try:
        # Deleting the room cancels the dispatch, so an agent cannot turn up later in an empty room.
        await lkapi.room.delete_room(api.DeleteRoomRequest(room=room_name))
    except Exception:
        logger.warning("Could not delete room after no agent joined", extra={"room_name": room_name})
    raise NoAgentAvailableError(f"no agent joined within {AGENT_JOIN_TIMEOUT_SECONDS}s")


class DialFailedError(Exception):
    """The dial request was sent and the call did not connect. Never retry: the phone may have rung."""

    def __init__(self, status: str, sip_status: str | None, message: str):
        super().__init__(message)
        self.status = status
        self.sip_status = sip_status


def dial_failure(error: Exception) -> DialFailedError:
    sip_status = None
    if isinstance(error, api.TwirpError):
        sip_status = error.metadata.get("sip_status_code")
    return DialFailedError(SIP_STATUS_MAP.get(sip_status or "", "failed"), sip_status, str(error))


async def make_outbound_call(destination_number, recipient_name="Student", target_course="our technical programs", call_id=None):
    """
    Dial via LiveKit SIP and return once the callee answers.

    Raises NotDialedError when nothing was sent to the carrier, DialFailedError when
    the call was dialled but not answered. The agent records how the call ends.
    """
    url = os.getenv("LIVEKIT_URL")
    api_key = os.getenv("LIVEKIT_API_KEY")
    api_secret = os.getenv("LIVEKIT_API_SECRET")
    trunk_id = os.getenv("LIVEKIT_SIP_OUTBOUND_TRUNK_ID")

    if not all([url, api_key, api_secret, trunk_id]):
        raise RuntimeError(
            "Missing LiveKit SIP configuration; set LIVEKIT_URL, LIVEKIT_API_KEY, "
            "LIVEKIT_API_SECRET, and LIVEKIT_SIP_OUTBOUND_TRUNK_ID."
        )

    destination_number = destination_number.strip().replace(" ", "").replace("-", "")
    
    if len(destination_number) == 10 and destination_number.isdigit():
        logger.info("Smart formatting applied for 10-digit destination")
        destination_number = '+91' + destination_number
    elif not destination_number.startswith('+'):
        destination_number = '+' + destination_number

    base_room = os.getenv("LIVEKIT_SIP_ROOM", "outbound-call")
    room_name = f"{base_room}-{uuid.uuid4().hex[:6]}"

    lkapi = api.LiveKitAPI(url, api_key, api_secret)

    if call_id:
        set_correlation(call_id=str(call_id))
        logger.info("Dialing outbound destination", extra={"room_name": room_name, "call_id": call_id})
    else:
        logger.info("Dialing outbound destination", extra={"room_name": room_name})

    metadata_obj: dict = {
        "recipientName": recipient_name,
        "targetCourse": target_course,
        "direction": "outbound",
        "phoneNumber": destination_number,
    }
    if call_id:
        metadata_obj["callId"] = str(call_id)
    traceparent = current_traceparent()
    if traceparent:
        metadata_obj["traceparent"] = traceparent
        metadata_obj["tracestate"] = ""
    metadata = json.dumps(metadata_obj)

    try:
        try:
            logger.info("Dispatching outbound agent")
            dispatch = await lkapi.agent_dispatch.create_dispatch(
                api.CreateAgentDispatchRequest(
                    agent_name=settings.voice_agent_name,
                    room=room_name,
                    metadata=metadata
                )
            )
            logger.info("Agent dispatched successfully", extra={"dispatch_id": dispatch.id})
        except Exception as error:
            raise NotDialedError(str(error)) from error

        await wait_for_agent(lkapi, room_name)

        logger.info("Initiating SIP call", extra={"room_name": room_name})
        try:
            participant = await lkapi.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    room_name=room_name,
                    sip_trunk_id=trunk_id,
                    sip_call_to=destination_number,
                    participant_identity=f"sip_{destination_number.replace('+', '')}_{uuid.uuid4().hex[:4]}",
                    participant_name=recipient_name,
                    wait_until_answered=True,
                    ringing_timeout=Duration(seconds=settings.outbound_ringing_timeout_seconds),
                    max_call_duration=Duration(seconds=settings.outbound_max_call_seconds),
                )
            )
        except Exception as error:
            raise dial_failure(error) from error
        logger.info("Call answered", extra={"sip_call_id": participant.sip_call_id})
        return participant
    except Exception:
        logger.exception("Outbound call did not connect")
        raise
    finally:
        await lkapi.aclose()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        logger.error("Usage: python vobiz_outbound.py <phone_number> [name] [course]")
        logger.error("Example: python vobiz_outbound.py 8591454670 \"Aman\" \"Mobile Repairing\"")
        sys.exit(1)
        
    target_num = sys.argv[1]
    name = sys.argv[2] if len(sys.argv) > 2 else "Student"
    course = sys.argv[3] if len(sys.argv) > 3 else "our technical programs"
    
    asyncio.run(make_outbound_call(target_num, name, course))
