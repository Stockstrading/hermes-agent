"""Kanban dispatcher guard-event helpers: churn-limited ``respawn_guarded`` logging and the 24h guard/churn counters.

Split out of ``hermes_cli.kanban_db`` / ``kanban_db_dispatch`` to keep both under their size ratchets. Leaf module:
``_json_or`` is imported late from ``kanban_db`` (import-cycle breaking).
"""

from __future__ import annotations

import re
import sqlite3
import time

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
