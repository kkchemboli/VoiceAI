"""One sign-in for the whole app.

Nginx frontends call GET /auth on every request through `auth_request`: 204 lets the
request through, 401 sends the browser to /login, 403 means signed in but not allowed.
Users and roles come from Supabase (`ops_users`). Only admins may access admin surfaces;
all authenticated users may access the dashboard.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import math
import os
import secrets
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

# Supabase access is imported lazily in fetch_app_user() to keep module import/test lightweight.

# Random per process: a restart logs everyone out, and there is no extra secret to manage.
KEY = secrets.token_bytes(32)
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() == "true"
COOKIE = "__Host-ops_session" if COOKIE_SECURE else "ops_session"
LEGACY_COOKIES = ("ops_session", "__Host-ops_session")
SESSION_SECONDS = 12 * 3600
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "true").lower() == "true"
LOGIN_MAX_FAILURES = max(1, int(os.getenv("LOGIN_MAX_FAILURES", "5")))
LOGIN_FAILURE_WINDOW_SECONDS = max(1, int(os.getenv("LOGIN_FAILURE_WINDOW_SECONDS", "900")))
PASSWORD_HASH_ITERATIONS = max(100_000, int(os.getenv("PASSWORD_HASH_ITERATIONS", "200000")))
AUTH_REVALIDATE_SECONDS = max(0, int(os.getenv("AUTH_REVALIDATE_SECONDS", "30")))
ROLES = {"admin", "viewer"}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

# Process-local failed-login tracker (resets on restart; no external store/rate-limit service).
_FAILED_LOGINS: dict[str, deque[float]] = defaultdict(deque)

# Short-lived cache of session revalidations: username -> (checked_at, role).
_SESSION_CHECKS: dict[str, tuple[float, str]] = {}


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store, no-cache"
    response.headers["Pragma"] = "no-cache"
    return response


def _client_ip(request: Request) -> str:
    if TRUST_PROXY_HEADERS:
        # Only trust headers our own edge sets. X-Forwarded-For is deliberately
        # ignored: its leftmost hop is client-controlled, so anyone could rotate
        # it to dodge the per-IP limit.
        cf = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf:
            return cf
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _prune_failures(key: str, now: float) -> deque[float]:
    failures = _FAILED_LOGINS[key]
    cutoff = now - LOGIN_FAILURE_WINDOW_SECONDS
    while failures and failures[0] <= cutoff:
        failures.popleft()
    if not failures:
        _FAILED_LOGINS.pop(key, None)
        return deque()
    return failures


def _record_failure(key: str, now: float) -> None:
    # Bound memory: an attacker rotating IPs must not grow this map forever.
    if len(_FAILED_LOGINS) > 4096:
        for existing in list(_FAILED_LOGINS):
            _prune_failures(existing, now)
    failures = _FAILED_LOGINS.setdefault(key, deque())
    failures.append(now)
    _prune_failures(key, now)


def _clear_failures(*keys: str) -> None:
    for key in keys:
        _FAILED_LOGINS.pop(key, None)


def _retry_after_seconds(key: str, now: float) -> int:
    failures = _prune_failures(key, now)
    if len(failures) < LOGIN_MAX_FAILURES:
        return 0
    oldest = failures[0]
    return max(1, int(LOGIN_FAILURE_WINDOW_SECONDS - (now - oldest) + 0.999))


def _login_key(ip: str) -> str:
    # Per-client IP limit. (Per-username lockout is intentionally avoided to prevent DoS.)
    return f"ip:{ip}"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode())


def _sign(expires: str, username: str, role: str) -> str:
    user_part = _b64url_encode(username.encode("utf-8"))
    payload = f"v2.{expires}.{user_part}.{role}"
    mac = hmac.new(KEY, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{mac}"


def _parse_token(token: str | None) -> dict[str, str] | None:
    try:
        version, expires, user_part, role, mac = token.split(".", 4)
    except (AttributeError, ValueError):
        return None
    if version != "v2" or not expires.isdigit() or role not in ROLES or not user_part or not mac:
        return None
    try:
        username = _b64url_decode(user_part).decode("utf-8")
    except Exception:
        return None
    if not username:
        return None
    expected = _sign(expires, username, role)
    if not hmac.compare_digest(token, expected) or int(expires) <= time.time():
        return None
    return {"username": username, "role": role, "expires": expires}


def _cookie_token(request: Request) -> str | None:
    for name in dict.fromkeys((COOKIE, *LEGACY_COOKIES)):
        token = request.cookies.get(name)
        if token:
            return token
    return None


def _safe_next(target: str) -> str:
    # Only same-site paths, so /login?next=https://evil.example cannot redirect off-site.
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


def hash_password(password: str, *, iterations: int = PASSWORD_HASH_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64url_encode(salt)}${_b64url_encode(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, iterations_s, salt_s, digest_s = encoded.split("$", 3)
        iterations = int(iterations_s)
    except (ValueError, AttributeError):
        return False
    if scheme != "pbkdf2_sha256" or iterations < 100_000:
        return False
    try:
        salt = _b64url_decode(salt_s)
        expected = _b64url_decode(digest_s)
    except Exception:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


_DUMMY_HASH: str | None = None


def _dummy_hash() -> str:
    # Computed once on first use, not at import: keeps module import/test fast.
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password("dummy-password-for-timing")
    return _DUMMY_HASH


class UserLookupUnavailable(RuntimeError):
    """The user store could not be reached (distinct from a missing/inactive user)."""


async def fetch_app_user(username: str) -> dict[str, Any] | None:
    """Load a user record from Supabase.

    Returns None only when the user is missing/inactive/unconfigured. Raises
    UserLookupUnavailable when Supabase itself cannot be reached, so callers can
    tell an outage apart from a revoked account.
    """
    try:
        from services.supabase_client import execute_query, get_supabase_client
    except Exception as exc:
        raise UserLookupUnavailable("supabase client import failed") from exc

    client = get_supabase_client()
    if client is None or execute_query is None:
        raise UserLookupUnavailable("supabase is not configured")
    try:
        result = await execute_query(
            # Username matching is exact and case-sensitive by design: eq()
            # compares the stored value verbatim, so "Admin" != "admin".
            client.table("ops_users")
            .select("username,password_hash,role,is_active")
            .eq("username", username)
            .limit(1)
        )
    except Exception as exc:
        raise UserLookupUnavailable("supabase query failed") from exc
    rows = getattr(result, "data", None) or []
    if not rows:
        return None
    row = rows[0] or {}
    if not row.get("is_active", True):
        return None
    role = str(row.get("role") or "")
    if role not in ROLES:
        return None
    stored_username = str(row.get("username") or "")
    if not stored_username:
        return None
    return {
        "username": stored_username,
        "password_hash": str(row.get("password_hash") or ""),
        "role": role,
    }


def _page(next_url: str, error: str = "") -> str:
    alert = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in · Expert Institute Agent</title>
<style>
  body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#f4f5f7;
         font:16px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; color:#1d2129; }}
  form {{ background:#fff; padding:32px; border-radius:12px; width:min(340px,calc(100vw - 32px));
         box-shadow:0 2px 12px rgba(0,0,0,.08); box-sizing:border-box; }}
  h1 {{ font-size:20px; margin:0 0 20px; }}
  label {{ display:block; font-size:14px; margin:14px 0 6px; }}
  input {{ width:100%; box-sizing:border-box; padding:10px 12px; border:1px solid #c9ccd1;
          border-radius:8px; font-size:16px; }}
  button {{ margin-top:22px; width:100%; padding:11px; border:0; border-radius:8px;
           background:#2453d4; color:#fff; font-size:16px; cursor:pointer; }}
  .err {{ color:#b3261e; font-size:14px; margin:12px 0 0; }}
</style></head>
<body><form method="post" action="/login">
  <h1>Sign in to Expert Institute Agent</h1>
  <input type="hidden" name="next" value="{html.escape(next_url)}">
  <label for="u">Username</label><input id="u" name="username" autocomplete="username" required autofocus>
  <label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
  {alert}
  <button type="submit">Sign in</button>
</form></body></html>"""


def _role_allowed(role: str, required: str) -> bool:
    if required == "admin":
        return role == "admin"
    return role in {"admin", "viewer"}


def _prune_session_checks(now: float) -> None:
    if len(_SESSION_CHECKS) <= 1024:
        return
    # Over capacity: drop entries past the TTL, then anything past 10x the TTL.
    for factor in (1, 10):
        cutoff = now - max(AUTH_REVALIDATE_SECONDS, 1) * factor
        for name, (checked_at, _role) in list(_SESSION_CHECKS.items()):
            if checked_at <= cutoff:
                _SESSION_CHECKS.pop(name, None)
        if len(_SESSION_CHECKS) <= 1024:
            break


async def _session_still_valid(username: str, role: str) -> bool:
    now = time.time()
    cached = _SESSION_CHECKS.get(username)
    if cached is not None:
        checked_at, cached_role = cached
        if now - checked_at < AUTH_REVALIDATE_SECONDS and cached_role == role:
            return True
    try:
        user = await fetch_app_user(username)
    except UserLookupUnavailable:
        # Fail open on availability: a brief Supabase outage must not sign
        # everyone out, and we deliberately do not cache this result.
        return True
    if user is None or user.get("role") != role:
        _SESSION_CHECKS.pop(username, None)
        return False
    _SESSION_CHECKS[username] = (now, role)
    _prune_session_checks(now)
    return True


@app.get("/auth")
async def auth(request: Request, role: str = "viewer"):
    required = role if role in ROLES else "viewer"
    session = _parse_token(_cookie_token(request))
    if session is None:
        return _no_store(Response(status_code=401))
    if not await _session_still_valid(session["username"], session["role"]):
        return _no_store(Response(status_code=401))
    if not _role_allowed(session["role"], required):
        return _no_store(Response(status_code=403))
    return _no_store(Response(status_code=204))


@app.get("/login", response_class=HTMLResponse)
async def login_page(next: str = "/"):
    return _no_store(HTMLResponse(_page(_safe_next(next))))


@app.post("/login")
async def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    ip = _client_ip(request)
    now = time.time()
    key = _login_key(ip)
    retry_after = _retry_after_seconds(key, now)
    if retry_after:
        minutes = max(1, math.ceil(retry_after / 60))
        response = HTMLResponse(
            _page(_safe_next(next), f"Too many sign-in attempts. Try again in {minutes} minutes."),
            status_code=429,
        )
        response.headers["Retry-After"] = str(retry_after)
        return _no_store(response)

    try:
        user = await fetch_app_user(username.strip())
    except UserLookupUnavailable:
        # Not a failed attempt: credentials were never checked, so don't
        # record a failure or sleep.
        return _no_store(
            HTMLResponse(
                _page(_safe_next(next), "Sign-in is temporarily unavailable. Try again shortly."),
                status_code=503,
            )
        )
    encoded = user["password_hash"] if user else _dummy_hash()
    password_ok = verify_password(password, encoded)
    ok = bool(user) and password_ok
    if not ok:
        now = time.time()
        _record_failure(key, now)
        await asyncio.sleep(1)  # slows password guessing
        return _no_store(HTMLResponse(_page(_safe_next(next), "Wrong username or password."), status_code=401))

    _clear_failures(key)
    response = RedirectResponse(_safe_next(next), status_code=303)
    response.set_cookie(
        COOKIE,
        _sign(str(int(time.time()) + SESSION_SECONDS), user["username"], user["role"]),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="strict",
        secure=COOKIE_SECURE,
        path="/",
    )
    return _no_store(response)


@app.get("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    for name in LEGACY_COOKIES:
        response.delete_cookie(name, path="/", secure=COOKIE_SECURE, httponly=True, samesite="strict")
        response.delete_cookie(name, path="/")
    return _no_store(response)
