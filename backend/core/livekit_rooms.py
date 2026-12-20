"""LiveKit room teardown, shared by the voice agent and the stale-call reaper.

Deleting the room is what actually ends the call. Closing the agent session only
stops this process from talking: the callee is attached to the room, not to the
agent, so without the delete the SIP leg stays up and the caller hears silence
until the carrier times the call out.

Both callers need it for different reasons, which is why it lives here rather
than inside either one:

* the agent deletes its own room when a cutoff or a no-answer ends the call;
* the reaper deletes a room whose agent is gone, using the room name persisted
  on the outbound_calls row.
"""

import logging

from livekit import api

from core.config import settings

logger = logging.getLogger("livekit-rooms")


def _livekit_api() -> "api.LiveKitAPI | None":
    """Build an API client, or None when credentials are not configured."""
    url = settings.livekit_url
    api_key = settings.livekit_api_key
    api_secret = settings.livekit_api_secret
    if not all([url, api_key, api_secret]):
        logger.warning(
            "LiveKit credentials are incomplete; cannot delete a LiveKit room."
        )
        return None
    return api.LiveKitAPI(url, api_key, api_secret)


async def delete_room(room_name: str) -> bool:
    """Delete `room_name`, hanging up every participant. True on success.

    A missing room is treated as success by LiveKit, so calling this twice is
    safe. Failures are logged and reported by the return value rather than
    raised: the caller is already ending a call, and a teardown error must not
    stop the rest of the shutdown path.
    """
    if not room_name:
        return False

    lkapi = _livekit_api()
    if lkapi is None:
        return False

    try:
        await lkapi.room.delete_room(api.DeleteRoomRequest(room=room_name))
        logger.info("Deleted LiveKit room", extra={"room_name": room_name})
        return True
    except Exception as e:
        logger.warning(f"Could not delete LiveKit room {room_name}: {e}")
        return False
    finally:
        try:
            await lkapi.aclose()
        except Exception:
            pass
