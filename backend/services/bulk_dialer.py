import asyncio
import csv
import io
import logging
from urllib.parse import parse_qs, urlparse

import aiohttp

from core.outbound_lifecycle import CallStatus
from services.supabase_client import execute_query, get_supabase_client
from services.runtime_config import get_sheet_url
from utils.normalizers import is_valid_indian_mobile, normalize_phone_e164

logger = logging.getLogger("bulk-dialer")

def sheet_export_url(url: str) -> str:
    """Convert any Google Sheets sharing/edit/view link to a CSV export URL.

    Preserves the `gid` tab selector from query or fragment when present --
    dropping it (the old string-split conversion) silently imported the
    first tab. Published (`/d/e/.../pubhtml`) links convert to `pub?output=csv`.
    Non-Sheets URLs are returned unchanged (the config endpoint pins the host).
    """
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    if "spreadsheets" not in parts or "d" not in parts:
        return url
    idx = parts.index("d")
    rest = parts[idx + 1:]
    if not rest:
        return url

    gid = (parse_qs(parsed.query).get("gid") or parse_qs(parsed.fragment).get("gid") or [None])[0]
    if gid is not None and not str(gid).isdigit():
        gid = None  # never interpolate unquoted user input into the export URL

    if rest[0] == "e" and len(rest) >= 2:
        # Published sheet: /spreadsheets/d/e/<pub-id>/pubhtml?... -> pub?output=csv
        export = f"https://docs.google.com/spreadsheets/d/e/{rest[1]}/pub?output=csv"
    else:
        export = f"https://docs.google.com/spreadsheets/d/{rest[0]}/export?format=csv"
    if gid:
        export += f"&gid={gid}"
    return export


PHONE_CANDIDATES = ["phone number", "mobile number", "phone", "mobile", "contact number", "contact", "number"]
PHONE_EXCLUDE = ("serial", "reference", "registration", "student id", "roll")
NAME_CANDIDATES = ["student name", "full name", "candidate name", "candidate", "name"]
NAME_EXCLUDE = ("father", "mother", "spouse", "course", "parent", "guardian")


def _find_column(headers, candidates, exclude=()):
    """Find a CSV column by candidate names with specificity scoring.

    Exact normalized matches win first (longest candidate first, so
    'phone number' beats 'mobile'). Substring fallback then scans candidates
    in the given (specific → generic) order, skipping headers containing any
    `exclude` token -- so 'Serial Number' is never taken as the phone column
    when no real phone column exists, and 'Father Name'/'Course Name' are
    never taken as the candidate name while a specific name column exists.
    """
    if not headers:
        return None
    normalized = {}
    for h in headers:
        if h is None:
            continue
        key = h.strip().lstrip("\ufeff").strip().lower()
        if key and key not in normalized:
            normalized[key] = h
    for cand in sorted(candidates, key=len, reverse=True):
        if cand in normalized:
            return normalized[cand]
    for cand in candidates:
        for key, original in normalized.items():
            if any(x in key for x in exclude):
                continue
            if cand in key:
                return original
    return None


async def fetch_sheet_data(url, timeout_seconds=60):
    """
    Fetches the CSV data from the Google Sheet URL.
    Converts sharing/edit/view links to CSV export links first.
    Returns None on any fetch failure (network, timeout, non-200, HTML
    login wall); an empty string means the sheet genuinely fetched empty.
    Callers that need to distinguish must check `is None`, not truthiness.
    """
    url = sheet_export_url(url)
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    text = await resp.text()
                    if "<!DOCTYPE html>" in text or "<html" in text.lower():
                        logger.error(
                            "Fetched content is HTML, not CSV. Please ensure the sheet is 'Published to the web' or use a public sharing link."
                        )
                        return None
                    return text
                logger.error(f"Failed to fetch sheet: Status {resp.status}")
                return None
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.error(f"Failed to fetch sheet ({type(e).__name__}: {e})")
        return None


async def probe_sheet_url(url) -> tuple[bool, str]:
    """Validate a sheet URL at save time: reachable as CSV and has a phone column.

    Returns (ok, user-facing message). Uses a short timeout because this runs
    interactively in the admin save request, unlike the Celery import.
    """
    text = await fetch_sheet_data(url, timeout_seconds=15)
    if text is None:
        return False, (
            "Could not fetch CSV from that Sheet URL. Check the link and that "
            "the sheet is shared as 'Anyone with the link can view' (or published to the web)."
        )
    header_row = next(csv.reader(io.StringIO(text)), None)
    if not header_row or _find_column(header_row, PHONE_CANDIDATES, exclude=PHONE_EXCLUDE) is None:
        return False, (
            "That sheet has no phone/mobile column in its header row. "
            "Add one (e.g. 'Phone' or 'Mobile Number') and try again."
        )
    return True, ""


async def existing_phone_numbers(supabase, phones):
    """Phone numbers that already have an outbound_calls row.

    Queries both the canonical `91...` form and the legacy `+91...` form
    (rows written before manual inserts were normalized), and normalizes
    every returned value, so dedupe matches across storage formats.
    """
    found = set()
    unique = sorted(set(phones))
    for start in range(0, len(unique), 100):  # keep the IN list well inside URL limits
        chunk = unique[start:start + 100]
        variants = chunk + [f"+{p}" for p in chunk]
        response = await execute_query(
            supabase.table("outbound_calls").select("phone_number").in_("phone_number", variants)
        )
        for row in response.data or []:
            stored = row.get("phone_number")
            if stored:
                found.add(normalize_phone_e164(stored) or stored)
    return found


async def run_bulk_dialer():
    """
    Import leads from the Google Sheet into the outbound_calls queue.

    Each validated row whose number is not already queued is inserted as a
    'pending' outbound call. Returns the created call_ids.
    """
    sheet_url = await get_sheet_url()
    if not sheet_url:
        logger.error("GOOGLE_SHEET_URL not found in runtime configuration!")
        logger.error("Set the Google Sheet URL from the admin panel, or provide GOOGLE_SHEET_URL in the .env file")
        return []

    logger.info("Fetching student list from Google Sheet...")
    csv_data = await fetch_sheet_data(sheet_url)
    if not csv_data:
        return []

    f = io.StringIO(csv_data)
    reader = csv.DictReader(f)

    headers = reader.fieldnames
    if not headers:
        logger.error("Fetched CSV has no header row; nothing to import.")
        return []

    name_col = _find_column(headers, NAME_CANDIDATES, exclude=NAME_EXCLUDE)
    phone_col = _find_column(headers, PHONE_CANDIDATES, exclude=PHONE_EXCLUDE)
    course_col = _find_column(headers, ["course", "interest", "program", "programme"])

    if not phone_col:
        logger.error(f"Could not find a 'Phone' column in headers: {headers}")
        return []

    logger.info(
        f"Found columns: Name='{name_col}', Phone='{phone_col}', Course='{course_col}'"
    )

    supabase = get_supabase_client()
    if not supabase:
        logger.error("Supabase client is not initialized. Cannot import leads.")
        return []

    leads = []
    failed_count = 0
    for row in reader:
        name = str(row.get(name_col) or "Student").strip() or "Student" if name_col else "Student"
        raw_phone = row.get(phone_col)
        course = (
            str(row.get(course_col) or "our training programs").strip() or "our training programs"
            if course_col
            else "our training programs"
        )

        if not raw_phone or not str(raw_phone).strip():
            continue

        phone = normalize_phone_e164(raw_phone)
        if not is_valid_indian_mobile(phone):
            failed_count += 1
            logger.error(f"Skipped row with invalid phone number: {name} ({raw_phone})")
            continue
        leads.append((name, phone, course))

    # Re-importing the sheet must not call anyone twice: skip numbers already in the queue, in any status.
    seen = await existing_phone_numbers(supabase, [phone for _, phone, _ in leads])
    call_ids = []
    count = 0
    duplicate_count = 0
    for name, phone, course in leads:
        if phone in seen:
            duplicate_count += 1
            continue
        seen.add(phone)

        prompt = f"Dialing {name} ({phone}) for course: {course}..."
        logger.info("Bulk dialer prompt generated", extra={"prompt": prompt})

        try:
            response = await execute_query(
                supabase.table("outbound_calls").insert(
                    {
                        "name": name,
                        "course": course,
                        "phone_number": phone,
                        "status": CallStatus.PENDING,
                    }
                )
            )
            if response.data:
                call_ids.append(response.data[0]["id"])
                count += 1
                logger.info(
                    f"Created queue entry for {name} (ID: {response.data[0]['id']})"
                )
        except Exception as e:
            failed_count += 1
            logger.error(f"Failed to create Supabase record for {name}: {e}")

    if duplicate_count:
        logger.info("Skipped numbers already in the call queue", extra={"duplicate_count": duplicate_count})
    logger.info("Bulk call import complete", extra={"count": count})
    if failed_count > 0:
        logger.warning("Bulk call import had failures", extra={"failed_count": failed_count})

    return call_ids


if __name__ == "__main__":
    asyncio.run(run_bulk_dialer())