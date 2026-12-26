"""Tests for the decomposer module + `hermes kanban decompose` CLI surface.

The auxiliary LLM client is mocked — no network calls. Tests exercise the
prompt plumbing, response parsing, DB writes (via the real DB helper),
and the assignee-fallback logic.
"""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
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


def _fake_aux_response(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    # decompose_task now routes through call_llm (see #35566) — mock it at
    # the source module so task config, extra_body, and retries stay out of
    # unit-test scope.
    return patch(
        "agent.auxiliary_client.call_llm",
        return_value=_fake_aux_response(content),
    )


def _patch_extra_body():
    # No-op shim retained for call-site compatibility: extra_body plumbing
    # now lives inside call_llm, which _patch_aux_client already mocks.
    return patch("agent.auxiliary_client.get_auxiliary_extra_body", return_value={})


def _patch_list_profiles(names: list[str]):
    """Pretend the named profiles exist. The decomposer uses
    profiles_mod.list_profiles() to build the roster + valid-set, and
    profiles_mod.profile_exists() to resolve orchestrator/default."""
    from types import SimpleNamespace
    fake_profiles = [
        SimpleNamespace(
            name=n, is_default=(i == 0), description=f"desc for {n}",
            description_auto=False, model="m", provider="p", skill_count=1,
        )
        for i, n in enumerate(names)
    ]
    return [
        patch("hermes_cli.profiles.list_profiles", return_value=fake_profiles),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x in names),
        patch("hermes_cli.profiles.get_active_profile_name", return_value=names[0] if names else "default"),
    ]


def test_decompose_with_fanout_creates_children(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship a feature", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "researcher", "parents": []},
            {"title": "build", "body": "code it", "assignee": "engineer", "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "researcher", "engineer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body():
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert outcome.fanout is True
    assert outcome.child_ids and len(outcome.child_ids) == 2

    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert root.status == "todo"
    assert c0.status == "ready"
    assert c1.status == "todo"
    assert c0.assignee == "researcher"
    assert c1.assignee == "engineer"


def test_decompose_fanout_children_inherit_root_assignee_when_unrouted(kanban_home):
    """Unrouted children fall back to the ROOT task's assignee, not
    the decomposer's active profile (#114294). The active profile here is ``private``
    (an incognito profile with no credentials), so the old fallback spawned
    workers that deadlocked on capability blockers."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="zdr", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    # get_active_profile_name() is mocked to names[0] = "private" — the
    # global default chain would resolve there without kanban.default_assignee.
    patches = _patch_list_profiles(["private", "zdr"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "zdr"
    assert c1.assignee == "zdr"
    # Same class for the root: no ``orchestrator_profile`` must not hand the
    # orchestration card to the dispatcher's own (here: incognito) profile.
    assert root.assignee == "zdr"


def test_decompose_explicit_default_assignee_wins_over_root_assignee(kanban_home):
    """An explicitly configured ``kanban.default_assignee`` stays
    authoritative for unroutable children; the root task's assignee only
    fills in when no explicit default is set (explicit config → card
    assignee → active profile)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="engineer", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["engineer", "docs", "private"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "docs"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "docs"
    assert c1.assignee == "docs"


def test_decompose_fanout_false_invalid_llm_assignee_uses_default(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="route me safely", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Tightened title",
        "body": "Route to fallback.",
        "assignee": "made_up",
    })

    patches = _patch_list_profiles(["orchestrator", "fallback"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "fallback"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.assignee == "fallback"


def test_decompose_task_reason_names_escalation_landed_during_the_call(kanban_home):
    """Round-6 MINOR 2: mirrors the kanban_specify twin -- the CAS refusal that
    fires when an escalation lands strictly DURING the (slow) LLM call must
    report ``"escalation landed during the call"``, not the generic
    "task moved out of triage before promotion". A mutation that replaces
    that string with a no-op silently passes every other test in this file."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Sneaked past the gate",
        "body": "b",
    })

    def _escalate_during_the_call(*args, **kwargs):
        # Simulates another worker's block_task hitting the recurrence limit
        # and landing block_loop_detected on this card while the LLM call this
        # process is making is still in flight.
        with kbc.connect() as conn2:
            with kb.write_txn(conn2):
                kb._append_event(conn2, tid, "block_loop_detected", None)
        return _fake_aux_response(llm_payload)

    mock_fn = MagicMock(side_effect=_escalate_during_the_call)
    patches = _patch_list_profiles(["orchestrator", "fallback"])
    for p in patches:
        p.start()
    try:
        with patch("agent.auxiliary_client.call_llm", mock_fn), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "fallback"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    mock_fn.assert_called_once()
    assert outcome.ok is False
    assert outcome.reason == "escalation landed during the call"
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.status == "triage"
    assert task.title != "Sneaked past the gate"


def test_load_routing_falls_back_to_defaults_when_config_unreadable(kanban_home, monkeypatch):
    """decompose_task promises ok=False on expected failures; a config read that raises (missing
    profile home, HomeInitializationError) must not escape _load_routing as an exception."""
    from hermes_cli import config as config_mod

    def _boom():
        raise FileNotFoundError("profile home is gone")

    monkeypatch.setattr(config_mod, "load_config_readonly", _boom)
    routing = decomp._load_routing()
    assert routing.default_assignee == "default" and routing.auto_promote is True


def test_decompose_returns_false_when_task_not_triage(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x")  # ready, not triage

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()
    assert outcome.ok is False


# ---------------------------------------------------------------------------
# list_triage_ids must not resurrect block_loop_detected escalations
# ---------------------------------------------------------------------------


def _running_task(conn, title="t"):
    tid = kb.create_task(conn, title=title, assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None
    return tid


def test_list_triage_ids_excludes_block_loop_detected(kanban_home):
    """A triage card whose latest event is block_loop_detected is a human-gated
    escalation; the auto-decompose sweep must not pick it back up (that is
    exactly the storm this fix stops)."""
    with kbc.connect() as conn:
        tid = _running_task(conn)
        kb.block_task(conn, tid, reason="x", kind="capability")
        kb.unblock_task(conn, tid)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        kb.block_task(conn, tid, reason="x", kind="capability")
        assert kb.get_task(conn, tid).status == "triage"

    assert tid not in decomp.list_triage_ids()


def test_list_triage_ids_includes_fresh_triage_card(kanban_home):
    """A plain one-liner idea card in triage (no block_loop_detected event at
    all) must still be picked up — only the escalation kind is excluded."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="idea", triage=True)
        assert kb.get_task(conn, tid).status == "triage"

    assert tid in decomp.list_triage_ids()


# ---------------------------------------------------------------------------
# Rule 6 routing guard (ADR t_f526b652): log-only, assignee is NOT rewritten
# in this phase.
# ---------------------------------------------------------------------------


def test_implement_card_routed_to_release_reviewer_gets_log_only_audit_comment(kanban_home):
    """An 'implement feature X' card the LLM routes to release-reviewer gets a
    log-only audit comment; the assignee is left exactly as the LLM picked it."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="implement feature X", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Implement feature X end to end",
        "body": "Add the new endpoint and wire it up.",
        "assignee": "release-reviewer",
    })

    patches = _patch_list_profiles(["backend-dev", "release-reviewer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "backend-dev"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        comments = kb.list_comments(conn, tid)
    assert task is not None
    # Assignee is untouched in this phase — it was empty, the LLM's pick is honoured as-is.
    assert task.assignee == "release-reviewer"
    bodies = [c.body for c in comments]
    assert any("routing-guard mismatch" in b and "release-reviewer" in b for b in bodies)


def test_review_pr_card_routed_to_backend_dev_gets_symmetric_audit_comment(kanban_home):
    """A 'Review PR #50' card the LLM routes to backend-dev gets the symmetric
    audit comment (review request landed on a dev profile)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="Review PR #50", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Review PR #50",
        "body": "Review https://github.com/org/repo/pull/50 for correctness.",
        "assignee": "backend-dev",
    })

    patches = _patch_list_profiles(["backend-dev", "release-reviewer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "backend-dev"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        comments = kb.list_comments(conn, tid)
    assert task is not None
    assert task.assignee == "backend-dev"
    bodies = [c.body for c in comments]
    assert any("routing-guard mismatch" in b and "backend-dev" in b for b in bodies)


def test_design_note_card_for_platform_architect_untouched_no_comment(kanban_home):
    """A genuine 'Design note:' card routed to platform-architect (neither a dev
    nor a review-only profile) is untouched — no guard comment."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="Design note: routing guard", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Design note: routing guard",
        "body": "Write the ADR for the routing guard.",
        "assignee": "platform-architect",
    })

    patches = _patch_list_profiles(["platform-architect", "backend-dev", "release-reviewer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "backend-dev"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        comments = kb.list_comments(conn, tid)
    assert task is not None
    assert task.assignee == "platform-architect"
    bodies = [c.body for c in comments]
    assert not any("routing-guard mismatch" in b for b in bodies)


def test_decompose_schema_endpoint_ui_task_fans_into_ordered_children(kanban_home):
    """A three-step ordered split (schema -> endpoint -> UI) returned by the
    LLM is created as a chain: the split itself is an LLM judgement the
    prompt only advises on, so this proves the plumbing keeps the order the
    LLM asked for. Each child's parent edge is exactly the previous child,
    and only the head of the chain is ready."""
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn,
            title="add watchlist sync: schema + endpoint + UI screen",
            body=(
                "Add a watchlist_sync table (schema/contract change), a new "
                "FastAPI endpoint to read/write it, and a React Native screen "
                "that calls the endpoint."
            ),
            triage=True,
        )

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "schema, then the endpoint wiring, then the UI screen",
        "tasks": [
            {"title": "add watchlist_sync schema", "body": "migration",
             "assignee": "backend-dev", "parents": []},
            {"title": "wire watchlist endpoint", "body": "FastAPI route",
             "assignee": "backend-dev", "parents": [0]},
            {"title": "watchlist screen", "body": "RN screen",
             "assignee": "frontend-dev", "parents": [1]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "backend-dev", "frontend-dev"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body():
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert outcome.fanout is True
    assert outcome.child_ids and len(outcome.child_ids) >= 3

    with kbc.connect() as conn:
        children = [kb.get_task(conn, cid) for cid in outcome.child_ids]

    # First (schema) child has no parent, so it is immediately ready; the
    # endpoint and UI children are ordered after it per the stated sequence.
    assert children[0].status == "ready"
    assert children[1].status == "todo"
    assert children[2].status == "todo"
    assert children[0].assignee == "backend-dev"
    assert children[2].assignee == "frontend-dev"

    with kbc.connect() as conn:
        edges = [kb.parent_ids(conn, cid) for cid in outcome.child_ids]
    assert edges == [[], [outcome.child_ids[0]], [outcome.child_ids[1]]]
