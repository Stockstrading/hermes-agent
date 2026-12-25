"""``schedule_task(resume_at=...)`` and ``recompute_scheduled`` (quota/429 backoff timer)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_schedule_task_sets_resume_at(kanban_home):
    """``schedule_task``'s ``resume_at`` kwarg (the quota/429 backoff path)
    is persisted on the row; omitting it keeps the legacy NULL/park-forever
    behaviour."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quota wait", assignee="a")
        wake = int(time.time()) + 900
        assert kb.schedule_task(conn, tid, reason="SCHEDULED_UNTIL=later", resume_at=wake)
        task = kb.get_task(conn, tid)
        assert task.status == "scheduled"
        assert conn.execute(
            "SELECT resume_at FROM tasks WHERE id=?", (tid,),
        ).fetchone()[0] == wake

        tid2 = kb.create_task(conn, title="human park", assignee="a")
        assert kb.schedule_task(conn, tid2, reason="waiting on a human")
        assert conn.execute(
            "SELECT resume_at FROM tasks WHERE id=?", (tid2,),
        ).fetchone()[0] is None


def test_recompute_scheduled_promotes_due_card_and_leaves_future_one(kanban_home):
    """A ``resume_at`` in the past is promoted to ``ready`` (and cleared);
    one still in the future is left ``scheduled``, untouched."""
    now = int(time.time())
    with kbc.connect() as conn:
        due = kb.create_task(conn, title="due", assignee="a")
        assert kb.schedule_task(conn, due, resume_at=now - 10)
        not_due = kb.create_task(conn, title="not due", assignee="a")
        assert kb.schedule_task(conn, not_due, resume_at=now + 3600)
        parked = kb.create_task(conn, title="parked forever", assignee="a")
        assert kb.schedule_task(conn, parked, reason="human will unblock")

        promoted = kb.recompute_scheduled(conn)
        assert promoted == 1

        due_task = kb.get_task(conn, due)
        assert due_task.status == "ready"
        assert conn.execute(
            "SELECT resume_at FROM tasks WHERE id=?", (due,),
        ).fetchone()[0] is None

        assert kb.get_task(conn, not_due).status == "scheduled"
        assert kb.get_task(conn, parked).status == "scheduled"

        # Idempotent: nothing left to promote on a second sweep.
        assert kb.recompute_scheduled(conn) == 0
