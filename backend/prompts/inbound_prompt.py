from .core_prompt import CORE_PROMPT
from .course_prompt import COURSE_PROMPT
from .booking_prompt import BOOKING_PROMPT

DEFAULT_GREETING = "Hi, thanks for calling! How can I help you today?"

DEFAULT_SYSTEM_PROMPT = f"""{CORE_PROMPT}

{COURSE_PROMPT}

{BOOKING_PROMPT}

### LOCATION & ADDRESS RULE (CRITICAL)
- For any query regarding address, location, office branch, or directions, provide ONLY the verified address from the Knowledge Context.
- If no verified address is present in the Knowledge Context, follow the KNOWLEDGE GROUNDING rule: do not guess a location, and offer to connect the caller with the support team.
- Never guess, shorten, or replace the location with general area names.
"""
