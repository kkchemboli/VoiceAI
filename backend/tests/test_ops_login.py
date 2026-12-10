import importlib
import time
from unittest import mock

import pytest
from fastapi.testclient import TestClient


USERS = {
    "admin": {"username": "admin", "password": "admin-pass", "role": "admin", "is_active": True},
    "viewer": {"username": "viewer", "password": "viewer-pass", "role": "viewer", "is_active": True},
}


def _make_fetch_user(module):
    async def fake_fetch_user(username: str):
        row = USERS.get((username or "").strip())
        if not row or not row.get("is_active", True):
            return None
        return {
            "username": row["username"],
            "password_hash": module.hash_password(row["password"]),
            "role": row["role"],
        }

    return fake_fetch_user


@pytest.fixture
def login(monkeypatch):
    monkeypatch.setenv("COOKIE_SECURE", "true")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("LOGIN_MAX_FAILURES", "5")
    monkeypatch.setenv("LOGIN_FAILURE_WINDOW_SECONDS", "900")
    import ops_login

    module = importlib.reload(ops_login)
    module._FAILED_LOGINS.clear()
    module._SESSION_CHECKS.clear()
    monkeypatch.setattr(module, "fetch_app_user", _make_fetch_user(module))
    monkeypatch.setattr(module.asyncio, "sleep", mock.AsyncMock())  # skip the wrong-password delay
    return module


@pytest.fixture
def login_insecure(monkeypatch):
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    monkeypatch.setenv("LOGIN_MAX_FAILURES", "5")
    monkeypatch.setenv("LOGIN_FAILURE_WINDOW_SECONDS", "900")
    import ops_login

    module = importlib.reload(ops_login)
    module._FAILED_LOGINS.clear()
    module._SESSION_CHECKS.clear()
    monkeypatch.setattr(module, "fetch_app_user", _make_fetch_user(module))
    monkeypatch.setattr(module.asyncio, "sleep", mock.AsyncMock())
    return module


def client(module):
    # Secure cookies are only sent over HTTPS; use https test origin by default.
    return TestClient(module.app, follow_redirects=False, base_url="https://testserver")


def sign_in(c, username="admin", password="admin-pass", next="/#/silences", headers=None):
    return c.post("/login", data={"username": username, "password": password, "next": next}, headers=headers or {})


def test_not_signed_in_is_refused(login):
    r = client(login).get("/auth")
    assert r.status_code == 401
    assert r.headers["cache-control"] == "no-store, no-cache"


def test_sign_in_sets_a_session_that_passes_auth(login):
    c = client(login)
    r = sign_in(c)
    assert r.status_code == 303 and r.headers["location"] == "/#/silences"
    cookie = r.headers["set-cookie"]
    cookie_lower = cookie.lower()
    assert cookie.startswith("__Host-ops_session=")
    assert "httponly" in cookie_lower and "samesite=strict" in cookie_lower and "secure" in cookie_lower
    assert "path=/" in cookie_lower
    assert r.headers["cache-control"] == "no-store, no-cache"
    auth = c.get("/auth")
    assert auth.status_code == 204


def test_insecure_dev_cookie_mode(login_insecure):
    c = client(login_insecure)
    r = sign_in(c)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"].lower()
    assert cookie.startswith("ops_session=")
    assert "secure" not in cookie.split(";", 1)[1]
    assert c.get("/auth").status_code == 204


def test_wrong_password_is_refused_and_sets_no_session(login):
    c = client(login)
    r = sign_in(c, password="wrong")
    assert r.status_code == 401 and "Wrong username or password." in r.text
    assert "set-cookie" not in r.headers
    assert r.headers["cache-control"] == "no-store, no-cache"
    assert c.get("/auth").status_code == 401


@pytest.mark.parametrize("token", ["", "garbage", "9999999999.deadbeef", "abc.def", "v1.9999999999.deadbeef"])
def test_forged_or_wrong_version_cookies_are_refused(login, token):
    c = client(login)
    c.cookies.set(login.COOKIE, token)
    assert c.get("/auth").status_code == 401


def test_legacy_cookie_name_is_accepted_for_active_session(login):
    c = client(login)
    c.cookies.set("ops_session", login._sign(str(int(time.time()) + 60), "admin", "admin"))
    assert c.get("/auth").status_code == 204


def test_expired_session_is_refused(login):
    c = client(login)
    c.cookies.set(login.COOKIE, login._sign(str(int(time.time()) - 1), "admin", "admin"))
    assert c.get("/auth").status_code == 401


@pytest.mark.parametrize("target", ["https://evil.example", "//evil.example", "/\\evil.example"])
def test_next_cannot_redirect_off_site(login, target):
    assert sign_in(client(login), next=target).headers["location"] == "/"


def test_logout_ends_the_session(login):
    c = client(login)
    sign_in(c)
    r = c.get("/logout")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    set_cookie = r.headers.get("set-cookie", "").lower()
    assert "ops_session=" in set_cookie
    assert r.headers["cache-control"] == "no-store, no-cache"
    assert c.get("/auth").status_code == 401


def test_login_page_escapes_next(login):
    r = client(login).get("/login", params={"next": '/"><script>x</script>'})
    assert "<script>x</script>" not in r.text
    assert r.headers["cache-control"] == "no-store, no-cache"


def test_viewer_can_access_dashboard_but_not_admin_surfaces(login):
    c = client(login)
    r = sign_in(c, username="viewer", password="viewer-pass")
    assert r.status_code == 303
    assert c.get("/auth", params={"role": "viewer"}).status_code == 204
    assert c.get("/auth", params={"role": "admin"}).status_code == 403


def test_admin_can_access_admin_surfaces(login):
    c = client(login)
    r = sign_in(c, username="admin", password="admin-pass")
    assert r.status_code == 303
    assert c.get("/auth", params={"role": "viewer"}).status_code == 204
    assert c.get("/auth", params={"role": "admin"}).status_code == 204


def test_role_tampering_is_rejected(login):
    c = client(login)
    token = login._sign(str(int(time.time()) + 60), "viewer", "viewer")
    # Tamper by swapping role while keeping old signature.
    tampered = token.replace(".viewer.", ".admin.", 1)
    c.cookies.set(login.COOKIE, tampered)
    assert c.get("/auth", params={"role": "admin"}).status_code == 401


def test_login_rate_limited_after_repeated_failures(login):
    c = client(login)
    headers = {"x-real-ip": "203.0.113.10"}
    for _ in range(5):
        r = sign_in(c, password="wrong", headers=headers)
        assert r.status_code == 401
    r = sign_in(c, password="wrong", headers=headers)
    assert r.status_code == 429
    assert "Too many sign-in attempts" in r.text
    assert "Try again in" in r.text
    assert r.headers["retry-after"]
    assert int(r.headers["retry-after"]) >= 1

    # A different IP is not blocked.
    other = sign_in(client(login), password="wrong", headers={"x-real-ip": "203.0.113.11"})
    assert other.status_code == 401


def test_rate_limit_uses_cf_connecting_ip_when_trusted(login):
    c = client(login)
    headers = {"cf-connecting-ip": "198.51.100.7", "x-real-ip": "10.0.0.1"}
    for _ in range(5):
        sign_in(c, password="wrong", headers=headers)
    blocked = sign_in(c, password="wrong", headers=headers)
    assert blocked.status_code == 429

    # Different CF-Connecting-IP should not be blocked by the previous IP's failures.
    ok_other = sign_in(client(login), password="wrong", headers={"cf-connecting-ip": "198.51.100.8", "x-real-ip": "10.0.0.1"})
    assert ok_other.status_code == 401


def test_x_forwarded_for_is_ignored_for_rate_limiting(login):
    c = client(login)
    # Rotating X-Forwarded-For must not create fresh buckets: the x-real-ip is what counts.
    for i in range(5):
        r = sign_in(c, password="wrong", headers={"x-real-ip": "203.0.113.20", "x-forwarded-for": f"10.0.0.{i}"})
        assert r.status_code == 401
    blocked = sign_in(c, password="wrong", headers={"x-real-ip": "203.0.113.20", "x-forwarded-for": "10.0.0.99"})
    assert blocked.status_code == 429


def test_lookup_unavailable_returns_503_and_records_no_failure(login, monkeypatch):
    c = client(login)
    headers = {"x-real-ip": "203.0.113.30"}

    async def unavailable(username):
        raise login.UserLookupUnavailable("supabase down")

    monkeypatch.setattr(login, "fetch_app_user", unavailable)
    r = sign_in(c, password="wrong", headers=headers)
    assert r.status_code == 503
    assert "Sign-in is temporarily unavailable. Try again shortly." in r.text
    login.asyncio.sleep.assert_not_awaited()

    # The 503 did not count as a failure: a full 5 failures are still allowed.
    monkeypatch.setattr(login, "fetch_app_user", _make_fetch_user(login))
    for _ in range(5):
        assert sign_in(c, password="wrong", headers=headers).status_code == 401
    assert sign_in(c, password="wrong", headers=headers).status_code == 429


def test_auth_rejects_a_session_whose_user_was_revoked(login, monkeypatch):
    c = client(login)
    assert sign_in(c).status_code == 303

    async def missing(username):
        return None

    monkeypatch.setattr(login, "fetch_app_user", missing)
    assert c.get("/auth", params={"role": "admin"}).status_code == 401


def test_auth_rejects_a_session_whose_role_changed(login, monkeypatch):
    c = client(login)
    assert sign_in(c).status_code == 303

    async def demoted(username):
        return {"username": "admin", "password_hash": "", "role": "viewer"}

    monkeypatch.setattr(login, "fetch_app_user", demoted)
    assert c.get("/auth", params={"role": "admin"}).status_code == 401


def test_auth_revalidation_is_cached_within_ttl(login, monkeypatch):
    c = client(login)
    assert sign_in(c).status_code == 303
    calls = []

    async def counting(username):
        calls.append(username)
        return {"username": "admin", "password_hash": "", "role": "admin"}

    monkeypatch.setattr(login, "fetch_app_user", counting)
    monkeypatch.setattr(login, "AUTH_REVALIDATE_SECONDS", 600)
    assert c.get("/auth").status_code == 204
    assert c.get("/auth").status_code == 204
    assert calls == ["admin"]


def test_auth_fails_open_when_revalidation_is_unavailable(login, monkeypatch):
    c = client(login)
    assert sign_in(c).status_code == 303

    async def unavailable(username):
        raise login.UserLookupUnavailable("supabase down")

    monkeypatch.setattr(login, "fetch_app_user", unavailable)
    assert c.get("/auth", params={"role": "admin"}).status_code == 204
    assert login._SESSION_CHECKS == {}


def test_successful_login_clears_failure_counter(login):
    c = client(login)
    headers = {"x-real-ip": "203.0.113.55"}
    for _ in range(4):
        assert sign_in(c, password="wrong", headers=headers).status_code == 401
    ok = sign_in(c, username="admin", password="admin-pass", headers=headers)
    assert ok.status_code == 303
    # Counter was cleared, so failures start fresh (5 failures allowed, 6th blocked).
    for _ in range(5):
        assert sign_in(c, password="wrong", headers=headers).status_code == 401
    assert sign_in(c, password="wrong", headers=headers).status_code == 429


def test_proxy_headers_ignored_when_not_trusted(login_insecure):
    c = client(login_insecure)
    # TRUST_PROXY_HEADERS is false for this fixture; same forwarded IP should not cause shared bucket.
    # All requests come from testclient host (testclient) so they share that bucket.
    for _ in range(5):
        sign_in(c, password="wrong", headers={"cf-connecting-ip": "198.51.100.200"})
    blocked = sign_in(c, password="wrong", headers={"cf-connecting-ip": "198.51.100.201"})
    assert blocked.status_code == 429
