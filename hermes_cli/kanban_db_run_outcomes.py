"""Pure helpers split out of ``kanban_db`` / ``kanban_db_dispatch`` (file-size ratchet).

``_SUPERSEDING_RUN_OUTCOMES``: a run ending with one of these means the card has moved on
(completion, review handoff, verdict, block), so ``_end_run`` clears the stale
``last_failure_error`` and ``check_respawn_guard`` ignores it (#119070 follow-up).
``cancelled`` is deliberately NOT a member: nothing writes that outcome, and listing it would
silently disable the ``blocker_auth`` guard for any future failure path that starts using it.
Counter semantics: only the error TEXT is cleared; ``consecutive_failures`` is preserved (a
review/block handoff is not evidence the pathology cleared). The original error stays on
``task_runs.error`` and in the event log.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

_SUPERSEDING_RUN_OUTCOMES = frozenset({
    "completed", "review_requested", "changes_requested", "blocked",
})


def _first_line(text: Optional[str], limit: int) -> str:
    """First non-blank-stripped line of ``text`` capped at ``limit`` chars; "" when empty."""
    lines = (text or "").strip().splitlines()
    return lines[0][:limit] if lines else ""


def _opt_int(value: Any) -> Optional[int]:
    """``int(value)`` or ``None`` when ``value`` is ``None`` (NULL column passthrough)."""
    return int(value) if value is not None else None


def _json_or_null(obj: Any) -> Optional[str]:
    """JSON text for a payload/metadata column; falsy -> NULL."""
    return json.dumps(obj, ensure_ascii=False) if obj else None


def _error_fingerprint(error_text: str) -> str:
    """Normalize an error message (strip PIDs, timestamps) so same-root-cause errors group."""
    fp = re.sub(r'\bpid \d+\b', 'pid N', error_text[:80])
    fp = re.sub(r'\b\d{10,}\b', '<TS>', fp)
    return fp.lower().strip()
