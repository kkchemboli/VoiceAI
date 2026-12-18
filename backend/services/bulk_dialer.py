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

FETCH_TIMEOUT = aiohttp.ClientTimeout(total=60)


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

    if rest[0] == "e" and len(rest) >= 2:
        # Published sheet: /spreadsheets/d/e/<pub-id>/pubhtml?... -> pub?output=csv
        export = f"https://docs.google.com/spreadsheets/d/e/{rest[1]}/pub?output=csv"
    else:
        export = f"https://docs.google.com/spreadsheets/d/{rest[0]}/export?format=csv"
    if gid:
        export += f"&gid={gid}"
    return export


def _find_column(headers, candidates):
    """Find a CSV column by candidate names: exact (normalized) match first,
    then substring fallback scanning candidates in priority order, so e.g. a
    real 'Phone' column beats an earlier 'Serial Number' column."""
    if not headers:
        return None
    normalized = {}
    for h in headers:
        if h is None:
            continue
        key = h.strip().lstrip("\ufeff").strip().lower()
        if key and key not in normalized:
            normalized[key] = h
    for cand in candidates:
        if cand in normalized:
            return normalized[cand]
    for cand in candidates:
        for key, original in normalized.items():
            if cand in key:
                return original
    return None


async def fetch_sheet_data(url):
    """
    Fetches the CSV data from the Google Sheet URL.
    Converts sharing/edit/view links to CSV export links first.
    """
    url = sheet_export_url(url)

    async with aiohttp.ClientSession(timeout=FETCH_TIMEOUT) as session:
        async with session.get(url) as resp:
            if resp.status == 200:
                text = await resp.text()
                if "<!DOCTYPE html>" in text or "<html" in text.lower():
                    logger.error(
                        "Fetched content is HTML, not CSV. Please ensure the sheet is 'Published to the web' or use a public sharing link."
                    )
                    return None
                return text
            else:
                logger.error(f"Failed to fetch sheet: Status {resp.status}")
                return None


async def existing_phone_numbers(supabase, phones):
    """Phone numbers that already have an outbound_calls row."""
    found = set()
    unique = sorted(set(phones))
    for start in range(0, len(unique), 100):  # keep the IN list well inside URL limits
        response = await execute_query(
            supabase.table("outbound_calls").select("phone_number").in_("phone_number", unique[start:start + 100])
        )
        found.update(row["phone_number"] for row in response.data or [])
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

    name_col = _find_column(headers, ["name", "student name", "full name", "candidate"])
    phone_col = _find_column(
        headers,
        ["phone", "mobile", "phone number", "mobile number", "contact number", "contact", "number"],
    )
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