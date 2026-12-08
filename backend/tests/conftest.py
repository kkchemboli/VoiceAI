import os
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class FakeQuery:
    """Just enough of the supabase-py query builder, over an in-memory row list."""

    def __init__(self, rows):
        self.rows, self.filters, self.op, self.payload, self.n = rows, [], "select", None, None
        self.count_mode = None

    def select(self, *_, count=None):
        self.count_mode = count
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def in_(self, col, vals):
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def lt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r.get(col) < val)
        return self

    def gt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and r.get(col) > val)
        return self

    def order(self, *_ , **__):
        return self

    def limit(self, n):
        self.n = n
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def execute(self):
        if self.op == "insert":
            row = {"id": str(len(self.rows) + 1), **self.payload}
            self.rows.append(row)
            return SimpleNamespace(data=[row], count=None)
        matched = [r for r in self.rows if all(f(r) for f in self.filters)]
        hits = matched[: self.n]
        if self.op == "update":
            for r in hits:
                r.update(self.payload)
        data = [dict(r) for r in hits]
        count = len(matched) if self.count_mode == "exact" else None
        return SimpleNamespace(data=data, count=count)


class FakeSupabase:
    def __init__(self, rows=None):
        self.rows = rows or []

    def table(self, _name):
        return FakeQuery(self.rows)

    def rpc(self, name, params=None):
        params = params or {}
        if name != "claim_outbound_calls":
            raise NotImplementedError(name)
        limit = max(int(params.get("p_limit", 0)), 0)
        if limit == 0:
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))
        # Mirror the SQL function: oldest eligible rows first, FIFO.
        eligible = sorted(
            (r for r in self.rows if r.get("status") in ("pending", "expired")),
            key=lambda r: r.get("created_at") or "",
        )
        claimed = []
        for row in eligible:
            row["status"] = "queued"
            row["queued_at"] = row.get("queued_at") or "claimed-at"
            claimed.append(dict(row))
            if len(claimed) >= limit:
                break
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=claimed))


class FakeRedis:
    """Just SET NX EX, for the dispatcher's one-shot window booking."""

    def __init__(self):
        self.keys = {}

    def set(self, name, value, nx=False, ex=None):
        if nx and name in self.keys:
            return None
        self.keys[name] = value
        return True


@pytest.fixture(autouse=True)
def wakes(monkeypatch):
    """Record every dispatch wake-up instead of sending it, and grant the dispatch lock."""
    from services import celery_worker as worker

    sent = []
    monkeypatch.setattr(worker.dispatch_pending_calls, "apply_async", lambda *a, **kw: sent.append(kw) or mock.Mock(id="w"))
    monkeypatch.setattr(worker, "wait_for_lock", lambda *a, **kw: "lock-token")
    monkeypatch.setattr(worker, "release_lock", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "redis_client", FakeRedis())
    return sent
