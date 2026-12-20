import datetime
import logging
from collections import defaultdict
from livekit.agents import llm
from utils.formatting import _format_date_human
from utils.normalizers import _normalize_slot_key, _normalize_phone_e164, is_valid_indian_mobile
from core.observability import mark_current_span_error

logger = logging.getLogger("voice-agent")


def create_calendar_tools(
    cal,
    tz_info,
    slots_map: dict,
    slots_normalized: dict,
    booking_info: dict,
):
    """Factory function creating scoped LLM function tools for calendar slot query and booking."""

    @llm.function_tool(
        description="Get all available appointment slots for Free Demo Classes for one requested day. days_ahead means: 0 = today, 1 = tomorrow (default), 2 = day after tomorrow, up to 7. Set it from what the user asked for ('tomorrow' -> 1, 'day after tomorrow' -> 2, a named weekday -> its offset); default 1 when unspecified. Returns the complete list of that day's available times, formatted for speech with commas between times. CRITICAL: Always call this first and present the ENTIRE list to the user (day, date, time only, no IDs) whenever they want to book a Free Demo Class, reading it exactly as returned with commas between times (never use bullets, dashes, or markdown). After showing the list, ask the user which slot they prefer and WAIT for their explicit choice. Do NOT collect name, phone number, or book anything until the user has selected a specific slot."
    )
    async def list_available_slots(days_ahead: int = 1):
        now = datetime.datetime.now(tz_info)
        try:
            offset = int(days_ahead)
        except (TypeError, ValueError):
            offset = 1
        target_day = now + datetime.timedelta(days=max(0, min(offset, 7)))
        start_time = target_day.replace(hour=0, minute=0, second=0, microsecond=0)
        slots = await cal.list_available_slots(
            start_time=start_time,
            end_time=start_time + datetime.timedelta(days=1),
        )

        if not slots:
            return "No slots available at the moment."

        day_map = defaultdict(list)
        for slot in slots:
            local = slot.start_time.astimezone(tz_info)
            day_key = local.date()
            time_str = local.strftime("%I:%M %p")
            day_map[day_key].append((slot, time_str))

        parts = []
        for day in sorted(day_map.keys()):
            times = sorted(day_map[day], key=lambda item: item[0].start_time)
            label = day.strftime("%A, %d %B %Y")
            time_list = ", ".join(time_str for _, time_str in times)
            parts.append(f"{label}: {time_list}.")
            for slot, time_str in times:
                key = f"{label} at {time_str}"
                slots_map[key] = slot
                slots_normalized[_normalize_slot_key(key)] = slot

        return " ".join(parts)

    @llm.function_tool(
        description="Schedule a Free Demo Class appointment. CRITICAL: Call this ONLY after the user has explicitly chosen a specific slot from the `list_available_slots` output. Never book a slot the user did not choose, never pick/default/guess a slot, and never call this before the user has selected a slot. `selected_slot` must be the exact date-and-time string the user chose from `list_available_slots`. Requires the user's confirmed name and phone number."
    )
    async def schedule_demo_class(
        selected_slot: str,
        phone_number: str,
        name: str,
    ):
        if not name or not name.strip():
            return (
                "Error: The user's name is missing. The booking was NOT created. "
                "Ask the user for their full name first, then call schedule_demo_class again."
            )
        if not phone_number or not phone_number.strip():
            return (
                "Error: The user's phone number is missing. The booking was NOT created. "
                "Ask the user for their phone number first, then call schedule_demo_class again."
            )

        clean_phone = _normalize_phone_e164(phone_number)
        if not is_valid_indian_mobile(clean_phone):
            return (
                f"Error: Phone number '{phone_number}' is invalid. Exactly 10 digits are required. "
                "Ask the user for their complete 10-digit mobile number."
            )

        formatted_phone = "+" + clean_phone.lstrip("+")

        slot = slots_map.get(selected_slot)
        if not slot:
            slot = slots_normalized.get(_normalize_slot_key(selected_slot))
        if not slot:
            return (
                f"Error: Slot '{selected_slot}' was not found among the available slots. "
                "This does not mean the slot is unavailable. Call list_available_slots to get the "
                "current available slots, then ask the user to choose from the exact options listed, "
                "and pass the chosen option to schedule_demo_class exactly as returned."
            )

        try:
            result = await cal.schedule_appointment(
                start_time=slot.start_time,
                attendee_name=name,
                phone_number=formatted_phone,
            )
            if result.startswith("Error"):
                mark_current_span_error(
                    result,
                    attributes={"tool.name": "schedule_demo_class"},
                )
                return result
        except Exception as e:
            logger.error(f"Unexpected error in schedule_demo_class: {e}")
            mark_current_span_error(
                "Calendar appointment scheduling failed",
                error=e,
                attributes={"tool.name": "schedule_demo_class"},
            )
            return f"Error: An unexpected error occurred while booking. ({str(e)})"

        local = slot.start_time.astimezone(tz_info)
        now = datetime.datetime.now(tz_info)

        booking_info["booked"] = True
        booking_info["name"] = name
        booking_info["phone"] = phone_number
        booking_info["date"] = _format_date_human(local, now)
        booking_info["time"] = local.strftime("%I:%M %p")

        return f"Success: The appointment was scheduled for {_format_date_human(local, now)}."

    return [list_available_slots, schedule_demo_class]
