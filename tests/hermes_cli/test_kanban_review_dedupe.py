"""Review dedupe (PR #13 round-3 findings 1, 2 and 4).

Only an APPROVAL is replayed, and only while the PR head is the SHA it approved
AND the required checks are green on that head. A ``changes_requested`` verdict
on the same head always gets a real reviewer (a CI re-run or a label is the
usual reason to re-request). A failing dedupe or delta-context step never stalls
the dispatcher tick. SHAs are 40-hex and every timestamp is in the past, as
``fetch``/``collect_acceptance`` and real runs produce them.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_review_gate as krg

HEAD = "3f1c9a7e5b2d4f6a8c0e1b3d5f7a9c2e4b6d8f0a"
OTHER_HEAD = "9b8a7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b"
PR_URL = "https://github.com/example/repo/pull/5"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB; every profile spawnable."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
    kb.init_db()
    return home


@pytest.fixture
def acceptance(monkeypatch):
    """Stub the one GitHub read; ``state`` sets its answer, ``calls`` records it."""
    state = {"ok": True, "head_sha": HEAD, "calls": []}

    def fake(contract, published_pr, assignee=None):
        state["calls"].append((contract, published_pr, assignee))
        if isinstance(state["ok"], BaseException):
            raise state["ok"]
        return {"ok": state["ok"], "head_sha": state["head_sha"], "classification": "success"}

    monkeypatch.setattr("hermes_cli.kanban_pr_acceptance.collect_acceptance", fake)
    return state


_UNSET = object()


def _review_card(conn, *, outcome: str, head_sha: str = HEAD, verdict=_UNSET, extra_meta=None) -> str:
    """A card back in ``review`` whose reviewer gave ``outcome`` on ``head_sha``
    five minutes ago; the implementer's PR link predates the verdict.

    ``verdict`` is the metadata label a reviewer sets on ``kanban_complete``. It
    defaults to ``approve`` for a ``completed`` run; pass ``None`` for a run that
    set no label at all. ``completed`` alone is not an approval."""
    now = int(time.time())
    tid = kb.create_task(conn, title="Implement the widget", assignee="reviewer")
    kb.add_comment(conn, tid, author="backend-dev", body=f"Opened {PR_URL}")
    meta = {"head_sha": head_sha, "reviewed_sha": head_sha, "findings": []}
    if verdict is _UNSET:
        verdict = "approve" if outcome == "completed" else None
    if verdict is not None:
        meta["verdict"] = verdict
    meta.update(extra_meta or {})
    with kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET created_at = ? WHERE task_id = ?", (now - 1200, tid))
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, summary, started_at, ended_at, metadata) "
            "VALUES (?, 'reviewer', 'done', ?, 'round 1 verdict', ?, ?, ?)",
            (tid, outcome, now - 900, now - 300, kb._json_or_null(meta)),
        )
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
    return tid


def _dispatch(conn, tid: str, spawned: list) -> bool:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    return kbd._dispatch_lane_task(
        conn, row, "reviewer", kbd.DispatchResult(), lane="review", dry_run=False,
        ttl_seconds=None, board=None, failure_limit=2,
        spawn_fn=lambda task, workspace: spawned.append(task.id),
        per_profile_cap=None, per_profile_running={},
    )


def _events(conn, tid: str, kind: str) -> list[dict]:
    return [kb._json_dict(r["payload"]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id", (tid, kind))]


def test_unchanged_green_approval_is_replayed_without_a_reviewer(kanban_home, acceptance) -> None:
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed")
        spawned: list = []
        assert _dispatch(conn, tid, spawned) is False
        assert spawned == []
        task = kb.get_task(conn, tid)
        assert task.status == "done"
        assert task.assignee == "reviewer"
        last = conn.execute(
            "SELECT profile, outcome, summary FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (tid,),
        ).fetchone()
        assert (last["profile"], last["outcome"]) == ("reviewer", "completed")
        assert last["summary"].startswith("[replayed: head unchanged, CI green]")
        assert _events(conn, tid, "review_dedupe_replayed") == [
            {"head_sha": HEAD, "prior_run_outcome": "completed"}]
        assert acceptance["calls"] == [(PR_URL, None, "reviewer")]


def test_changes_requested_on_the_same_head_gets_a_real_reviewer(kanban_home, acceptance) -> None:
    """Finding 1: a re-request on the same head (CI re-run, label added) must
    reach a reviewer, not bounce back to the implementer with the old verdict."""
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="changes_requested")
        spawned: list = []
        assert _dispatch(conn, tid, spawned) is True
        assert spawned == [tid]
        assert kb.get_task(conn, tid).status == "running"
        assert _events(conn, tid, "review_dedupe_replayed") == []
        assert acceptance["calls"] == []


def test_completed_request_changes_on_the_same_green_head_gets_a_real_reviewer(kanban_home, acceptance) -> None:
    """hermes-agent#13: a reviewer that ends with ``kanban_complete`` and
    ``verdict=request_changes`` has ``outcome='completed'`` too. It must not be
    replayed as an approval, even on the same head with green checks, and the
    check must stop before the GitHub read."""
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed", verdict="request_changes")
        spawned: list = []
        assert _dispatch(conn, tid, spawned) is True
        assert spawned == [tid]
        assert kb.get_task(conn, tid).status == "running"
        assert _events(conn, tid, "review_dedupe_replayed") == []
        assert acceptance["calls"] == []


def test_completed_run_without_a_verdict_is_not_replayed(kanban_home, acceptance) -> None:
    """hermes-agent#13: 671 of the last 30 days' completed reviewer runs set no
    ``verdict`` label. No label is no proof of approval: spawn a reviewer."""
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed", verdict=None)
        spawned: list = []
        assert _dispatch(conn, tid, spawned) is True
        assert spawned == [tid]
        assert _events(conn, tid, "review_dedupe_replayed") == []
        assert acceptance["calls"] == []


@pytest.mark.parametrize("meta", [
    {"verdict": "Approve"}, {"verdict": "APPROVED"}, {"review_outcome": "approved"},
    {"verdict": "approve", "review_outcome": "approved"},
], ids=["case", "upper-approved", "review_outcome-key", "both-keys"])
def test_approval_labels_that_replay(kanban_home, acceptance, meta) -> None:
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed", verdict=None, extra_meta=meta)
        unchanged, prior = krg._review_head_unchanged(conn, tid, "reviewer")
        assert unchanged is True and prior["metadata"]["head_sha"] == HEAD


@pytest.mark.parametrize("meta", [
    {"verdict": "approve (already posted)"}, {"verdict": "clean"}, {"verdict": ""}, {"verdict": None},
    {"verdict": "approve", "review_outcome": "changes_requested"}, {"verdict": ["approve"]},
], ids=["suffix", "unknown", "empty", "null", "labels-disagree", "not-a-string"])
def test_ambiguous_labels_do_not_replay(kanban_home, acceptance, meta) -> None:
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed", verdict=None, extra_meta=meta)
        assert krg._review_head_unchanged(conn, tid, "reviewer") == (False, None)
        assert acceptance["calls"] == []


@pytest.mark.parametrize("ok, live_head", [(False, HEAD), (True, OTHER_HEAD)],
                         ids=["ci-not-green", "head-moved"])
def test_approval_is_not_replayed_unless_the_same_head_is_green(kanban_home, acceptance, ok, live_head) -> None:
    acceptance.update(ok=ok, head_sha=live_head)
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed")
        spawned: list = []
        assert _dispatch(conn, tid, spawned) is True
        assert spawned == [tid]
        assert _events(conn, tid, "review_dedupe_replayed") == []


def test_comment_after_the_verdict_lifts_the_dedupe_before_any_github_read(kanban_home, acceptance) -> None:
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed")
        kb.add_comment(conn, tid, author="owner", body="one more thing to check")
        unchanged, prior = krg._review_head_unchanged(conn, tid, "reviewer")
        assert (unchanged, prior) == (False, None)
        assert acceptance["calls"] == []


@pytest.mark.parametrize("head_sha", ["", "shaABC", HEAD.upper()])
def test_verdict_without_a_full_lowercase_sha_never_replays(kanban_home, acceptance, head_sha) -> None:
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed", head_sha=head_sha)
        assert krg._review_head_unchanged(conn, tid, "reviewer") == (False, None)
        assert acceptance["calls"] == []


def test_no_prior_verdict_never_replays(kanban_home, acceptance) -> None:
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review me", assignee="reviewer")
        assert krg._review_head_unchanged(conn, tid, "reviewer") == (False, None)


def test_dedupe_error_spawns_a_reviewer_and_the_tick_continues(kanban_home, acceptance) -> None:
    """Finding 4: a malformed GitHub answer raising out of the dedupe check
    must not escape ``_dispatch_lane_task`` (it would stall the whole tick)."""
    acceptance["ok"] = AttributeError("'list' object has no attribute 'get'")
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="completed")
        spawned: list = []
        assert _dispatch(conn, tid, spawned) is True
        assert spawned == [tid]


def test_delta_context_error_still_spawns_the_claimed_reviewer(kanban_home, acceptance, monkeypatch) -> None:
    """Finding 4: the Rule 3 comment runs after ``claim()``; a failure there
    must not leave the card ``running`` with no worker."""
    def boom(*_a, **_k):
        raise RuntimeError("delta builder broke")

    monkeypatch.setattr(krg, "build_round_delta_context", boom)
    with kbc.connect() as conn:
        tid = _review_card(conn, outcome="changes_requested")
        spawned: list = []
        assert _dispatch(conn, tid, spawned) is True
        assert spawned == [tid]
        assert kb.get_task(conn, tid).status == "running"
