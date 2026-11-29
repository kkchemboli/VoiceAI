"""One sign-in for the whole app: the dashboard (frontend nginx, :8080) and Alertmanager
(alertmanager-auth, :9093).

Both nginx servers call GET /auth on every request through `auth_request`: 204 lets the
request through, 401 sends the browser to /login. Credentials come from APP_USER /
APP_PASSWORD. Browsers share cookies across ports on one host, so one sign-in covers both.
"""
import asyncio
import hashlib
import hmac
import html
import os
import secrets
import time

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

USER = os.environ["APP_USER"].encode()
PASSWORD = os.environ["APP_PASSWORD"].encode()
# Random per process: a restart logs everyone out, and there is no extra secret to manage.
KEY = secrets.token_bytes(32)
COOKIE = "ops_session"
SESSION_SECONDS = 12 * 3600

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def _sign(expires: str) -> str:
    return f"{expires}.{hmac.new(KEY, expires.encode(), hashlib.sha256).hexdigest()}"


def _signed_in(token: str | None) -> bool:
    try:
        expires = token.split(".", 1)[0]
        return hmac.compare_digest(token, _sign(expires)) and int(expires) > time.time()
    except (AttributeError, ValueError):
        return False


def _safe_next(target: str) -> str:
    # Only same-site paths, so /login?next=https://evil.example cannot redirect off-site.
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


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


@app.get("/auth")
async def auth(request: Request):
    return Response(status_code=204 if _signed_in(request.cookies.get(COOKIE)) else 401)


@app.get("/login", response_class=HTMLResponse)
async def login_page(next: str = "/"):
    return _page(_safe_next(next))


@app.post("/login")
async def login(username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    # Compare both fields every time, in constant time, so timing does not reveal which was wrong.
    ok = hmac.compare_digest(username.encode(), USER) & hmac.compare_digest(password.encode(), PASSWORD)
    if not ok:
        await asyncio.sleep(1)  # slows password guessing
        return HTMLResponse(_page(_safe_next(next), "Wrong username or password."), status_code=401)
    response = RedirectResponse(_safe_next(next), status_code=303)
    response.set_cookie(
        COOKIE, _sign(str(int(time.time()) + SESSION_SECONDS)),
        max_age=SESSION_SECONDS, httponly=True, samesite="strict", path="/",
    )
    return response


@app.get("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE, path="/")
    return response
