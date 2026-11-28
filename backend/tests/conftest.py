import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class FakeQuery:
    """Just enough of the supabase-py query builder, over an in-memory row list."""

    def __init__(self, rows):
        self.rows, self.filters, self.op, self.payload, self.n = rows, [], "select", None, None

    def select(self, *_):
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
            return SimpleNamespace(data=[row])
        hits = [r for r in self.rows if all(f(r) for f in self.filters)][: self.n]
        if self.op == "update":
            for r in hits:
                r.update(self.payload)
        return SimpleNamespace(data=[dict(r) for r in hits])


class FakeSupabase:
    def __init__(self, rows=None):
        self.rows = rows or []

    def table(self, _name):
        return FakeQuery(self.rows)
