import asyncio
import datetime
from unittest import mock

import pytest

from conftest import FakeSupabase
from services import bulk_dialer
from services import celery_worker as worker


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase()
    monkeypatch.setattr(worker, "supabase", fake)
    monkeypatch.setattr(worker, "in_calling_window", lambda: True)
    return fake


@pytest.fixture
def sent(monkeypatch):
    sent = []
    monkeypatch.setattr(worker.process_outbound_call, "apply_async", lambda **kw: sent.append(kw) or mock.Mock(id="t"))
    return sent


def rows(db, n, status="pending"):
    db.rows.extend({"id": str(i), "phone_number": f"+91{i:010d}", "status": status} for i in range(len(db.rows), len(db.rows) + n))


def test_two_beats_send_one_task_per_row(db, sent, monkeypatch):
    monkeypatch.setattr(worker, "MAX_CONCURRENT_CALLS", 100)
    rows(db, 3)
    worker.dispatch_pending_calls.apply()
    worker.dispatch_pending_calls.apply()
    assert sorted(kw["args"][0] for kw in sent) == ["0", "1", "2"]
    assert all(kw["expires"] == worker.DIAL_TASK_EXPIRES_SECONDS for kw in sent)
    assert {r["status"] for r in db.rows} == {"queued"} and all(r["queued_at"] for r in db.rows)


def test_claim_rpc_zero_limit_claims_nothing(db):
    rows(db, 3)
    assert db.rpc("claim_outbound_calls", {"p_limit": 0}).execute().data == []
    assert {r["status"] for r in db.rows} == {"pending"}


def test_claim_rpc_claims_oldest_first(db):
    db.rows += [
        {"id": "new", "status": "pending", "created_at": "2026-01-02T00:00:00+00:00"},
        {"id": "old", "status": "pending", "created_at": "2026-01-01T00:00:00+00:00"},
    ]
    claimed = db.rpc("claim_outbound_calls", {"p_limit": 1}).execute().data
    assert [r["id"] for r in claimed] == ["old"]


def test_dispatch_falls_back_when_rpc_unavailable(db, sent, monkeypatch):
    def no_rpc(*_args, **_kwargs):
        raise RuntimeError("function public.claim_outbound_calls does not exist")

    monkeypatch.setattr(db, "rpc", no_rpc)
    monkeypatch.setattr(worker, "MAX_CONCURRENT_CALLS", 2)
    rows(db, 3)
    assert worker.dispatch_pending_calls.apply().result == {"dispatched": 2}
    assert sorted(kw["args"][0] for kw in sent) == ["0", "1"]
    assert sum(r["status"] == "queued" for r in db.rows) == 2


def ago(seconds):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)).isoformat()


def test_trunk_limit_counts_queued_ringing_and_live_calls(db, sent, monkeypatch):
    monkeypatch.setattr(worker, "MAX_CONCURRENT_CALLS", 5)
    rows(db, 1, "queued")
    db.rows += [
        {"id": "r", "status": "calling", "dialed_at": ago(5)},
        {"id": "l", "status": "answered", "answered_at": ago(120)},
    ]
    rows(db, 10)
    worker.dispatch_pending_calls.apply()
    assert len(sent) == 2


def test_full_trunk_dispatches_nothing(db, sent, monkeypatch):
    monkeypatch.setattr(worker, "MAX_CONCURRENT_CALLS", 3)
    db.rows += [{"id": str(i), "status": "answered", "answered_at": ago(30)} for i in range(3)]
    rows(db, 5)
    worker.dispatch_pending_calls.apply()
    assert sent == []


def test_stuck_rows_do_not_hold_lines(db, sent, monkeypatch):
    monkeypatch.setattr(worker, "MAX_CONCURRENT_CALLS", 3)
    s = worker.settings
    db.rows += [
        {"id": "c", "status": "calling", "dialed_at": ago(s.outbound_ringing_timeout_seconds + 120)},
        {"id": "a", "status": "answered", "answered_at": ago(s.outbound_max_call_seconds + 120)},
        {"id": "n", "status": "calling", "dialed_at": None},
    ]
    rows(db, 5)
    worker.dispatch_pending_calls.apply()
    assert len(sent) == 3


def test_stale_queued_row_expires_then_is_dispatched_again(db, sent):
    old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat()
    fresh = datetime.datetime.now(datetime.timezone.utc).isoformat()
    db.rows += [
        {"id": "a", "status": "queued", "queued_at": old},
        {"id": "b", "status": "queued", "queued_at": fresh},
    ]
    worker.expire_stale_queued()
    assert [r["status"] for r in db.rows] == ["pending", "queued"]
    worker.dispatch_pending_calls.apply()
    assert [kw["args"][0] for kw in sent] == ["a"]


def test_dial_task_skips_row_that_is_not_queued(db):
    rows(db, 1)  # still pending: no task was sent for it
    with mock.patch.object(worker, "make_outbound_call") as dial:
        assert worker.process_outbound_call.apply(args=["0"]).result["status"] == "skipped"
    dial.assert_not_called()


def test_outside_window_hands_row_back_to_dispatcher(db, monkeypatch):
    rows(db, 1, "queued")
    monkeypatch.setattr(worker, "in_calling_window", lambda: False)
    assert worker.process_outbound_call.apply(args=["0"]).result["status"] == "deferred"
    assert db.rows[0]["status"] == "pending"


def test_import_skips_numbers_already_queued_and_sheet_duplicates(monkeypatch):
    fake = FakeSupabase([{"id": "x", "phone_number": "919999999999", "status": "success"}])
    monkeypatch.setattr(bulk_dialer, "get_supabase_client", lambda: fake)
    monkeypatch.setattr(bulk_dialer, "get_sheet_url", mock.AsyncMock(return_value="https://x"))
    csv = "Name,Phone\nA,9999999999\nB,8888888888\nC,8888888888\n"
    monkeypatch.setattr(bulk_dialer, "fetch_sheet_data", mock.AsyncMock(return_value=csv))
    assert len(asyncio.run(bulk_dialer.run_bulk_dialer())) == 1
    assert [r["phone_number"] for r in fake.rows] == ["919999999999", "918888888888"]


def test_dispatch_runs_inside_the_lock(db, sent, monkeypatch):
    events = []
    monkeypatch.setattr(worker, "wait_for_lock", lambda *a, **kw: events.append("lock") or "t")
    monkeypatch.setattr(worker, "release_lock", lambda *a, **kw: events.append("release"))
    monkeypatch.setattr(worker.process_outbound_call, "apply_async", lambda **kw: events.append("claim") or mock.Mock(id="t"))
    rows(db, 2)
    worker.dispatch_pending_calls.apply()
    assert events == ["lock", "claim", "claim", "release"]


def test_lock_not_free_retries_and_claims_nothing(db, sent, monkeypatch):
    tries = []
    monkeypatch.setattr(worker, "wait_for_lock", lambda *a, **kw: tries.append(1))
    rows(db, 2)
    assert worker.dispatch_pending_calls.apply().failed()
    assert len(tries) == 13  # first run + 12 retries; the event is retried, not dropped
    assert sent == [] and {r["status"] for r in db.rows} == {"pending"}


def test_each_queued_row_books_an_expiry_follow_up(db, sent, wakes):
    rows(db, 2)
    worker.dispatch_pending_calls.apply()
    assert wakes == [{"kwargs": {"follow_up": "expiry"}, "countdown": worker.DIAL_TASK_EXPIRES_SECONDS + 65}] * 2


def test_expiry_follow_up_does_nothing_when_no_task_was_lost(db, sent):
    # The no-agent case: rows are back in pending, nothing expired. Redialling here was a retry loop.
    rows(db, 2)
    assert worker.dispatch_pending_calls.apply(kwargs={"follow_up": "expiry"}).result == {"dispatched": 0}
    assert sent == []


def test_expiry_follow_up_redials_a_lost_task(db, sent):
    db.rows.append({"id": "lost", "status": "queued", "queued_at": ago(worker.DIAL_TASK_EXPIRES_SECONDS + 120)})
    assert worker.dispatch_pending_calls.apply(kwargs={"follow_up": "expiry"}).result == {"dispatched": 1}
    assert [kw["args"][0] for kw in sent] == ["lost"]


@pytest.mark.parametrize("status,expected", [("success", 0), ("answered", 1)])
def test_answered_follow_up_dispatches_only_if_the_agent_never_reported(db, sent, status, expected):
    s = worker.settings
    db.rows.append({"id": "c", "status": status, "answered_at": ago(s.outbound_max_call_seconds + 70)})
    rows(db, 1)
    result = worker.dispatch_pending_calls.apply(kwargs={"follow_up": "answered", "call_id": "c"}).result
    assert result == {"dispatched": expected}


def test_outside_window_books_one_dispatch_for_8am_ist(db, sent, wakes, monkeypatch):
    monkeypatch.setattr(worker, "in_calling_window", lambda: False)
    rows(db, 1)
    worker.dispatch_pending_calls.apply()
    worker.dispatch_pending_calls.apply()  # a second event outside the window books nothing more
    assert sent == [] and len(wakes) == 1
    eta = wakes[0]["eta"].astimezone(worker.IST)
    assert (eta.hour, eta.minute) == (8, 0) and eta > datetime.datetime.now(worker.IST)


def test_import_wakes_the_dispatcher(monkeypatch, wakes):
    monkeypatch.setattr(worker, "acquire_lock", lambda *a: "t")
    monkeypatch.setattr(worker, "run_bulk_dialer", mock.AsyncMock(return_value=["1", "2"]))
    assert worker.import_campaign_leads.apply().result == {"imported": 2}
    assert len(wakes) == 1
