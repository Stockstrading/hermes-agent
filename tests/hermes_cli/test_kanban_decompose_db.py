"""Tests for decompose_triage_task — the DB-layer atomic fan-out
from the triage column. LLM-free by design.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_graph import decompose_triage_task
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _create_triage(conn, title="rough idea", body=None, assignee=None, tenant=None):
    return kb.create_task(
        conn,
        title=title,
        body=body,
        assignee=assignee,
        tenant=tenant,
        triage=True,
    )


def test_decompose_creates_children_and_promotes_root(kanban_home):
    with kbc.connect() as conn:
        tid = _create_triage(conn, title="ship a feature")
        assert kb.get_task(conn, tid).status == "triage"

    children = [
        {"title": "research", "body": "look at prior art", "assignee": "researcher", "parents": []},
        {"title": "build it", "body": "write code", "assignee": "engineer", "parents": [0]},
    ]
    with kbc.connect() as conn:
        child_ids = decompose_triage_task(
            conn,
            tid,
            root_assignee="orchestrator",
            children=children,
            author="decomposer",
        )
    assert child_ids is not None
    assert len(child_ids) == 2

    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, child_ids[0])
        c1 = kb.get_task(conn, child_ids[1])

    # Root flipped to todo with orchestrator assignee, gated by children.
    assert root.status == "todo"
    assert root.assignee == "orchestrator"
    # First child has no internal parents → ready on recompute_ready.
    assert c0.status == "ready"
    assert c0.assignee == "researcher"
    # Second child has parents=[0] → stays in todo until c0 completes.
    assert c1.status == "todo"
    assert c1.assignee == "engineer"


def test_decompose_records_audit_comment_and_event(kanban_home):
    with kbc.connect() as conn:
        tid = _create_triage(conn)
        child_ids = decompose_triage_task(
            conn,
            tid,
            root_assignee="orch",
            children=[{"title": "task A", "assignee": "researcher"}],
            author="alice",
        )
    assert child_ids is not None

    with kbc.connect() as conn:
        comments = kb.list_comments(conn, tid)
        events = kb.list_events(conn, tid)

    assert comments
    assert any(ev.kind == "decomposed" for ev in events)

# ---------------------------------------------------------------------------
# PR12 release-gate MAJOR 2 — the CAS must refuse fan-out atomically, not
# rely on a stale enumeration made minutes earlier.
# ---------------------------------------------------------------------------


def _running_task(conn, title="t"):
    tid = kb.create_task(conn, title=title, assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None
    return tid


def _triage_card_with_unresolved_block_loop(conn, title="t"):
    """Reach the real production path to a triage card carrying an unresolved
    ``block_loop_detected`` event (mirrors the existing list_triage_ids tests)."""
    tid = _running_task(conn, title)
    kb.block_task(conn, tid, reason="x", kind="capability")
    kb.unblock_task(conn, tid)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None
    kb.block_task(conn, tid, reason="x", kind="capability")
    assert kb.get_task(conn, tid).status == "triage"
    return tid


def test_decompose_triage_task_refuses_when_block_loop_unresolved(kanban_home):
    """Mirrors the specify-side regression: the CAS inside decompose_triage_task
    must independently see an unresolved block_loop_detected escalation (not
    trust a caller's earlier, now-stale enumeration) and refuse the fan-out."""
    with kbc.connect() as conn:
        tid = _triage_card_with_unresolved_block_loop(conn)

    with kbc.connect() as conn:
        child_ids = decompose_triage_task(
            conn,
            tid,
            root_assignee="orch",
            children=[{"title": "task A", "assignee": "researcher"}],
            author="sweep",
        )
    assert child_ids is None

    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        events = [ev.kind for ev in kb.list_events(conn, tid)]
    assert task.status == "triage"
    assert "decomposed" not in events


def test_decompose_triage_task_cas_is_atomic_not_a_stale_pre_check(kanban_home):
    """PR12 release-gate round-5 MINOR 4 (decompose side): mirrors the specify
    fix -- the test above only proves the CAS refuses an escalation already
    fully committed before the call starts, which a non-transactional
    pre-check + unguarded fan-out would also pass. Two REAL connections, with
    SQLite's own BEGIN IMMEDIATE lock (not a sleep) as the barrier: connB
    holds the write lock with its escalating write still uncommitted while
    connA's decompose_triage_task call is blocked acquiring that same lock,
    so connA's own read of the escalation can never be older than connB's
    write."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="race", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))

    lock_held = threading.Event()
    connB_thread_started = threading.Event()
    release_lock = threading.Event()

    def _hold_lock_with_uncommitted_escalation():
        connB_thread_started.set()
        with kbc.connect() as connB:
            with kb.write_txn(connB):
                kb._append_event(connB, tid, "block_loop_detected", None)
                lock_held.set()
                release_lock.wait(timeout=5)
            # __exit__ commits here, after connA is already blocked on the lock.

    tB = threading.Thread(target=_hold_lock_with_uncommitted_escalation)
    tB.start()
    assert connB_thread_started.wait(timeout=5)
    assert lock_held.wait(timeout=5)

    result: dict = {}
    connA_started = threading.Event()

    def _call_decompose():
        connA_started.set()
        with kbc.connect() as connA:
            result["child_ids"] = decompose_triage_task(
                connA,
                tid,
                root_assignee="orch",
                children=[{"title": "task A", "assignee": "researcher"}],
                author="sweep",
            )

    tA = threading.Thread(target=_call_decompose)
    tA.start()
    assert connA_started.wait(timeout=5)
    release_lock.set()
    tA.join(timeout=5)
    tB.join(timeout=5)
    assert not tA.is_alive() and not tB.is_alive()

    assert result.get("child_ids") is None
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        events = [ev.kind for ev in kb.list_events(conn, tid)]
    assert task.status == "triage"
    assert "decomposed" not in events



def test_system_prompt_has_small_pr_split_rule():
    """The decomposer prompt keeps the small-PR split rule, its seam order,
    and the limits that stop it from over-splitting: code-change tasks only,
    never above the 2-6 task cap, never over the single-unit case."""
    prompt = " ".join(decomp._SYSTEM_PROMPT.split())

    assert "400 changed app-code lines" in prompt
    assert "for code-change tasks only" in prompt

    # Preference order: refactor -> schema -> flag-off behaviour -> wiring -> cleanup.
    order_markers = [
        "(1) pure refactor/move",
        "(2) schema or contract change",
        "(3) behaviour gated behind a flag",
        "(4) the wiring/flag-flip that turns it on",
        "(5) cleanup.",
    ]
    positions = [prompt.index(marker) for marker in order_markers]
    assert positions == sorted(positions)

    assert "Tests travel with the code they test" in prompt
    assert "independently mergeable" in prompt
    assert "never overrides the 2-6 task rule" in prompt
    assert "single-unit case" in prompt
    assert "When in doubt, split" not in prompt
