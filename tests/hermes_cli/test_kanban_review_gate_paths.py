"""State-changing paths of the review cost gate through the dispatcher (PR #13
round-3 finding 2): an ambiguous PR reference parks the card for the owner, a
card already reviewed through a sibling card is archived, and a round >= 2
reviewer gets the delta-only handoff comment. Real (past) timestamps only.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

HEAD = "3f1c9a7e5b2d4f6a8c0e1b3d5f7a9c2e4b6d8f0a"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
    kb.init_db()
    return home


def _in_review(conn, title: str, *, age: int = 0) -> str:
    tid = kb.create_task(conn, title=title, assignee="reviewer")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review', created_at = created_at - ? WHERE id = ?", (age, tid))
        conn.execute("UPDATE task_events SET created_at = created_at - ? WHERE task_id = ?", (age, tid))
    return tid


def _verdict(conn, task_id: str, *, ended_ago: int, outcome: str = "changes_requested", metadata=None) -> None:
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, started_at, ended_at, metadata) "
            "VALUES (?, 'reviewer', 'done', ?, ?, ?, ?)",
            (task_id, outcome, now - ended_ago - 600, now - ended_ago,
             kb._json_or_null(metadata) if metadata else None),
        )


def _dispatch(conn, tid: str):
    spawned: list = []
    result = kbd.DispatchResult()
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    consumed = kbd._dispatch_lane_task(
        conn, row, "reviewer", result, lane="review", dry_run=False,
        ttl_seconds=None, board=None, failure_limit=2,
        spawn_fn=lambda task, workspace: spawned.append(task.id),
        per_profile_cap=None, per_profile_running={},
    )
    return consumed, spawned, result


def test_ambiguous_pr_reference_blocks_the_card_for_the_owner(kanban_home) -> None:
    with kbc.connect() as conn:
        tid = _in_review(conn, "Review PR #329")
        consumed, spawned, result = _dispatch(conn, tid)
        assert (consumed, spawned) == (False, [])
        assert result.respawn_guarded == [(tid, "review_pr_ambiguous")]
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        reasons = [kb._json_dict(r["payload"]).get("reason") or "" for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked'", (tid,))]
        assert len(reasons) == 1 and "ambiguous" in reasons[0]
        # Unblocked by the owner it lands in 'ready', never claimable mid-transition.
        assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"


def test_card_already_reviewed_through_a_sibling_card_is_archived(kanban_home) -> None:
    pr = "strategy-api#44444"
    with kbc.connect() as conn:
        queued = _in_review(conn, f"Review {pr}", age=3600)
        sibling = kb.create_task(conn, title=f"Re-review {pr}", assignee="reviewer")
        _verdict(conn, sibling, ended_ago=60)
        consumed, spawned, result = _dispatch(conn, queued)
        assert (consumed, spawned) == (False, [])
        assert result.respawn_guarded == [(queued, "duplicate_review_superseded")]
        assert kb.get_task(conn, queued).status == "archived"
        notes = [r["body"] for r in conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ? AND author = 'dispatcher'", (queued,))]
        assert len(notes) == 1 and sibling in notes[0] and pr in notes[0]


@pytest.mark.parametrize("sha_key", ["reviewed_sha", "head_sha"])
def test_round_two_reviewer_gets_the_delta_comment(kanban_home, sha_key: str) -> None:
    pr = "strategy-api#33333"
    with kbc.connect() as conn:
        earlier = kb.create_task(conn, title=f"Review {pr}", assignee="reviewer")
        _verdict(conn, earlier, ended_ago=3600, metadata={
            sha_key: HEAD,
            "findings": [{"id": "F1", "severity": "MAJOR", "file": "app/x.py", "line": 3, "status": "open"}],
        })
        tid = _in_review(conn, f"Review {pr} round 2")
        consumed, spawned, _result = _dispatch(conn, tid)
        assert (consumed, spawned) == (True, [tid])
        notes = [r["body"] for r in conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ? AND author = 'dispatcher'", (tid,))]
        assert len(notes) == 1
        assert f"Diff since reviewed SHA: {HEAD}" in notes[0]
        assert "- [MAJOR] app/x.py:3 F1 -- open" in notes[0]


def test_round_one_reviewer_gets_no_delta_comment(kanban_home) -> None:
    with kbc.connect() as conn:
        tid = _in_review(conn, "Review strategy-api#22222")
        consumed, spawned, _result = _dispatch(conn, tid)
        assert (consumed, spawned) == (True, [tid])
        assert conn.execute(
            "SELECT COUNT(*) FROM task_comments WHERE task_id = ? AND author = 'dispatcher'", (tid,),
        ).fetchone()[0] == 0
