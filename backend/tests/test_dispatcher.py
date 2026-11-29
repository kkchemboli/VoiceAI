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
    assert [r["status"] for r in db.rows] == ["expired", "queued"]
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
