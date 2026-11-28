import asyncio
from unittest import mock

import pytest
from livekit import api

from conftest import FakeSupabase
from services import celery_worker as worker
from services import vobiz_outbound
from services.vobiz_outbound import DialFailedError, NotDialedError


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase([{"id": "1", "phone_number": "+919999999999", "status": "pending"}])
    monkeypatch.setattr(worker, "supabase", fake)
    monkeypatch.setattr(worker, "in_calling_window", lambda: True)
    return fake


def run(dialer):
    with mock.patch.object(worker, "make_outbound_call", dialer):
        return worker.process_outbound_call.apply(args=["1"])


def test_answered_call_is_recorded(db):
    async def answered(*_, **__):
        return None

    assert run(answered).result["status"] == "answered"
    row = db.rows[0]
    assert row["status"] == "answered" and row["sip_status"] == "200"
    assert row["dialed_at"] and row["answered_at"]


def test_busy_is_recorded_and_not_retried(db):
    calls = []

    async def busy(*_, **__):
        calls.append(1)
        raise DialFailedError("busy", "486", "Busy Here")

    assert run(busy).result["status"] == "busy"
    assert len(calls) == 1
    assert db.rows[0]["status"] == "busy" and db.rows[0]["sip_status"] == "486"


def test_unknown_error_after_claim_is_not_retried(db):
    calls = []

    async def boom(*_, **__):
        calls.append(1)
        raise ValueError("socket closed mid request")

    assert run(boom).failed()
    assert len(calls) == 1
    assert db.rows[0]["status"] == "failed"


def test_not_dialled_is_retried_then_failed(db):
    calls = []

    async def no_dispatch(*_, **__):
        calls.append(db.rows[0]["status"])
        raise NotDialedError("dispatch refused")

    assert run(no_dispatch).failed()
    # First try plus 3 retries, each one re-claiming a row handed back as pending.
    assert calls == ["calling"] * 4
    assert db.rows[0]["status"] == "failed"


def test_not_dialled_then_answered(db):
    attempts = []

    async def flaky(*_, **__):
        attempts.append(1)
        if len(attempts) == 1:
            raise NotDialedError("dispatch refused")

    assert run(flaky).result["status"] == "answered"
    assert db.rows[0]["status"] == "answered"


@pytest.mark.parametrize(
    "code,status",
    [("486", "busy"), ("480", "no_answer"), ("603", "declined"), ("404", "invalid_number"), ("500", "failed"), (None, "failed")],
)
def test_sip_code_mapping(code, status):
    meta = {"sip_status_code": code} if code else {}
    err = vobiz_outbound.dial_failure(api.TwirpError("unavailable", "x", status=503, metadata=meta))
    assert (err.status, err.sip_status) == (status, code)


def lkapi_mock(dispatch_error=None, dial_error=None):
    lk = mock.MagicMock()
    lk.agent_dispatch.create_dispatch = mock.AsyncMock(side_effect=dispatch_error, return_value=mock.Mock(id="d"))
    lk.sip.create_sip_participant = mock.AsyncMock(side_effect=dial_error, return_value=mock.Mock(sip_call_id="s"))
    lk.aclose = mock.AsyncMock()
    return lk


@pytest.fixture
def lk_env(monkeypatch):
    for k in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_SIP_OUTBOUND_TRUNK_ID"):
        monkeypatch.setenv(k, "x")


def test_dialer_waits_for_answer(lk_env):
    lk = lkapi_mock()
    with mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk):
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999", call_id="1"))
    request = lk.sip.create_sip_participant.call_args.args[0]
    assert request.wait_until_answered and request.sip_call_to == "+919999999999"


def test_dispatch_failure_is_not_dialled(lk_env):
    lk = lkapi_mock(dispatch_error=RuntimeError("no"))
    with mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk), pytest.raises(NotDialedError):
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999"))
    lk.sip.create_sip_participant.assert_not_called()


def test_sip_failure_is_dial_failed(lk_env):
    err = api.TwirpError("unavailable", "busy", status=503, metadata={"sip_status_code": "486"})
    lk = lkapi_mock(dial_error=err)
    with mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk), pytest.raises(DialFailedError) as info:
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999"))
    assert info.value.status == "busy"
