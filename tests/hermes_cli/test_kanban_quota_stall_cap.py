"""Quota-stall cap (card t_480b842d, recut per decision 558): extends the review
cost gate's real-round cap with an INDEPENDENT ``quota_stalls`` counter (cap 3) for
spawns that never produced a verdict because of a provider quota wall.

A "quota stall" is recognised by an explicit per-run signal, never by the card's
current state (review of PR#15, rounds 1-2):

* ``outcome = 'rate_limited'`` -- the dispatcher's dead-worker sweep (a real 429 /
  KANBAN_RATE_LIMIT_EXIT_CODE exit), whatever the run length or card state;
* ``outcome = 'scheduled'`` whose summary carries ``QUOTA_STALL=`` -- a reviewer that
  parked itself for a quota wall. A plain ``scheduled`` run (CI wait, engine down) is
  NOT a stall;
* never ``blocked``: the gate's own owner escalation synthesizes such a run.

The stalls below are produced through the real kanban API (``claim_task`` +
``_end_run`` / ``schedule_task`` / the gate's own block), not hand-built rows shaped
to match the query.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_pr_acceptance as kpa
from hermes_cli import kanban_specify

PR_URL = "https://github.com/Stockstrading/strategy-lab/pull/99"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect() as c:
        yield c


def _back_to_ready(conn, task_id):
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status = 'ready', claim_lock = NULL, worker_pid = NULL WHERE id = ?",
            (task_id,),
        )


def _spawn(conn, task_id):
    assert kb.claim_task(conn, task_id) is not None, "card must be claimable (ready) to produce a run"


def _real_429(conn, task_id):
    """What the dispatcher's dead-worker sweep writes for a worker that exited with
    the rate-limit exit code: the open run is ended ``rate_limited``, the card is
    requeued ``ready`` -- with NO needs_input block (``_classify_dead_worker``)."""
    _spawn(conn, task_id)
    with kb.write_txn(conn):
        kb._end_run(
            conn, task_id, outcome="rate_limited", status="rate_limited",
            error="pid 1 exited rate-limited (quota wall) -- requeued without counting a failure",
        )
    _back_to_ready(conn, task_id)


def _schedule(conn, task_id, reason):
    """A reviewer parking itself via the real ``schedule_task``."""
    _spawn(conn, task_id)
    assert kb.schedule_task(conn, task_id, reason=reason)
    _back_to_ready(conn, task_id)


def _quota_schedule(conn, task_id):
    _schedule(conn, task_id, "QUOTA_STALL=1 anthropic 429, retry after the window")


def _ci_wait_schedule(conn, task_id):
    _schedule(conn, task_id, "ci-wait strategy-lab#99 head abc1234: CI queued, check again in 12 min")


def _insert_real_round(conn, task_id, profile, *, after_now=False):
    """A real reviewed round (>= _REVIEW_MIN_RUN_SECONDS). ``after_now`` starts it just
    after the present second, i.e. after any unblock the test has already done."""
    now = int(time.time())
    started = now + 2 if after_now else now - 600
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome) "
            "VALUES (?, ?, 'done', ?, ?, 'completed')",
            (task_id, profile, started, started + 200),
        )


def _last_blocked_payload(conn, task_id):
    return conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()["payload"]


def _stalls(conn, pr_key):
    return kbd._review_quota_stalls(conn, "reviewer", {pr_key})


def test_third_real_429_escalates_with_findings_head_sha_ci_and_unblock_lever(conn, monkeypatch):
    """3rd real ``rate_limited`` run (card is NOT needs_input-blocked) blocks the card
    for the owner with the open findings, head SHA, CI status and the unblock lever.
    ``_pr_url_for_key`` runs for real (task contract = PR URL); only the network call
    is replaced, with the receipt shape ``collect_acceptance`` really produces."""
    task_id = kb.create_task(
        conn, title="review strategy-lab#99", assignee="reviewer", completion_contract=PR_URL,
    )
    now = int(time.time())
    with kb.write_txn(conn):  # an earlier REAL verdict with one open finding
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, started_at, ended_at, metadata) "
            "VALUES (?, 'reviewer', 'done', 'changes_requested', ?, ?, ?)",
            (task_id, now - 9000, now - 8700, kb._json_or_null({"findings": [
                {"id": "F1", "severity": "MAJOR", "file": "a.py", "line": 7, "status": "open"},
            ]})),
        )
    for _ in range(3):
        _real_429(conn, task_id)
    assert kb.get_task(conn, task_id).block_kind != "needs_input"

    seen = {}

    def fake_collect(contract, published_pr, assignee=None):
        seen["args"] = (contract, published_pr, assignee)
        return {"ok": True, "classification": "success", "head_sha": "abc123deadbeef"}

    monkeypatch.setattr(kpa, "collect_acceptance", fake_collect)

    assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) == "review_round_cap"

    assert seen["args"] == (PR_URL, PR_URL, "reviewer")
    task = kb.get_task(conn, task_id)
    assert task.status == "blocked" and task.block_kind == "needs_input"
    payload = _last_blocked_payload(conn, task_id)
    assert "Quota stall cap: reviewer hit 3 quota stalls on strategy-lab#99 (cap 3;" in payload
    assert "[MAJOR] a.py:7" in payload
    assert "Head SHA: abc123deadbeef" in payload
    assert "CI: success" in payload
    assert "Unblock this card to allow ONE more attempt" in payload
    assert "waive" not in payload.lower()      # no such lever exists in the dispatcher
    assert "quota_stalls" not in payload       # internal cap_kind must not leak into the text


def test_marked_quota_schedule_counts_plain_ci_wait_schedule_does_not(conn):
    """``scheduled`` is every ``schedule_task`` call. Three CI-wait parks on a reviewed
    PR must NOT escalate; three parks that carry the quota marker must."""
    ci_task = kb.create_task(conn, title="review strategy-lab#99", assignee="reviewer")
    for _ in range(3):
        _ci_wait_schedule(conn, ci_task)
    assert _stalls(conn, "strategy-lab#99") == []
    assert kbd._review_cost_gate(conn, ci_task, "reviewer", dry_run=False) is None
    assert kb.get_task(conn, ci_task).status != "blocked"

    q_task = kb.create_task(conn, title="review strategy-lab#98", assignee="reviewer")
    for _ in range(3):
        _quota_schedule(conn, q_task)
    assert len(_stalls(conn, "strategy-lab#98")) == 3
    assert kbd._review_cost_gate(conn, q_task, "reviewer", dry_run=False) == "review_round_cap"
    assert "quota stall cap" in _last_blocked_payload(conn, q_task).lower()


def test_gate_escalation_block_is_not_counted_as_a_quota_stall(conn, monkeypatch):
    """The gate's own owner block synthesizes a short ``outcome='blocked'`` run on a
    ``needs_input`` card. Driving the real gate to the real-round cap on three cards
    about one PR must leave the stall counter at 0 (also after an owner unblock), and
    the owner then raising the per-PR cap must not produce a phantom 'quota stall
    cap' block on the next card (the bug: 3 gate blocks == 3 'stalls')."""
    monkeypatch.setattr(kpa, "collect_acceptance", lambda *a, **k: {"classification": "success", "head_sha": "x"})
    pr_key = "strategy-lab#97"
    first = kb.create_task(conn, title=f"review {pr_key} (1)", assignee="reviewer")
    for _ in range(kbd._REVIEW_ROUND_CAP):
        _insert_real_round(conn, first, "reviewer")
    assert _stalls(conn, pr_key) == []

    cards = [first]
    for n in (2, 3):
        cards.append(kb.create_task(conn, title=f"review {pr_key} ({n})", assignee="reviewer"))
    for task_id in cards:  # every card about the PR is escalated by the real gate
        assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) == "review_round_cap"
        assert "review round cap" in _last_blocked_payload(conn, task_id).lower()
        assert kb.get_task(conn, task_id).block_kind == "needs_input"
        assert _stalls(conn, pr_key) == []
    assert kb.unblock_task(conn, first)
    assert _stalls(conn, pr_key) == []

    blocked_runs = conn.execute(
        "SELECT COUNT(*) AS n FROM task_runs WHERE outcome = 'blocked'"
    ).fetchone()["n"]
    assert blocked_runs == 3, "the gate must have synthesized one blocked run per escalation (the trigger)"

    monkeypatch.setitem(kbd._REVIEW_ROUND_CAP_BY_PR, pr_key, 99)  # owner raises the per-PR cap
    fresh = kb.create_task(conn, title=f"review {pr_key} (4)", assignee="reviewer")
    assert kbd._review_cost_gate(conn, fresh, "reviewer", dry_run=False) is None
    assert kb.get_task(conn, fresh).status != "blocked"


def test_mixed_one_real_429_one_quota_schedule_two_real_does_not_prematurely_escalate(conn):
    """2 real rounds + 2 quota stalls hits neither individual cap (4 / 3) --
    the card must stay spawnable, not escalate."""
    task_id = kb.create_task(conn, title="review strategy-lab#100", assignee="reviewer")
    for _ in range(2):
        _insert_real_round(conn, task_id, "reviewer")
    _real_429(conn, task_id)
    _quota_schedule(conn, task_id)

    assert len(_stalls(conn, "strategy-lab#100")) == 2
    assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) is None
    assert kb.get_task(conn, task_id).status != "blocked"


def test_escalated_card_excluded_from_next_auto_decompose_tick(conn):
    """A card escalated via the quota-stall cap is block_kind='needs_input',
    so list_triage_ids (the auto-decompose sweep's source) must never see it."""
    task_id = kb.create_task(conn, title="review strategy-lab#101", assignee="reviewer")
    for _ in range(3):
        _real_429(conn, task_id)

    assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) == "review_round_cap"
    assert kb.get_task(conn, task_id).block_kind == "needs_input"

    assert task_id not in kanban_specify.list_triage_ids()


def test_owner_unblock_grants_one_more_quota_attempt_then_reescalates(conn):
    """The grace window is keyed on the quota marker. After the owner unblocks a
    quota-stall escalation the gate lets exactly one more attempt through; a fresh
    stall after the unblock escalates again. If the quota branch reused the
    real-round marker, the first call after unblock would re-block instead."""
    task_id = kb.create_task(conn, title="review strategy-lab#103", assignee="reviewer")
    for _ in range(3):
        _real_429(conn, task_id)
    assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) == "review_round_cap"
    assert "quota stall cap" in _last_blocked_payload(conn, task_id).lower()

    with kb.write_txn(conn):  # age everything so "after the unblock" is unambiguous
        conn.execute("UPDATE task_runs SET started_at = started_at - 100, ended_at = ended_at - 100 "
                     "WHERE task_id = ?", (task_id,))
        conn.execute("UPDATE task_events SET created_at = created_at - 100 WHERE task_id = ?", (task_id,))
    assert kb.unblock_task(conn, task_id)

    assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) is None  # one more attempt
    _real_429(conn, task_id)  # ...which stalls again
    assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) == "review_round_cap"
    assert "quota stall cap" in _last_blocked_payload(conn, task_id).lower()


def test_real_round_cap_still_honours_owner_per_pr_override(conn):
    """Regression guard: a per-PR owner override in _REVIEW_ROUND_CAP_BY_PR must
    still raise the effective real-round cap after this change (the cap must not
    be silently overridden by the new quota-stall branch)."""
    pr_key = "strategy-lab#27"  # has an owner override of 8 in _REVIEW_ROUND_CAP_BY_PR
    assert kbd._REVIEW_ROUND_CAP_BY_PR.get(pr_key) == 8
    task_id = kb.create_task(conn, title=f"review {pr_key}", assignee="reviewer")
    for _ in range(5):  # below the override cap of 8, above the default cap of 4
        _insert_real_round(conn, task_id, "reviewer")

    reason = kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False)

    assert reason is None
    assert kb.get_task(conn, task_id).status != "blocked"


def test_escalation_summary_lists_prior_verdict_findings_past_a_newer_block(conn):
    """The owner summary reads open findings from the newest VERDICT, not from a
    newer blocked run that stored none ("none recorded" would hide them)."""
    task_id = kb.create_task(conn, title="review strategy-lab#102", assignee="reviewer")
    now = int(time.time())
    rows = [
        ("changes_requested", now - 9000, {"findings": [
            {"id": "F1", "severity": "MAJOR", "file": "a.py", "line": 7, "status": "open"},
            {"id": "F2", "severity": "MINOR", "file": "b.py", "line": 1, "status": "addressed"},
        ]}),
        ("blocked", now - 5000, None),
    ]
    with kb.write_txn(conn):
        for outcome, start, meta in rows:
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, outcome, started_at, ended_at, metadata) "
                "VALUES (?, 'reviewer', 'done', ?, ?, ?, ?)",
                (task_id, outcome, start, start + 300, kb._json_or_null(meta) if meta else None),
            )
    runs = kbd._review_verdict_runs(conn, "reviewer", {"strategy-lab#102"})
    assert [r["outcome"] for r in runs] == ["changes_requested", "blocked"]
    open_ids = [f["id"] for f in kbd._open_findings_from_runs(runs)]
    assert open_ids == ["F1"]


@pytest.mark.parametrize("broken", ["_pr_url_for_key", "_open_findings_from_runs"])
def test_escalation_still_blocks_when_a_summary_lookup_raises(conn, monkeypatch, broken):
    """``_owner_escalation_summary`` is documented 'never raises'. A failing lookup
    must degrade its field to 'unknown', not propagate to the gate's outer ``except``
    (which fails OPEN: the card stays ready and a paid review spawns past the cap)."""
    def boom(*a, **k):
        raise RuntimeError("db is locked")

    monkeypatch.setattr(kbd, broken, boom)
    task_id = kb.create_task(conn, title="review strategy-lab#104", assignee="reviewer")
    for _ in range(3):
        _real_429(conn, task_id)

    assert kbd._review_cost_gate(conn, task_id, "reviewer", dry_run=False) == "review_round_cap"
    task = kb.get_task(conn, task_id)
    assert task.status == "blocked" and task.block_kind == "needs_input"
    payload = _last_blocked_payload(conn, task_id)
    assert "quota stall cap" in payload.lower()
    assert "unknown" in payload
