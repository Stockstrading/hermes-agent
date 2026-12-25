"""Kanban dispatcher guard-event helpers: churn-limited ``respawn_guarded`` logging and the 24h guard/churn counters.

Split out of ``hermes_cli.kanban_db`` / ``kanban_db_dispatch`` to keep both under their size ratchets. Leaf module:
``_json_or`` is imported late from ``kanban_db`` (import-cycle breaking).
"""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any
from typing import Iterable
from typing import Optional

# A card parked on "active_pr" (waiting on review/merge) or "recent_success"
# (waiting on the owner to act on a just-finished run) can sit for the full
# guard window while the dispatcher re-checks it every tick. Re-checking is
# cheap; writing a fresh ``respawn_guarded`` event every tick is not — it is
# the single largest source of task_events churn (finding F10: 32,788
# respawn_guarded events / 30 days, almost all repeats of the same reason for
# the same still-parked card). Treat "same reason, same task, within this
# window" as the equivalent of a dedicated waiting_on_pr/waiting_on_owner
# state: still skip the spawn every tick, but only log the reason once per
# window instead of once per tick.
RESPAWN_GUARD_EVENT_REANNOUNCE_SECONDS = 3600  # 1 hour

# Within this window a GitHub PR URL in a comment blocks re-spawn.
RESPAWN_GUARD_PR_WINDOW = 86400  # 24 hours

RESPAWN_GUARD_PR_URL_RE = re.compile(
    r"https?://github\.com/[^/\s]+/[^/\s]+/pull/\d+",
    re.IGNORECASE,
)


def guard_event_counts(conn: sqlite3.Connection, *, window_seconds: int = 86400) -> dict:
    """Counts of dispatcher guard/churn event kinds in the trailing window.

    Surfaces the same signals used to diagnose kanban churn (F10: 32,788
    ``respawn_guarded`` / 280 ``block_loop_detected`` / 835 ``unblocked``
    events in 30 days) so a daily digest can show the trend instead of
    requiring an ad-hoc SQL query after the fact.
    """
    cutoff = int(time.time()) - int(window_seconds)
    counts: dict[str, int] = {}
    distinct_guarded = 0
    # One statement = one snapshot, so the raw and distinct counts agree.
    for row in conn.execute(
        "SELECT kind, COUNT(*) AS n, COUNT(DISTINCT task_id) AS tasks "
        "FROM task_events "
        "WHERE created_at >= ? AND kind IN "
        "('respawn_guarded', 'block_loop_detected', 'unblocked', "
        "'auto_blocked', 'rate_limited') "
        "GROUP BY kind",
        (cutoff,),
    ):
        counts[row["kind"]] = int(row["n"])
        if row["kind"] == "respawn_guarded":
            distinct_guarded = int(row["tasks"])
    return {
        "window_seconds": int(window_seconds),
        "respawn_guarded": counts.get("respawn_guarded", 0),
        "respawn_guarded_distinct_tasks": distinct_guarded,
        "block_loop_detected": counts.get("block_loop_detected", 0),
        "unblocked": counts.get("unblocked", 0),
        "auto_blocked": counts.get("auto_blocked", 0),
        "rate_limited": counts.get("rate_limited", 0),
    }


def respawn_guard_event_due(
    conn: sqlite3.Connection, task_id: str, reason: str, *, now: int,
) -> bool:
    """True iff a fresh ``respawn_guarded`` event for ``reason`` is worth logging.

    Equivalent of a waiting_on_pr/waiting_on_owner state (see
    ``RESPAWN_GUARD_EVENT_REANNOUNCE_SECONDS``): the dispatcher still skips
    the spawn every tick, but the SAME reason for the SAME task logs at most
    once per reannounce window. A reason CHANGE (e.g. ``active_pr`` ->
    ``recent_success``) always logs immediately — that is new information.
    """
    row = conn.execute(
        "SELECT payload, created_at FROM task_events "
        "WHERE task_id = ? AND kind = 'respawn_guarded' "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return True
    from hermes_cli.kanban_db import _json_or

    last_payload = _json_or(row["payload"]) or {}
    if last_payload.get("reason") != reason:
        return True
    last_at = row["created_at"]
    if last_at is None:
        return True
    return (now - int(last_at)) >= RESPAWN_GUARD_EVENT_REANNOUNCE_SECONDS


_RESPAWN_GUARD_PR_URL_PARTS_RE = re.compile(
    r"https?://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", re.IGNORECASE)
_RESPAWN_GUARD_PR_SHORTHAND_RE = re.compile(r"\bPR\s*#?\s*(\d+)", re.IGNORECASE)


def _pr_refs(text: Optional[str]) -> set[str]:
    """Return the PR references in ``text`` as a comparable set.

    A full URL yields BOTH ``owner/repo#n`` (lowercased) and the bare ``#n``; a
    shorthand ``PR #n`` / ``PR n`` / ``PR#n`` yields ``#n``. Empty/None text
    yields an empty set.

    Bare numbers are compared too on purpose: a card titled "review PR #50" and
    a worker comment linking ``.../pull/50`` are the SAME PR, and treating them
    as two different PRs makes the respawn guard starve the card forever (see
    step 4 of :func:`check_respawn_guard`). The repo-qualified form is kept as
    well so two different repos' ``#50`` can still be told apart when both
    sides spell the URL out.
    """
    if not text:
        return set()
    refs: set[str] = set()
    for repo, num in _RESPAWN_GUARD_PR_URL_PARTS_RE.findall(text):
        refs.add(f"{repo.lower()}#{num}")
        refs.add(f"#{num}")
    for num in _RESPAWN_GUARD_PR_SHORTHAND_RE.findall(text):
        refs.add(f"#{num}")
    return refs

def _pr_url_refs(text: Optional[str]) -> set[str]:
    """``_pr_refs`` restricted to refs spelled as a full PR URL.

    Used on the COMMENT side of the respawn guard: the bare ``PR #n`` shorthand
    that ``_pr_refs`` accepts is right for reading what a card is about, but on
    a comment it makes any passing mention of another PR ("same bug as PR #107")
    look like a brand-new PR and re-arm the 24h window.
    """
    if not text:
        return set()
    refs: set[str] = set()
    for repo, num in _RESPAWN_GUARD_PR_URL_PARTS_RE.findall(text):
        refs.add(f"{repo.lower()}#{num}")
        refs.add(f"#{num}")
    return refs


def comment_names_new_pr(title, body):
    """Predicate: does a comment body name a PR the card (``title`` + ``body``) does not already name?

    A repo-qualified ref whose bare ``#50`` the card already names is the same PR: a
    title saying "review PR #50" cannot spell the repo out. ``title``/``body`` may be raw
    DB values (bytes/str/None); they are read through ``kanban_db._lossy_text``.
    """
    from hermes_cli import kanban_db as _kb

    known = _pr_refs(f"{_kb._lossy_text(title) or ''}\n{_kb._lossy_text(body) or ''}")

    def _names_new_pr(text: str) -> bool:
        if not RESPAWN_GUARD_PR_URL_RE.search(text):
            return False
        return any(f"#{r.rsplit('#', 1)[-1]}" not in known for r in _pr_url_refs(text) - known)

    return _names_new_pr


def describe_suppression(results: Iterable[Optional[Any]]) -> str:
    """One line naming why the tick(s) held ready work back, or ``""``.

    ``active_pr=1, recent_success=2, rate_limited=1, skipped_locked=1,
    memory_pressure=critical`` — the respawn-guard reasons counted per task
    plus the tick-level holds. Feeds the "dispatcher stuck" warnings of the
    CLI daemon and the embedded gateway dispatcher, which otherwise report a
    bare zero-spawn count while ``hermes kanban tail`` is the only place the
    guard reason is written (#111910).
    """
    counts: dict[str, int] = {}
    pressure: Optional[str] = None
    for res in results:
        if res is None:
            continue
        for _task_id, reason in res.respawn_guarded:
            counts[reason] = counts.get(reason, 0) + 1
        if res.rate_limited:
            counts["rate_limited"] = counts.get("rate_limited", 0) + len(res.rate_limited)
        if res.skipped_locked:
            counts["skipped_locked"] = counts.get("skipped_locked", 0) + 1
        if res.memory_pressure:
            pressure = res.memory_pressure
    parts = [f"{k}={v}" for k, v in sorted(counts.items())]
    if pressure:
        parts.append(f"memory_pressure={pressure}")
    return ", ".join(parts)


def note_skipped_nonspawnable(conn: sqlite3.Connection, task_id: str, assignee: str) -> None:
    """Append ``skipped_nonspawnable`` unless it is already the card's newest event for this assignee."""
    from hermes_cli import kanban_db as _kb

    with _kb.write_txn(conn):
        last = conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (task_id,)).fetchone()
        if (last is None or last["kind"] != "skipped_nonspawnable"
                or last["payload"] != _kb._json_or_null({"assignee": assignee})):
            _kb._append_event(conn, task_id, "skipped_nonspawnable", {"assignee": assignee})
