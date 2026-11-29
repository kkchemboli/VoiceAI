import importlib
import time
from unittest import mock

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def login(monkeypatch):
    monkeypatch.setenv("ALERTMANAGER_USER", "ops")
    monkeypatch.setenv("ALERTMANAGER_PASSWORD", "correct horse")
    import ops_login

    module = importlib.reload(ops_login)
    monkeypatch.setattr(module.asyncio, "sleep", mock.AsyncMock())  # skip the wrong-password delay
    return module


def client(module):
    return TestClient(module.app, follow_redirects=False)


def sign_in(c, password="correct horse", next="/#/silences"):
    return c.post("/login", data={"username": "ops", "password": password, "next": next})


def test_not_signed_in_is_refused(login):
    assert client(login).get("/auth").status_code == 401


def test_sign_in_sets_a_session_that_passes_auth(login):
    c = client(login)
    r = sign_in(c)
    assert r.status_code == 303 and r.headers["location"] == "/#/silences"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/auth").status_code == 204


def test_wrong_password_is_refused_and_sets_no_session(login):
    c = client(login)
    r = sign_in(c, password="wrong")
    assert r.status_code == 401 and "Wrong username or password." in r.text
    assert "set-cookie" not in r.headers
    assert c.get("/auth").status_code == 401


@pytest.mark.parametrize("token", ["", "garbage", "9999999999.deadbeef", "abc.def"])
def test_forged_cookies_are_refused(login, token):
    c = client(login)
    c.cookies.set(login.COOKIE, token)
    assert c.get("/auth").status_code == 401


def test_expired_session_is_refused(login):
    c = client(login)
    c.cookies.set(login.COOKIE, login._sign(str(int(time.time()) - 1)))
    assert c.get("/auth").status_code == 401


@pytest.mark.parametrize("target", ["https://evil.example", "//evil.example", "/\\evil.example"])
def test_next_cannot_redirect_off_site(login, target):
    assert sign_in(client(login), next=target).headers["location"] == "/"


def test_logout_ends_the_session(login):
    c = client(login)
    sign_in(c)
    r = c.get("/logout")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/auth").status_code == 401


def test_login_page_escapes_next(login):
    page = client(login).get("/login", params={"next": '/"><script>x</script>'}).text
    assert "<script>x</script>" not in page
