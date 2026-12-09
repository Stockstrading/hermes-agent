"""An interrupt while opening the browse DDL transaction is a budget failure, not corruption."""
from contextlib import closing
import sqlite3

import pytest

from hermes_state_reconcile import BrowseBudgetExceeded, _Budget, _apply_additive_schema


def test_budget_expiring_at_begin_leaves_the_store_unchanged(tmp_path, monkeypatch):
    import hermes_state_reconcile as reconcile

    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO sessions VALUES ('kept')")
        conn.commit()
    before = path.read_bytes()
    budget = _Budget(3)
    arm = budget.arm

    def expire_on_arm(conn):
        # The initial budget.check passes; native work before BEGIN spends the remainder.
        budget._clock = lambda: budget.deadline + 1
        arm(conn)

    monkeypatch.setattr(reconcile, "_BUDGET_PROGRESS_OPS", 1)
    monkeypatch.setattr(budget, "arm", expire_on_arm)
    with pytest.raises(BrowseBudgetExceeded) as caught:
        _apply_additive_schema(path, budget)
    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
    assert path.read_bytes() == before
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT id FROM sessions").fetchall() == [('kept',)]
        assert 'last_read_at' not in {row[1] for row in conn.execute('PRAGMA table_info(sessions)')}
