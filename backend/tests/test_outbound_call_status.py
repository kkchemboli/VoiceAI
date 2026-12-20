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
    fake = FakeSupabase([{"id": "1", "phone_number": "+919999999999", "status": "queued"}])
    monkeypatch.setattr(worker, "supabase", fake)
    monkeypatch.setattr(worker, "in_calling_window", lambda: True)
    return fake


def run(dialer):
    with mock.patch.object(worker, "make_outbound_call", dialer):
        return worker.process_outbound_call.apply(args=["1"])


def test_answered_call_is_recorded(db, wakes):
    async def answered(*_, **__):
        return None

    assert run(answered).result["status"] == "answered"
    row = db.rows[0]
    assert row["status"] == "answered" and row["sip_status"] == "200"
    assert row["dialed_at"] and row["answered_at"]
    # The line stays busy now; one follow-up frees it if the agent dies before its end event.
    assert wakes == [{"kwargs": {"follow_up": "answered", "call_id": "1"}, "countdown": worker.settings.outbound_max_call_seconds + 65}]


def test_busy_is_recorded_and_not_retried(db, wakes):
    calls = []

    async def busy(*_, **__):
        calls.append(1)
        raise DialFailedError("busy", "486", "Busy Here")

    assert run(busy).result["status"] == "busy"
    assert len(calls) == 1
    assert wakes == [{}]  # the line is free again: dispatch now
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


def lkapi_mock(dispatch_error=None, dial_error=None, agent=True):
    lk = mock.MagicMock()
    lk.agent_dispatch.create_dispatch = mock.AsyncMock(side_effect=dispatch_error, return_value=mock.Mock(id="d"))
    kinds = [api.ParticipantInfo.Kind.AGENT] if agent else []
    lk.room.list_participants = mock.AsyncMock(return_value=mock.Mock(participants=[mock.Mock(kind=k) for k in kinds]))
    lk.room.delete_room = mock.AsyncMock()
    lk.sip.create_sip_participant = mock.AsyncMock(side_effect=dial_error, return_value=mock.Mock(sip_call_id="s"))
    lk.aclose = mock.AsyncMock()
    return lk


@pytest.fixture
def lk_env(monkeypatch):
    for k in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_SIP_OUTBOUND_TRUNK_ID"):
        monkeypatch.setenv(k, "x")
    # vobiz_outbound reads credentials from frozen Settings populated at
    # import time, so env patches alone never reach it (clean CI has no
    # .env to populate them). Patch the loaded settings and restore after.
    fields = {
        "livekit_url": "x",
        "livekit_api_key": "x",
        "livekit_api_secret": "x",
        "livekit_sip_outbound_trunk_id": "x",
    }
    originals = {name: getattr(vobiz_outbound.settings, name) for name in fields}
    for name, value in fields.items():
        object.__setattr__(vobiz_outbound.settings, name, value)
    yield
    for name, value in originals.items():
        object.__setattr__(vobiz_outbound.settings, name, value)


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


@pytest.fixture
def instant_wait(monkeypatch):
    monkeypatch.setattr(vobiz_outbound, "AGENT_JOIN_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(vobiz_outbound.asyncio, "sleep", mock.AsyncMock())


def test_no_agent_means_no_dial_and_room_deleted(lk_env, instant_wait):
    lk = lkapi_mock(agent=False)
    with mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk), pytest.raises(vobiz_outbound.NoAgentAvailableError):
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999"))
    lk.sip.create_sip_participant.assert_not_called()
    lk.room.delete_room.assert_awaited_once()


def test_dial_waits_until_agent_joins(lk_env, instant_wait):
    lk = lkapi_mock()
    missing = api.TwirpError("not_found", "room does not exist", status=404)
    joined = lk.room.list_participants.return_value
    lk.room.list_participants.side_effect = [missing, mock.Mock(participants=[]), joined]
    # Generous timeout: sleep is mocked out, so the three polls take microseconds.
    with mock.patch.object(vobiz_outbound, "AGENT_JOIN_TIMEOUT_SECONDS", 5), \
            mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk):
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999"))
    assert lk.room.list_participants.await_count == 3
    lk.sip.create_sip_participant.assert_awaited_once()


def test_no_agent_returns_row_to_pending_without_using_a_retry(db, wakes):
    calls = []

    async def full(*_, **__):
        calls.append(1)
        raise vobiz_outbound.NoAgentAvailableError("all agents full")

    assert run(full).result["status"] == "no_agent"
    assert len(calls) == 1
    assert db.rows[0]["status"] == "pending" and db.rows[0]["dialed_at"] is None
    assert wakes == []  # the agent's job-ended event dispatches it once a slot is free


def test_sip_failure_is_dial_failed(lk_env):
    err = api.TwirpError("unavailable", "busy", status=503, metadata={"sip_status_code": "486"})
    lk = lkapi_mock(dial_error=err)
    with mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk), pytest.raises(DialFailedError) as info:
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999"))
    assert info.value.status == "busy"


def test_dial_request_carries_time_limits(lk_env):
    lk = lkapi_mock()
    with mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk):
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999"))
    request = lk.sip.create_sip_participant.call_args.args[0]
    assert request.ringing_timeout.seconds == worker.settings.outbound_ringing_timeout_seconds
    assert request.max_call_duration.seconds == worker.settings.outbound_max_call_seconds


def test_dial_task_has_own_queue_and_time_limit():
    assert worker.app.amqp.router.route({}, "services.celery_worker.process_outbound_call")["queue"].name == "dial"
    assert worker.app.amqp.router.route({}, "services.celery_worker.dispatch_pending_calls")["queue"].name == "celery"
    assert worker.process_outbound_call.time_limit > worker.process_outbound_call.soft_time_limit
    assert worker.STUCK_CALL_AGE_SECONDS > worker.settings.outbound_ringing_timeout_seconds + worker.settings.outbound_max_call_seconds


def test_agent_hangs_up_at_max_call_duration(monkeypatch):
    from core import autocut

    # Swap the module references, not asyncio/time themselves, which the event loop also uses.
    clock = iter([0, 1000])
    monkeypatch.setattr(autocut, "time", mock.Mock(monotonic=lambda: next(clock)))
    monkeypatch.setattr(autocut, "asyncio", mock.Mock(sleep=mock.AsyncMock()))
    hang_up = mock.AsyncMock(side_effect=lambda ctx, s, flag, reason, **kwargs: flag.__setitem__(0, True))
    monkeypatch.setattr(autocut, "hang_up_call", hang_up)
    ctx = mock.Mock()
    ctx.room.isconnected.side_effect = [True, False]
    asyncio.run(autocut.autocut_monitor(ctx, None, [0], [False], [False], [False], max_call_seconds=600))
    assert hang_up.call_args.args[3].startswith("max call duration")
    assert hang_up.call_args.kwargs["failure_code"] == "max_duration"


def test_network_error_while_waiting_for_agent_is_retryable(lk_env, instant_wait):
    import aiohttp

    lk = lkapi_mock()
    lk.room.list_participants.side_effect = aiohttp.ClientConnectionError("connection reset")
    with mock.patch.object(vobiz_outbound.api, "LiveKitAPI", return_value=lk), pytest.raises(NotDialedError) as info:
        asyncio.run(vobiz_outbound.make_outbound_call("9999999999"))
    assert not isinstance(info.value, vobiz_outbound.NoAgentAvailableError)
    lk.sip.create_sip_participant.assert_not_called()
