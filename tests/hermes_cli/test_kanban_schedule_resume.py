"""Tests for the ``resume_at`` wake timer and ``exclude_block_loop`` filter

in ``hermes_cli.kanban_db`` (card t_8686b192; split into its own file so
``test_kanban_db.py`` does not grow past its FILE_LINES cap)."""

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


def test_dispatch_once_wakes_a_due_scheduled_task(kanban_home, all_assignees_spawnable):
    """End-to-end: an actual dispatcher tick (not just the bare DB helper)
    must promote a ``scheduled`` card whose ``resume_at`` timer is in the
    past back to ``ready`` — and then spawn it like any other ready card.
    Regression for the SOUL's quota-backoff procedure: before this, a task
    scheduled via ``SCHEDULED_UNTIL=`` never auto-woke in production because
    no dispatcher phase called ``recompute_scheduled``."""
    from hermes_cli import kanban_db_dispatch as kbd

    now = int(time.time())
    with kbc.connect() as conn:
        due = kb.create_task(conn, title="quota wait, due", assignee="a")
        assert kb.schedule_task(conn, due, resume_at=now - 10)
        not_due = kb.create_task(conn, title="quota wait, not due", assignee="a")
        assert kb.schedule_task(conn, not_due, resume_at=now + 3600)

    spawned: list[str] = []

    def _fake_spawn(*args, **kwargs):
        spawned.append(args[0]["id"] if isinstance(args[0], dict) else args[0].id)
        return 4242

    with kbc.connect() as conn:
        result = kbd.dispatch_once(conn, spawn_fn=_fake_spawn, dry_run=False)

    assert result.scheduled_promoted == 1
    with kbc.connect() as conn:
        assert kb.get_task(conn, due).status == "running"
        assert kb.get_task(conn, not_due).status == "scheduled"
    assert any(t[0] == due for t in result.spawned)


def _reviewer_run(conn, title="reviewed"):
    """A card handed to review by ``builder`` and claimed by a reviewer."""
    tid = kb.create_task(conn, title=title, assignee="builder")
    claimed = kb.claim_task(conn, tid)
    assert claimed is not None
    assert kb.request_review(
        conn, tid, summary="done", reviewer="reviewer",
        expected_run_id=claimed.current_run_id,
    )
    review_run = kb.claim_review_task(conn, tid)
    assert review_run is not None and review_run.status == "running"
    return tid, review_run


def _assert_verdict_returns_to_builder(conn, tid):
    """Re-claim as the dispatcher's reviewer lane does, then hand back."""
    reclaimed = kb.claim_review_task(conn, tid)
    assert reclaimed is not None
    ok, implementer = kb.request_changes(
        conn, tid, reason="found issues", expected_run_id=reclaimed.current_run_id,
    )
    assert (ok, implementer) == (True, "builder")


def test_reviewer_scheduled_mid_review_resumes_to_review_when_timer_fires(kanban_home):
    """Regression for the PR#1 release-gate CRITICAL #1 on the recut: a reviewer
    parked with a ``resume_at`` timer (quota wall) must come back to
    ``review``, else ``request_changes`` rejects the next run with 'active run
    was not claimed from review' and the verdict can never reach the
    implementer."""
    with kbc.connect() as conn:
        tid, review_run = _reviewer_run(conn)
        assert kb.schedule_task(
            conn, tid, reason="quota wall", resume_at=int(time.time()) - 10,
            expected_run_id=review_run.current_run_id,
        )
        assert kb.get_task(conn, tid).status == "scheduled"

        assert kb.recompute_scheduled(conn) == 1
        assert kb.get_task(conn, tid).status == "review"
        _assert_verdict_returns_to_builder(conn, tid)


def test_dispatch_once_respawns_a_due_scheduled_reviewer_in_the_review_lane(
    kanban_home, all_assignees_spawnable,
):
    """Through a real dispatcher tick: the timer fires, the reviewer is
    re-claimed from ``review`` and its verdict reaches the implementer."""
    from hermes_cli import kanban_db_dispatch as kbd

    with kbc.connect() as conn:
        tid, review_run = _reviewer_run(conn)
        assert kb.schedule_task(
            conn, tid, reason="quota wall", resume_at=int(time.time()) - 10,
            expected_run_id=review_run.current_run_id,
        )
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242, dry_run=False)
        assert result.scheduled_promoted == 1
        assert any(t[0] == tid for t in result.spawned)
        respawned = kb.get_task(conn, tid)
        assert respawned is not None and respawned.status == "running"
        ok, implementer = kb.request_changes(
            conn, tid, reason="found issues", expected_run_id=respawned.current_run_id,
        )
        assert (ok, implementer) == (True, "builder")


def test_reviewer_scheduled_without_timer_resumes_to_review_on_unblock(kanban_home):
    """Sibling path: a reviewer parked with no timer and released by a human
    ``unblock`` must also land back on ``review``, not ``ready``."""
    with kbc.connect() as conn:
        tid, review_run = _reviewer_run(conn)
        assert kb.schedule_task(
            conn, tid, reason="waiting on a human",
            expected_run_id=review_run.current_run_id,
        )
        assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "review"
        _assert_verdict_returns_to_builder(conn, tid)


def test_implementer_scheduled_mid_run_still_resumes_to_ready(kanban_home):
    """The lane is the run's claim lane: an implementer run parked by its
    timer resumes to ``ready``, never to ``review``."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="building", assignee="builder")
        run = kb.claim_task(conn, tid)
        assert run is not None
        assert kb.schedule_task(
            conn, tid, reason="quota wall", resume_at=int(time.time()) - 10,
            expected_run_id=run.current_run_id,
        )
        assert kb.recompute_scheduled(conn) == 1
        assert kb.get_task(conn, tid).status == "ready"


def test_list_tasks_exclude_block_loop_drops_most_recent_escalation(kanban_home):
    """``exclude_block_loop=True`` drops a card with an unresolved
    ``block_loop_detected`` escalation; a plain ``commented`` event must NOT
    un-hide it (that was the bug -- any later event, including a bare comment,
    defeated the filter), but an explicit resolving event clears it. This test
    is only about ``list_tasks(exclude_block_loop=True)``'s filter semantics,
    so the resolving ``specified`` event is forged directly here rather than
    produced via ``kb.specify_triage_task`` -- PR12's release-gate fix
    (MAJOR 2) makes that function's own CAS refuse to promote WHILE
    block_loop_detected is unresolved (see
    ``test_kanban_specify_db.py::test_specify_triage_task_refuses_when_block_loop_unresolved``),
    precisely because letting it self-resolve its own escalation was the bug."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="escalated", assignee="a", triage=True)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "block_loop_detected", {"kind": "capability"})

        all_tasks = kb.list_tasks(conn, status="triage")
        assert any(t.id == tid for t in all_tasks)

        filtered = kb.list_tasks(conn, status="triage", exclude_block_loop=True)
        assert not any(t.id == tid for t in filtered)

        # A bare comment is not a resolution -- the escalation must stay hidden.
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "commented", {})
        filtered_after_comment = kb.list_tasks(conn, status="triage", exclude_block_loop=True)
        assert not any(t.id == tid for t in filtered_after_comment)

        # An explicit resolving event clears the escalation.
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
            kb._append_event(conn, tid, "specified", {"changed_fields": ["title"]})
        filtered_after_unblock = kb.list_tasks(conn, status="ready", exclude_block_loop=True)
        assert any(t.id == tid for t in filtered_after_unblock)

        # Re-escalated for an unrelated reason after being cleared: a fresh
        # ``block_loop_detected`` with nothing resolving it yet must hide again.
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "block_loop_detected", {"kind": "needs_input"})
        filtered_after_reescalation = kb.list_tasks(conn, status="ready", exclude_block_loop=True)
        assert not any(t.id == tid for t in filtered_after_reescalation)
