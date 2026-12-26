"""Review-lane cost controls for the Kanban dispatcher, and the PR-reference parsing
the respawn guard shares with them.

- Review cost gate: per-PR round cap, duplicate-review detection (also re-checked
  inside the claim transaction through :func:`claim_veto`), ambiguous PR refs park
  the card for the owner.
- Review dedupe: an APPROVAL on an unchanged PR head whose required checks are green
  is replayed instead of paying for another review (:func:`replay_unchanged_approval`).
- Rule 3: round >= 2 reviewers get a delta-only handoff comment
  (:func:`post_round_delta_context`).

Split out of ``hermes_cli.kanban_db_dispatch``; origin-resident helpers are reached
late-bound via ``_kb`` / ``_kbd`` (import-cycle breaking).
"""

from __future__ import annotations

import functools
import logging
import re
import sqlite3
import time
from typing import Callable
from typing import Optional

# Same logger as kanban_db / kanban_db_dispatch (they log through ``_kb._log``).
_log = logging.getLogger("hermes_cli.kanban_db")
_SHA_RE = re.compile(r"[0-9a-f]{40}")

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
    step 4 of ``kanban_db_dispatch.check_respawn_guard``). The repo-qualified form
    is kept as well so two different repos' ``#50`` can still be told apart when
    both sides spell the URL out.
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


def card_pr_refs(title: Optional[str], body: Optional[str]) -> set[str]:
    """The PR refs a card already names (title + body), for :func:`comment_names_new_pr`."""
    return _pr_refs(f"{_kb._lossy_text(title) or ''}\n{_kb._lossy_text(body) or ''}")


def comment_names_new_pr(known: set[str], body: str) -> bool:
    """Whether a comment links a PR the card does not already name (``known``).

    A review/fix card whose whole subject IS an existing PR re-posts that same
    link in discussion; counting it re-armed the respawn guard's 24h window on
    every such comment, a livelock (2026-09-16: ~3,700 ``respawn_guarded`` events
    in 6h across 11 starved cards). A repo-qualified ref whose bare ``#50`` the
    card already names is the same PR: a title saying "review PR #50" cannot
    spell the repo out.
    """
    if not _kbd.RESPAWN_GUARD_PR_URL_RE.search(body):
        return False
    return any(f"#{r.rsplit('#', 1)[-1]}" not in known for r in _pr_url_refs(body) - known)


def _is_handoff_event(kind: str, payload: Optional[str]) -> bool:
    """Only an ``assigned`` event that moves the card to a DIFFERENT profile is
    a handoff. A no-op re-assign (dev→dev via CLI/dashboard/``reassign
    --reclaim``), an unassign, or the dispatcher's own
    ``kanban.default_assignee`` write would otherwise lift ``active_pr`` for
    the very implementer that opened the PR. Events without ``from`` (written
    before it was recorded) are not trusted as handoffs — fail closed."""
    if kind != "assigned":
        return True
    data = _kb._json_or(payload, {})
    if not isinstance(data, dict) or data.get("source") == "kanban.default_assignee":
        return False
    to = data.get("assignee")
    return bool(to) and "from" in data and data["from"] != to


def active_pr_guard(conn: sqlite3.Connection, task_id: str, title: Optional[str],
                    body: Optional[str], now: int) -> Optional[str]:
    """Respawn-guard step 4: ``"active_pr"`` when a comment in the last
    ``RESPAWN_GUARD_PR_WINDOW`` links a PR the card does not already name
    (:func:`comment_names_new_pr`) and no handoff event followed it, else None."""
    known = card_pr_refs(title, body)
    pr_times = [t for t, c in _kbd._rows_since(conn, "task_comments", task_id, now - _kbd.RESPAWN_GUARD_PR_WINDOW,
                                               cols=", body", unreadable=now)  # duplicate-PR risk: fail closed
                if comment_names_new_pr(known, _kb._lossy_text(c["body"]) or "")]
    if not pr_times:
        return None
    # Strictly after: a same-second tie stays guarded (fail closed).
    if any(_is_handoff_event(e["kind"], e["payload"]) for _, e in _kbd._rows_since(
            conn, "task_events", task_id, max(pr_times),
            "AND kind IN ('assigned', 'changes_requested', 'review_reopened')", cols=", kind, payload", strict=True)):
        return None
    return "active_pr"


# --- Review cost gate (local patch 2026-09-29, owner-approved) ---------------
# Reviews used ~76% of all Claude tokens (1,384 review runs on 133 PRs in 10
# days, up to 16 gate-1 rounds on one PR, two review cards per round). The
# round cap in the SOULs was only checked by the model AFTER a full paid review,
# so it is enforced here, at spawn time, before any model call.
_REVIEW_GATE_PROFILES = ("reviewer", "release-reviewer")
_REVIEW_ROUND_CAP = 4  # verdict runs per gate per PR; the next one needs the owner (raised 2 -> 4 by the owner 2026-10-08)
# Owner-granted extra rounds for specific PRs (2026-10-08: 3 more rounds each, then report readiness).
# 2026-10-27 11:58 IDT owner decision 259: review cap 8 for ADR-037 sub-second perf PRs (marketdata/candle/indicator + gitops#397)
# 2026-10-27 owner: ai-stocktrading#589 review cap 12 (more than 10 rounds, make it ready to merge)
_REVIEW_ROUND_CAP_BY_PR = {'strategy-api#431': 6, 'instruments-api#101': 9, 'oke-platform-gitops#267': 9, 'indicator-api#133': 8, 'risk-api#56': 6, 'execution-service#337': 7, 'strategy-api#356': 6, 'strategy-api#355': 6, 'backtest-api#47': 8, 'credentials-service#25': 7, 'trading-config-api#32': 5, 'strategy-api#346': 7, 'strategy-api#340': 7, 'strategy-api#334': 7, 'account-pod-provisioner#12': 7, 'strategy-lab#27': 8, 'strategy-lab#28': 7, 'bff-api#141': 11, 'ai-stocktrading#560': 7, 'execution-service#308': 7, 'ai-stocktrading#531': 10, 'strategy-api#276': 9, 'account-pod-provisioner#7': 7, 'ai-stocktrading#535': 9, 'execution-service#326': 9, 'oke-platform-gitops#241': 12, 'ai-stocktrading#546': 6, 'ai-stocktrading#533': 3, 'strategy-lab#33': 10, 'ai-stocktrading#532': 8, 'bff-api#144': 7, 'bff-api#150': 7, 'oke-platform-gitops#228': 18, 'oke-platform-gitops#333': 7, 'oke-platform-gitops#336': 28, 'ai-stocktrading#538': 7, 'ai-stocktrading#551': 8, 'ai-stocktrading#552': 7, 'risk-api#51': 7, 'strategy-api#335': 7, 'strategy-api#298': 8, 'strategy-api#245': 11, 'strategy-api#304': 9, 'account-pod-provisioner#11': 7, 'strategy-api#319': 9, 'strategy-api#243': 16, 'indicator-api#96': 15, 'strategy-api#237': 16, 'strategy-api#339': 6, 'strategy-api#313': 7, 'strategy-api#352': 5, 'execution-service#329': 9, 'strategy-lab#37': 7, 'indicator-api#118': 10, 'ai-stocktrading#558': 5, 'bff-api#157': 10, 'strategy-api#342': 7, 'execution-service#332': 6, 'trading-router#18': 10, 'bff-api#156': 6, 'bff-api#162': 6, 'candle-api#63': 7, 'oke-platform-gitops#343': 5, 'strategy-api#381': 9, 'strategy-api#382': 9, 'strategy-api#383': 9, 'strategy-api#414': 8, 'strategy-lab#46': 8, 'candle-api#68': 9, 'strategy-api#360': 9, 'oke-platform-gitops#373': 7, 'oke-platform-gitops#376': 7, 'external-data-service#144': 7, 'bff-api#170': 7, 'ai-stocktrading#570': 8, 'bff-api#164': 10, 'bff-api#165': 8, 'bff-api#166': 8, 'strategy-api#387': 8, 'strategy-api#391': 8, 'strategy-api#397': 8, 'oke-platform-gitops#383': 6, 'strategy-api#440': 12, 'bff-api#178': 6, 'trading-config-api#39': 6, 'marketdata-api#126': 8, 'marketdata-api#130': 8, 'candle-api#74': 8, 'candle-api#76': 8, 'candle-api#77': 9, 'candle-api#78': 9, 'indicator-api#142': 8, 'indicator-api#143': 11, 'oke-platform-gitops#397': 10, 'ai-stocktrading#589': 12, 'oke-platform-gitops#393': 9, 'oke-platform-gitops#400': 8, 'candle-api#86': 7, 'indicator-api#156': 7, 'marketdata-api#131': 9, 'oke-platform-gitops#404': 8, 'oke-platform-gitops#398': 5, 'indicator-api#152': 7, 'indicator-api#149': 6, 'indicator-api#153': 7, 'candle-api#80': 5, 'candle-api#89': 6, 'candle-api#85': 6, 'candle-api#83': 6, 'indicator-api#151': 6, 'oke-platform-gitops#391': 6, 'oke-platform-gitops#396': 6, 'oke-platform-gitops#384': 6, 'oke-platform-gitops#349': 6, 'oke-platform-gitops#316': 6, 'oke-platform-gitops#310': 6, 'oke-platform-gitops#299': 6, 'ai-stocktrading#591': 6, 'oke-platform-gitops#424': 9, 'oke-platform-gitops#425': 9, 'oke-platform-gitops#418': 10, 'oke-platform-gitops#419': 11, 'candle-api#106': 10, 'candle-api#107': 9, 'indicator-api#163': 9, 'indicator-api#181': 9, 'strategy-api#469': 9, 'strategy-api#462': 9, 'strategy-api#463': 9, 'strategy-api#464': 9, 'candle-api#109': 10, 'candle-api#110': 9, 'candle-api#111': 9, 'candle-api#112': 9, 'candle-api#113': 9, 'candle-api#114': 9, 'indicator-api#189': 10, 'indicator-api#190': 9, 'strategy-api#470': 10, 'strategy-api#472': 9, 'strategy-api#473': 9, 'oke-platform-gitops#430': 9, 'oke-platform-gitops#433': 9}  # 2026-10-28 owner decisions 307 (#149 5->6), 308 (#153 4->5), 309 (#131 6->7), 310 (#80 4->5); 2026-10-24 owner: two additional review rounds for every still-open PR currently blocked by the round cap
  # 2026-10-30 owner: +5 review rounds for the open latency-plan PRs (candle-api#109 4->10, candle-api#110 4->9, candle-api#111 4->9, candle-api#112 4->9, candle-api#113 4->9, candle-api#114 4->9, indicator-api#189 4->10, indicator-api#190 4->9, strategy-api#470 4->10, strategy-api#472 4->9, strategy-api#473 4->9, oke-platform-gitops#430 4->9, oke-platform-gitops#433 4->9)
  # 2026-10-30 owner: +5 review rounds for the open latency-plan PRs (oke-platform-gitops#424 4->9, oke-platform-gitops#425 4->9, oke-platform-gitops#418 4->10, oke-platform-gitops#419 4->11, candle-api#106 4->10, candle-api#107 4->9, indicator-api#163 4->9, indicator-api#181 4->9, strategy-api#469 4->9, strategy-api#440 6->12, strategy-api#462 4->9, strategy-api#463 4->9, strategy-api#464 4->9)
  # 2026-10-12 owner: +3 for #141/#560/#533, +2 for #308/#531/#546; 2026-10-12 owner (2nd batch): +3 rounds for strategy-api#276, account-pod-provisioner#7, ai-stocktrading#531/#535, execution-service#326, oke-platform-gitops#241; 2026-10-18 13:06 owner: +1 #245/#237/#304/#339/#313/#352/#346/#276, exec #337/#329, backtest #47, lab #33/#37, indicator #118, AI #558, bff #157; +2 strategy #342, exec #332, router #18, bff #156/#162 (cap = rounds used + N); 2026-10-18 14:13 owner: +1 indicator-api#118 and execution-service#329 (post-fix reviews); 2026-10-19 owner: candle-api#63 -> 7, credentials-service#25 -> 7, oke-platform-gitops#343 -> 5; 2026-10-19 owner (2nd): strategy-api#381/#382/#383 -> 6; 2026-10-21 owner (Option A): +3 rounds on today's active PRs; 2026-10-28 owner decisions 273-278: gitops#400 -> 5, candle#78 -> 9, candle#77 -> 9, indicator#143 -> 9, gitops#393 -> 9
  # 2026-10-28 21:59 IDT owner request d372 (push indicator/candle/gitops/AI PRs to review, more rounds): +2 for PRs at or near cap: candle-api#89 4->6, candle-api#85 4->6, candle-api#83 4->6, indicator-api#143 9->11, indicator-api#156 5->7, indicator-api#153 5->7, indicator-api#152 5->7, indicator-api#151 4->6, marketdata-api#131 7->9, oke-platform-gitops#404 6->8, oke-platform-gitops#400 6->8, oke-platform-gitops#397 8->10, oke-platform-gitops#391 4->6, oke-platform-gitops#396 4->6, oke-platform-gitops#384 4->6, oke-platform-gitops#349 4->6, oke-platform-gitops#316 4->6, oke-platform-gitops#310 4->6, oke-platform-gitops#299 4->6, ai-stocktrading#591 4->6
_REVIEW_MIN_RUN_SECONDS = 120  # shorter runs are crashes / synthesized block runs
_REVIEW_LOOKBACK_SECONDS = 0  # 0 = no window: owner caps are absolute ("rounds used + N"); a 30-day window let #237's 14 rounds expire (2026-10-19 owner fix)
_REVIEW_CAP_MARKER = "review round cap"
# Quota-stall cap (card t_480b842d, recut per decision 558): a spawn that hit a provider
# quota wall before producing a verdict costs nothing but still occupies a dispatch slot
# forever if left uncounted. 3 stalls -> the same owner escalation as a real round cap
# hit, via its OWN marker so the two caps' "owner unblocked -> one more round" grace
# windows never bleed into each other. Fixed, no per-PR overrides (nothing has needed
# one) -- unlike _REVIEW_ROUND_CAP_BY_PR, which stays untouched by this cap.
#
# What counts as a stall is decided by an EXPLICIT per-run signal, never by the card's
# current state or by a generic outcome shared by several causes (review PR#15 round 2):
#   1. ``outcome = 'rate_limited'``: the dispatcher's dead-worker sweep wrote it because
#      the worker exited with KANBAN_RATE_LIMIT_EXIT_CODE (the real 429 / quota wall,
#      ``_classify_dead_worker``). Always a stall, whatever the run length or card state.
#   2. ``outcome = 'scheduled'`` AND the run summary (the ``kanban_schedule`` reason)
#      carries ``_QUOTA_STALL_RUN_MARKER``: a reviewer that parks itself for a quota
#      wall says so. A plain ``scheduled`` run (waiting for CI, an engine down, a human
#      or dashboard schedule) is NOT a stall.
# Deliberately NOT counted: ``blocked`` runs. The gate's own owner escalation
# (``_block_review_for_owner``) synthesizes one, and block_kind survives unblock.
_QUOTA_STALL_CAP = 3
_QUOTA_STALL_CAP_MARKER = "quota stall cap"
_QUOTA_STALL_RUN_MARKER = "QUOTA_STALL="  # case-sensitive (matched with instr(), never LIKE)
_PR_URL_FULL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_REVIEW_PR_URL_RE = re.compile(r"github\.com/[^/\s]+/([^/\s]+)/pull/(\d+)", re.IGNORECASE)
_REVIEW_PR_TITLE_RE = re.compile(
    r"\b([A-Za-z][\w.]*-[\w.-]*[A-Za-z0-9])\s*(?:PR\s*)?#(\d+)\b", re.IGNORECASE)
# Every run by a gate profile that lasted >= _REVIEW_MIN_RUN_SECONDS and ended in one of
# these outcomes was a paid review, so it counts toward the round cap (cost control).
_REVIEW_PAID_OUTCOMES = ("completed", "changes_requested", "blocked", "review_requested")
# Only these outcomes are a reviewer VERDICT that a delta review (Rule 3) can build on.
_REVIEW_VERDICT_OUTCOMES = ("completed", "changes_requested")


def _norm_repo(name: str) -> str:
    n = (name or "").lower().removesuffix(".git")
    return n.removeprefix("etoro-")


def _card_pr_keys(title: Optional[str], body: Optional[str]) -> set[str]:
    """``repo#n`` keys for the PR a card is ABOUT. The title decides; the body
    only counts via a repo-qualified reference (full PR URL or textual
    ``repo PR #n``) when the title names none (a body often cites other PRs
    in passing, which must not merge two PRs' round counts).

    Both qualified forms are checked in the body fallback (not just the URL
    form) so this stays in lockstep with ``_resolve_card_pr_keys`` -- a
    diverging, URL-only body fallback here let a card with a bare ``PR #n``
    title and a textual (non-URL) repo mention in the body silently miss its
    per-PR round count (round-2 finding F3)."""
    t = _kb._lossy_text(title) or ""
    keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_URL_RE.findall(t)}
    keys |= {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_TITLE_RE.findall(t)}
    if not keys:
        b = _kb._lossy_text(body) or ""
        keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_URL_RE.findall(b)}
        keys |= {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_TITLE_RE.findall(b)}
    return keys


_BARE_PR_REF_RE = re.compile(
    r"(?:\bPR\s*#|pull\s*request\s*#?|/pull/)(\d+)", re.IGNORECASE)


def _body_repo_pr_keys(body: Optional[str]) -> set[str]:
    """Repo-qualified PR mentions anywhere in a body (full URLs and ``repo PR #n``)."""
    b = _kb._lossy_text(body) or ""
    keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_URL_RE.findall(b)}
    keys |= {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_TITLE_RE.findall(b)}
    return keys


def _unconsumed_text(text: str) -> str:
    """``text`` with spans already matched by the repo-qualified PR regexes
    (full URL, textual ``repo PR #n``) blanked out, so a bare-number scan
    never re-derives a number from inside a qualified mention it has already
    been credited for (and never treats a relative ``/pull/N`` inside a full
    ``github.com/.../pull/N`` URL as a second, separate bare reference)."""
    spans = [m.span() for m in _REVIEW_PR_URL_RE.finditer(text)]
    spans += [m.span() for m in _REVIEW_PR_TITLE_RE.finditer(text)]
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for i in range(start, end):
            chars[i] = " "
    return "".join(chars)


def _resolve_card_pr_keys(conn: Optional[sqlite3.Connection], task_id: Optional[str],
                          title: Optional[str], body: Optional[str]) -> tuple[set[str], bool]:
    """``(keys, ambiguous)`` for the PR a card is about.

    Resolution order: a repo-qualified PR reference in the TITLE always decides,
    full stop. Only when the title names none do we fall back to a bare ``PR #n``
    on the card (title or body), confirmed ONLY by a STRUCTURAL source: a full PR
    URL (someone pasted the actual link) or a parent card's own resolved PR key
    (system-maintained linkage). A purely textual ``repo PR #n`` body mention is
    never enough to confirm a bare number on its own: free-form prose can
    coincidentally (or adversarially) cite an unrelated PR that happens to share
    the same bare number as the one in the title -- that is exactly the
    misattribution round-2 finding F1 caught (``_resolve_card_pr_keys(None, None,
    "Review PR #329", "See unrelated other-repo PR #329 for context.")`` used to
    resolve to ``{'other-repo#329'}`` non-ambiguously). When the card names no
    bare number at all, a single repo-qualified body mention (URL or textual) is
    safe because nothing else on the card could disagree with it.

    ``ambiguous`` is True when nothing resolves to exactly one PR but the card still
    names a PR number -- the review cost gate blocks such a card instead of letting it
    run uncapped (2026-10-18 owner rule: a specifier rewrite to "Review PR #329" with
    no repo had silently dropped the per-PR round cap)."""
    t = _kb._lossy_text(title) or ""
    title_keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_URL_RE.findall(t)}
    title_keys |= {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_TITLE_RE.findall(t)}
    if title_keys:
        return title_keys, False
    b = _kb._lossy_text(body) or ""
    nums = set(_BARE_PR_REF_RE.findall(_unconsumed_text(t)))
    nums |= set(_BARE_PR_REF_RE.findall(_unconsumed_text(b)))
    url_keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_URL_RE.findall(b)}
    textual_keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_TITLE_RE.findall(b)}
    body_keys = url_keys | textual_keys
    parent_keys: set[str] = set()
    if conn is not None and task_id:
        try:
            for p in conn.execute(
                "SELECT t.title, t.body FROM task_links l JOIN tasks t ON t.id = l.parent_id "
                "WHERE l.child_id = ?", (task_id,),
            ).fetchall():
                parent_keys |= _card_pr_keys(p[0], p[1]) or _body_repo_pr_keys(p[1])
        except sqlite3.Error:
            parent_keys = set()
    if not nums:
        # No PR number on the card itself: parents only say what the card came FROM
        # (e.g. a review of a NEW redo PR whose parent names the old PR), so they never
        # pin a PR here. A lone repo-qualified body mention still does.
        return (body_keys, False) if len(body_keys) == 1 else (set(), bool(body_keys))
    strong = {k for k in (url_keys | parent_keys) if k.rsplit("#", 1)[1] in nums}
    if len(strong) == 1:
        return strong, False
    return set(), True


def _match_card_pr_keys(conn: Optional[sqlite3.Connection], task_id: Optional[str],
                         title: Optional[str], body: Optional[str]) -> set[str]:
    """Best-effort PR keys for MATCHING a card against an already-known PR --
    used only for historical round-counting (``_paid_review_runs``) and
    duplicate-review detection, NEVER for admitting a new card.

    Round-3 finding F4 (MAJOR): round-2's F1 tightening correctly makes
    ``_resolve_card_pr_keys`` refuse to ADMIT a bare-title/textual-body card
    on the strength of a textual body mention alone, but using that same
    strict result to match HISTORY silently dropped a legacy card's prior
    verdict run out of the round-cap and duplicate-review accounting the
    moment a later, repo-qualified card named the same PR (measured: 91 live
    cards flipped resolved -> ambiguous, 5 PR/profile round counts crossed
    their cap boundary). A textual-only body mention counts here even though
    it never confirms a bare number for admission.

    Round-4 finding F5 (MAJOR): the nums-present branch below used to return
    the FULL union of URL/textual/parent candidates for a confirmed number
    with no check that they agree on one repo, unlike ``_resolve_card_pr_keys``
    (which goes ambiguous on >1 distinct candidate). A card body with two
    DISAGREEING repo-qualified mentions of the same bare number -- e.g. a
    follow-up card naming its own PR plus an unrelated "see also" link that
    happens to share the number -- returned BOTH keys, letting one historical
    run double-count toward two different PRs' round caps or falsely trip
    ``duplicate_review_running`` for either. Now rejects (returns ``set()``)
    whenever the confirmed candidates disagree, same as the admission resolver."""
    t = _kb._lossy_text(title) or ""
    title_keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_URL_RE.findall(t)}
    title_keys |= {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_TITLE_RE.findall(t)}
    if title_keys:
        return title_keys
    b = _kb._lossy_text(body) or ""
    nums = set(_BARE_PR_REF_RE.findall(_unconsumed_text(t)))
    nums |= set(_BARE_PR_REF_RE.findall(_unconsumed_text(b)))
    url_keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_URL_RE.findall(b)}
    textual_keys = {f"{_norm_repo(r)}#{n}" for r, n in _REVIEW_PR_TITLE_RE.findall(b)}
    body_keys = url_keys | textual_keys
    parent_keys: set[str] = set()
    if conn is not None and task_id:
        try:
            for p in conn.execute(
                "SELECT t.title, t.body FROM task_links l JOIN tasks t ON t.id = l.parent_id "
                "WHERE l.child_id = ?", (task_id,),
            ).fetchall():
                parent_keys |= _card_pr_keys(p[0], p[1])
        except sqlite3.Error:
            parent_keys = set()
    if not nums:
        return body_keys if len(body_keys) == 1 else set()
    url_keys_f = {k for k in url_keys if k.rsplit("#", 1)[1] in nums}
    textual_keys_f = {k for k in textual_keys if k.rsplit("#", 1)[1] in nums}
    parent_keys_f = {k for k in parent_keys if k.rsplit("#", 1)[1] in nums}
    candidates = url_keys_f | textual_keys_f | parent_keys_f
    return candidates if len(candidates) == 1 else set()


def _card_matches_pr(conn: Optional[sqlite3.Connection], task_id: Optional[str],
                     title: Optional[str], body: Optional[str], keys: set[str]) -> bool:
    """Whether a card is about one of ``keys`` -- for HISTORY matching only (round
    counting, duplicate detection), never for admitting a card.

    Counting must be inclusive: an under-count silently lets a capital PR exceed the
    owner's round cap, an over-count only hands the decision to the owner early.
    Beyond ``_match_card_pr_keys`` (repo-qualified title, or a bare number confirmed
    by a URL / parent / textual ``repo PR #n``), a card also matches ``repo#n`` when
    its TITLE names ``PR #n`` and either the title names the repo or the body has
    that exact ``repo PR #n`` / URL, e.g. legacy
    titles like "Review PR #94 for external-data-service ..." or
    "Review PR #47: candle-api ...", which name the repo AFTER the number."""
    if _match_card_pr_keys(conn, task_id, title, body) & keys:
        return True
    t = _kb._lossy_text(title) or ""
    b = _kb._lossy_text(body) or ""
    # The PR number must be in the TITLE (bodies cite other PRs in passing). Raw
    # scan, not ``_unconsumed_text``: a pseudo-repo like "Re-review PR #304" is
    # consumed by the title regex as ``re-review#304`` and must not hide the 304.
    title_nums = set(_BARE_PR_REF_RE.findall(t)) | {n for _r, n in _REVIEW_PR_TITLE_RE.findall(t)}
    if not title_nums:
        return False
    body_keys = _body_repo_pr_keys(b)
    tl = t.lower()
    for k in keys:
        repo, n = k.rsplit("#", 1)
        if n not in title_nums or not repo:
            continue
        # Round-4 F5 (MAJOR, same class as ``_match_card_pr_keys``): body_keys is an
        # unconditional union over the whole body, so two DISAGREEING repo-qualified
        # mentions of the same number (this PR plus an unrelated "see also" link
        # sharing the number) must not let EITHER side match -- only trust the body
        # when it names exactly one repo for this number.
        same_num = {bk for bk in body_keys if bk.rsplit("#", 1)[1] == n}
        if same_num == {k}:
            return True
        if re.search(rf"(?<![\w.-])(?:etoro-)?{re.escape(repo)}(?![\w-])", tl):
            return True  # repo named in the title, e.g. after the number
    return False


def _paid_review_runs(conn: sqlite3.Connection, profile: str, keys: set[str]) -> list:
    """Paid review runs by ``profile`` on any card about the same PR, oldest first.

    This is the round-cap count (cost control). It is deliberately inclusive:
    every run of a gate profile that lasted >= ``_REVIEW_MIN_RUN_SECONDS`` and
    ended ``_REVIEW_PAID_OUTCOMES`` was a full paid review, whether it ended as
    a verdict, a handoff (``review_requested``, e.g. "clean, CI not green") or a
    block ("REQUEST CHANGES posted, waiting"), and whether the card was claimed
    from ``review`` or is a standalone "Review repo#N" card claimed from
    ``ready``. Over-counting only hands the decision to the owner early;
    under-counting silently pays for rounds past the owner's cap.

    PR#1 release-gate MAJOR #4 asked to count only ``completed``/
    ``changes_requested`` runs claimed via ``claim_review_task``. Not done here
    (card t_13787972): on the live boards (2026-11-24, all boards, runs >= 120s)
    326 of 404 such verdicts came from standalone review cards claimed from
    ``ready``, so that filter would drop counted rounds 611 -> 73 and no PR
    would reach the cap of 4 (25 do today); outcome-only would still drop
    them to 374 and leave a long reviewed-then-blocked run counted nowhere.
    The real defect MAJOR #4 found -- a handoff or block
    with no findings fed to Rule 3 as "the prior round" -- is fixed at the
    reader, by :func:`_latest_verdict_run`.

    Returns full rows (including ``id``, ``outcome`` and ``metadata``) so callers
    can read the structured findings a prior round stored there (Rule 3 delta review)."""
    nums = sorted({k.rsplit("#", 1)[1] for k in keys})
    if not nums:
        return []
    # both patterns against title AND body: a full PR URL in the title used to be
    # filtered out here (only the body was searched for "/pull/N").
    like = " OR ".join(["t.title LIKE ? OR t.body LIKE ? OR t.title LIKE ? OR t.body LIKE ?"] * len(nums))
    since = int(time.time()) - _REVIEW_LOOKBACK_SECONDS if _REVIEW_LOOKBACK_SECONDS else 0
    params: list = [profile, *_REVIEW_PAID_OUTCOMES, _REVIEW_MIN_RUN_SECONDS, since]
    for n in nums:
        params += [f"%#{n}%", f"%/pull/{n}%", f"%/pull/{n}%", f"%#{n}%"]
    outcomes = ", ".join("?" * len(_REVIEW_PAID_OUTCOMES))
    rows = conn.execute(
        "SELECT r.id, r.task_id, r.outcome, r.started_at, r.ended_at, r.metadata, t.title, t.body "
        "FROM task_runs r JOIN tasks t ON t.id = r.task_id "
        "WHERE r.profile = ? AND r.ended_at IS NOT NULL "
        f"AND r.outcome IN ({outcomes}) "
        "AND (r.ended_at - r.started_at) >= ? AND r.started_at >= ? "
        f"AND ({like}) ORDER BY r.ended_at",
        params,
    ).fetchall()
    return [r for r in rows if _card_matches_pr(conn, r["task_id"], r["title"], r["body"], keys)]


def _review_quota_stalls(conn: sqlite3.Connection, profile: str, keys: set[str]) -> list:
    """Quota-stall runs by ``profile`` on any card about the same PR, oldest first.

    A stall is a run that ended without a verdict because of a provider quota wall,
    recognised by an explicit per-run signal (see ``_QUOTA_STALL_CAP``): the
    dispatcher's ``rate_limited`` outcome, or a ``scheduled`` outcome whose summary
    carries ``_QUOTA_STALL_RUN_MARKER``. Run length and the card's current
    ``block_kind`` play no part, so the gate's own escalation block (outcome
    ``blocked``, synthesized when it parks the card) can never count itself."""
    nums = sorted({k.rsplit("#", 1)[1] for k in keys})
    if not nums:
        return []
    like = " OR ".join(["t.title LIKE ? OR t.body LIKE ? OR t.title LIKE ? OR t.body LIKE ?"] * len(nums))
    since = int(time.time()) - _REVIEW_LOOKBACK_SECONDS if _REVIEW_LOOKBACK_SECONDS else 0
    params: list = [profile, _QUOTA_STALL_RUN_MARKER, since]
    for n in nums:
        params += [f"%#{n}%", f"%/pull/{n}%", f"%/pull/{n}%", f"%#{n}%"]
    rows = conn.execute(
        "SELECT r.task_id, r.started_at, r.ended_at, t.title, t.body "
        "FROM task_runs r JOIN tasks t ON t.id = r.task_id "
        "WHERE r.profile = ? AND r.ended_at IS NOT NULL "
        "AND (r.outcome = 'rate_limited' "
        "     OR (r.outcome = 'scheduled' AND instr(COALESCE(r.summary, ''), ?) > 0)) "
        "AND r.started_at >= ? "
        f"AND ({like}) ORDER BY r.ended_at",
        params,
    ).fetchall()
    return [r for r in rows if _card_matches_pr(conn, r["task_id"], r["title"], r["body"], keys)]


def _pr_url_for_key(conn: sqlite3.Connection, pr_key: str) -> Optional[str]:
    """Best-effort ``https://github.com/org/repo/pull/N`` for a ``repo#n`` cap-gate
    key, read off any task about the same PR whose ``completion_contract`` was bound
    to the published PR URL (``kanban_pr_acceptance_store.prepare_acceptance`` sets this
    once a dev's first green completion publishes it). None when no task has ever
    published one -- CI status degrades to 'unknown' in the escalation summary rather
    than blocking on it."""
    num = pr_key.rsplit("#", 1)[1]
    rows = conn.execute(
        "SELECT id, title, body, completion_contract FROM tasks "
        "WHERE title LIKE ? OR body LIKE ? OR title LIKE ? OR body LIKE ?",
        (f"%#{num}%", f"%/pull/{num}%", f"%/pull/{num}%", f"%#{num}%"),
    ).fetchall()
    for row in rows:
        if not _card_matches_pr(conn, row["id"], row["title"], row["body"], {pr_key}):
            continue
        contract = row["completion_contract"]
        if contract and _PR_URL_FULL_RE.fullmatch(str(contract)):
            return contract
    return None


def _open_findings_from_runs(verdict_runs: list) -> list:
    """The most recent verdict's structured findings (Rule 3) still marked open.

    "Most recent verdict" is :func:`_latest_verdict_run`, not ``verdict_runs[-1]``:
    a newer handoff/block with no findings must not report "none recorded" to the
    owner while the prior verdict still has open MAJORs (PR#1 MAJOR #4)."""
    prior = _latest_verdict_run(verdict_runs)
    if prior is None:
        return []
    findings = _findings_from_metadata(prior["metadata"])
    return [f for f in findings if str(f.get("status", "open") if isinstance(f, dict) else "open").lower() != "addressed"]


def _owner_escalation_summary(
    conn: sqlite3.Connection, assignee: str, pr: str,
    cap_kind: str, cap: int, count: int, verdict_runs: list,
) -> str:
    """One paragraph for the owner: open findings, head SHA, CI status (best-effort)
    and the one lever that exists (unblock = one more round/attempt). Never raises:
    every lookup is guarded and degrades its field to 'unknown', so a PR/CI/findings
    failure can never stop the escalation (the outer gate fails OPEN, which would
    spawn a paid review past the cap)."""
    findings_txt = "unknown"
    try:
        findings = _open_findings_from_runs(verdict_runs)

        def _fmt(f):
            if isinstance(f, dict):
                return f"[{f.get('severity', '?')}] {f.get('file', '?')}:{f.get('line', '?')}"
            return str(f)

        findings_txt = "; ".join(_fmt(f) for f in findings) if findings else "none recorded"
    except Exception as exc:  # health: allow BLE001 -- advisory field, logged and degraded to 'unknown', never blocking the escalation
        _log.warning("owner escalation findings lookup failed for %s: %s", pr, exc)
    head_sha = "unknown"
    ci_txt = "unknown"
    try:
        pr_url = _pr_url_for_key(conn, pr)
        if pr_url:
            from hermes_cli import kanban_pr_acceptance as _kb_pr_acceptance
            receipt = _kb_pr_acceptance.collect_acceptance(pr_url, pr_url, assignee=assignee)
            head_sha = receipt.get("head_sha") or "unknown"
            ci_txt = receipt.get("classification") or "unknown"
    except Exception as exc:  # health: allow BLE001 -- PR/CI lookup is advisory, logged and degraded to 'unknown', never blocking the escalation
        _log.warning("owner escalation CI lookup failed for %s: %s", pr, exc)
    if cap_kind == "real_rounds":
        head = f"{_REVIEW_CAP_MARKER.capitalize()}: {assignee} already gave {count} verdicts on {pr} (cap {cap})."
        lever = "Unblock this card to allow ONE more round, or decide merge/close with the residual findings."
    else:
        head = (
            f"{_QUOTA_STALL_CAP_MARKER.capitalize()}: {assignee} hit {count} quota stalls on {pr} "
            f"(cap {cap}; runs that ended rate_limited or parked for quota with no verdict)."
        )
        lever = "Unblock this card to allow ONE more attempt once quota is back, or decide merge/close."
    return f"{head} Open findings: {findings_txt}. Head SHA: {head_sha}. CI: {ci_txt}. {lever}"


def _latest_verdict_run(runs: list):
    """Newest run in ``runs`` (oldest-first, from :func:`_paid_review_runs`) that
    a delta review can build on: it ended as a verdict (``_REVIEW_VERDICT_OUTCOMES``)
    or it stored Rule 3 data (``findings`` / ``reviewed_sha``) in its metadata.

    PR#1 MAJOR #4: a newer handoff or operational block with no findings must not
    stand in for the prior round -- it would tell the next reviewer "no prior
    findings were recorded" and drop the reviewed SHA. None when no run qualifies."""
    for run in reversed(runs):
        if run["outcome"] in _REVIEW_VERDICT_OUTCOMES:
            return run
        meta = _kb._json_dict(run["metadata"]) if run["metadata"] else {}
        if meta.get("findings") or meta.get("reviewed_sha") or meta.get("head_sha"):
            return run
    return None


def _lane_entry_time(conn: sqlite3.Connection, task_id: str, created_at: int) -> int:
    """When the card last (re)entered a spawnable lane: a card that went back to
    the dev and returned must not look older than the verdict that sent it back."""
    row = conn.execute(
        "SELECT MAX(created_at) AS t FROM task_events WHERE task_id = ? AND kind IN "
        "('created', 'review_requested', 'changes_requested', 'promoted', 'unblocked', "
        "'status', 'assigned', 'review_reopened')",
        (task_id,),
    ).fetchone()
    return max(int(created_at or 0), int((row["t"] if row else 0) or 0))


def _block_review_for_owner(conn: sqlite3.Connection, task_id: str, status: str, reason: str) -> None:
    # review -> blocked in ONE transaction: parking the card in 'ready' first and
    # blocking it in a second write left it claimable as 'ready' in between.
    _kb.block_task(conn, task_id, reason=reason, kind="needs_input", from_review=status == "review")


def _duplicate_review_running(conn: sqlite3.Connection, task_id: str, assignee: str, keys: set[str]) -> bool:
    """Another card about the same PR is being reviewed by this gate right now."""
    for other in conn.execute(
        "SELECT id, title, body FROM tasks WHERE id != ? AND assignee = ? AND status = 'running'",
        (task_id, assignee),
    ).fetchall():
        if _card_matches_pr(conn, other["id"], other["title"], other["body"], keys):
            return True
    return False


def _duplicate_review_veto(conn: sqlite3.Connection, task_id: str, assignee: str) -> Optional[str]:
    """Claim-time re-check of ``duplicate_review_running``, run inside the claim's
    write txn: the gate's own check runs before the claim, so two dispatchers on
    one board could both pass it for two cards on the same PR. Fails open (None)
    like the gate itself."""
    try:
        row = conn.execute("SELECT title, body FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        keys, _ambiguous = _resolve_card_pr_keys(conn, task_id, row["title"], row["body"])
        if keys and _duplicate_review_running(conn, task_id, assignee, keys):
            return "duplicate_review_running"
    except Exception:  # health: allow BLE001 -- cost control inside the claim txn: a failed check never refuses a claim
        _log.exception("review duplicate veto skipped for %s", task_id)
    return None


def _review_cost_gate(conn: sqlite3.Connection, task_id: str, assignee: str, *, dry_run: bool) -> Optional[str]:
    """Return a skip reason for a review-gate spawn that would waste a paid
    review, else None. Fails open (None) on any error: this is a cost control,
    not a safety check."""
    if assignee not in _REVIEW_GATE_PROFILES:
        return None
    try:
        row = conn.execute(
            "SELECT title, body, created_at, status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        keys, ambiguous = _resolve_card_pr_keys(conn, task_id, row["title"], row["body"])
        if not keys:
            if not ambiguous:
                return None  # not about a PR at all (design note, audit, ...)
            if not dry_run:
                _block_review_for_owner(
                    conn, task_id, row["status"],
                    f"Review PR reference is ambiguous: {assignee} card names a PR number but no "
                    "repo, PR URL or single-PR parent, so the per-PR review round cap cannot be "
                    "applied. Put 'repo PR #N' or the github.com/.../pull/N URL in the title, "
                    "then unblock.",
                )
            return "review_pr_ambiguous"
        pr = min(keys)
        # 1. Another card for the same PR is being reviewed by this gate right now.
        # (Re-checked inside the claim txn by _duplicate_review_veto.)
        if _duplicate_review_running(conn, task_id, assignee, keys):
            return "duplicate_review_running"
        runs = _paid_review_runs(conn, assignee, keys)
        # 2. This gate already gave a verdict on this PR after this card entered its lane.
        entered = _lane_entry_time(conn, task_id, row["created_at"])
        newer = [r for r in runs if r["task_id"] != task_id and int(r["ended_at"]) > entered]
        if newer:
            if not dry_run:
                _kb.add_comment(
                    conn, task_id, "dispatcher",
                    f"Duplicate review card: {assignee} already reviewed {pr} after this card was "
                    f"queued (card {newer[-1]['task_id']}). Archived so the same round is not paid "
                    "for twice. Unarchive it if it asks for something different.",
                )
                _kb.archive_task(conn, task_id)
            return "duplicate_review_superseded"
        # 3. Two independent round caps, owner decides whether a further round is worth
        # it either way: a REAL round (a gate actually reviewed and gave an outcome --
        # owner-tunable per PR via _REVIEW_ROUND_CAP_BY_PR, unchanged) or a QUOTA STALL
        # (a spawn that 429'd/was scheduled before producing a verdict -- fixed cap, no
        # owner overrides yet since nothing has needed one).
        quota_runs = _review_quota_stalls(conn, assignee, keys)
        cap = _REVIEW_ROUND_CAP_BY_PR.get(str(pr).lower(), _REVIEW_ROUND_CAP)
        if len(runs) >= cap:
            cap_kind, marker, count, relevant_runs = "real_rounds", _REVIEW_CAP_MARKER, len(runs), runs
        elif len(quota_runs) >= _QUOTA_STALL_CAP:
            cap_kind, marker, count, relevant_runs = (
                "quota_stalls", _QUOTA_STALL_CAP_MARKER, len(quota_runs), quota_runs,
            )
            cap = _QUOTA_STALL_CAP
        else:
            return None
        unblocked = conn.execute(
            "SELECT MAX(created_at) AS t FROM task_events WHERE task_id = ? AND kind = 'unblocked'",
            (task_id,),
        ).fetchone()
        capped = conn.execute(
            "SELECT MAX(created_at) AS t FROM task_events WHERE task_id = ? AND kind = 'blocked' "
            "AND payload LIKE ?",
            (task_id, f"%{marker}%"),
        ).fetchone()
        ok_at = int((unblocked["t"] if unblocked else 0) or 0)
        cap_at = int((capped["t"] if capped else 0) or 0)
        if cap_at and ok_at >= cap_at and not any(int(r["started_at"]) >= ok_at for r in relevant_runs):
            return None  # owner unblocked after this cap: exactly one more round
        if not dry_run:
            summary = _owner_escalation_summary(conn, assignee, pr, cap_kind, cap, count, runs)
            _block_review_for_owner(conn, task_id, row["status"], summary)
        return "review_round_cap"
    except Exception:  # health: allow BLE001 -- cost gate fails open: a failed check never stops the dispatcher tick
        _log.exception("review cost gate skipped for %s", task_id)
        return None
# --- end review cost gate -----------------------------------------------------


# --- Rule 3: structured findings + delta-only review after round 1 ------------
# (ADR "review-loop convergence", card t_f526b652). The reviewer writes them into
# each verdict run's ``task_runs.metadata`` as ``{"head_sha", "reviewed_sha",
# "findings": [{"id", "severity", "file", "line", "status"}, ...]}`` (sdlc-review
# skill, "Verdict Metadata Shape"; ``kanban_request_changes`` carries ``metadata``).
# ``head_sha`` alone is accepted as the reviewed SHA too.
_BLOCKING_SEVERITIES = {"MAJOR", "CRITICAL", "BLOCKER"}


def _findings_from_metadata(metadata: Optional[str]) -> list:
    """Parse the ``findings`` list a verdict run stored in its ``metadata``.
    Empty on any parse failure or absence -- advisory data, never load-bearing."""
    meta = _kb._json_dict(metadata) if metadata else {}
    findings = meta.get("findings")
    return findings if isinstance(findings, list) else []


def should_block_on_findings(findings: list) -> bool:
    """Round >= 2 blocking rule: only a MAJOR-or-higher finding blocks approval.
    MINOR/NIT are advisory, surfaced in the PR comment but never blocking."""
    # decision 312: findings may be stored as plain strings ("MAJOR: file:line ..."); read the
    # leading severity word from those instead of raising AttributeError.
    def _sev(f) -> str:
        if isinstance(f, dict):
            return str(f.get("severity", "")).upper()
        m = re.match(r"\s*\[?([A-Za-z]+)", str(f))
        return m.group(1).upper() if m else ""
    return any(_sev(f) in _BLOCKING_SEVERITIES for f in findings)


def build_round_delta_context(conn: sqlite3.Connection, task_id: str, assignee: str) -> Optional[str]:
    """Round >= 2 handoff text: the SHA the prior verdict reviewed plus the prior
    findings' open/addressed status -- NEVER a "review it all again" instruction.
    Returns None on round 1 (no prior verdict yet on this PR), so the caller falls
    back to a normal full review."""
    if assignee not in _REVIEW_GATE_PROFILES:
        return None
    row = conn.execute("SELECT title, body FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    keys, _ambiguous = _resolve_card_pr_keys(conn, task_id, row["title"], row["body"])
    if not keys:
        return None
    runs = _paid_review_runs(conn, assignee, keys)
    prior = _latest_verdict_run(runs)
    if prior is None:
        return None  # round 1, or no prior run ended as a verdict: do a normal full review
    meta = _kb._json_dict(prior["metadata"]) if prior["metadata"] else {}
    since_sha = meta.get("reviewed_sha") or meta.get("head_sha")
    findings = _findings_from_metadata(prior["metadata"])
    lines = [
        "Round >= 2 review: this gate already gave a verdict on this PR. Review ONLY the "
        "diff since the prior verdict's reviewed SHA plus the prior findings below -- do "
        "not re-review the whole PR from scratch.",
    ]
    if since_sha:
        lines.append(f"Diff since reviewed SHA: {since_sha}")
    if findings:
        lines.append("Prior findings (mark each addressed/open in your verdict):")
        for f in findings:
            if not isinstance(f, dict):  # decision 312: plain-string finding = the finding's text
                lines.append(f"- {str(f).strip()}")
                continue
            lines.append(
                f"- [{f.get('severity', '?')}] {f.get('file', '?')}:{f.get('line', '?')} "
                f"{f.get('id', '')} -- {f.get('status', 'open')}"
            )
        lines.append(
            "Only a MAJOR-or-higher finding may block approval; MINOR/NIT are advisory, "
            "not blocking -- say so explicitly in the PR comment."
        )
    else:
        lines.append("No prior findings were recorded.")
    return "\n".join(lines)
# --- end Rule 3 ---------------------------------------------------------------


def claim_veto(task_id: str, assignee: str) -> Optional[Callable[[sqlite3.Connection], Optional[str]]]:
    """The claim-time duplicate-review re-check for a review-gate profile, else None."""
    if assignee not in _REVIEW_GATE_PROFILES:
        return None
    return functools.partial(_duplicate_review_veto, task_id=task_id, assignee=assignee)


# --- Review dedupe: replay an approval on an unchanged, green head -------------

def review_dedupe_enabled() -> bool:
    """Whether a review-lane spawn first checks :func:`_review_head_unchanged`
    and replays a still-current approval instead of re-running the model.
    Default true (``kanban.review_dedupe``); this only reads the config.
    """
    try:
        from hermes_cli.config import load_config
        return bool((load_config() or {}).get("kanban", {}).get("review_dedupe", True))
    except Exception:  # health: allow BLE001 -- an unreadable config keeps the default, as review_dispatch_enabled does
        _log.exception("kanban.review_dedupe unreadable, using the default (on)")
        return True


def _task_pr_contract(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """Most recent GitHub PR URL mentioned in any comment on ``task_id``, or
    ``None``. Same signal the respawn guard's ``active_pr`` step uses for "a PR
    already exists for this card"; comments are where a worker records the PR
    it opened, so this names WHICH PR a reviewer verdict is about.
    """
    rows = conn.execute(
        "SELECT body FROM task_comments WHERE task_id = ? ORDER BY created_at DESC, id DESC",
        (task_id,),
    ).fetchall()
    for row in rows:
        match = _kbd.RESPAWN_GUARD_PR_URL_RE.search(_kb._lossy_text(row["body"]) or "")
        if match:
            return match.group(0)
    return None


_APPROVE_VERDICTS = frozenset({"approve", "approved"})
_VERDICT_METADATA_KEYS = ("verdict", "review_outcome")


def _metadata_is_approval(metadata: dict) -> bool:
    """True only when the run's own metadata says it APPROVED.

    ``task_runs.outcome = 'completed'`` is not an approval: a reviewer that ends
    with ``kanban_complete`` and a REQUEST CHANGES summary is ``completed`` too
    (live reviews board, 30 days, reviewer + release-reviewer: 3774 completed
    runs, 1819 of them carry a request-changes label, 671 carry no verdict label
    at all). So the verdict label must say approve.
    ``verdict`` and ``review_outcome`` (the key the sdlc-review skill's approve
    example sets) are both read; every label present must normalise
    (case, ``-``/space to ``_``) into ``approve``/``approved``, and at least one
    must be present. A missing label, an unknown one (``approve (already
    posted)``) or two labels that disagree is not an approval.
    """
    labels = [metadata[k] for k in _VERDICT_METADATA_KEYS if k in metadata]
    if not labels:
        return False
    for label in labels:
        if not isinstance(label, str):
            return False
        if re.sub(r"[\s-]+", "_", label.strip().lower()) not in _APPROVE_VERDICTS:
            return False
    return True


def _review_head_unchanged(
    conn: sqlite3.Connection, task_id: str, reviewer_profile: str,
) -> tuple[bool, Optional[dict]]:
    """``(True, prior_approval)`` when ``reviewer_profile``'s newest verdict on
    this task is an APPROVAL that is still current: the PR head is the SHA it
    approved AND the PR's required checks are green on that head right now.
    Otherwise ``(False, None)``: spawn a real reviewer.

    Only approvals replay. A ``changes_requested`` verdict never does: an
    implementer who re-requests review on the same head usually did so because
    something outside the diff changed (CI re-run, a ``ready-for-ci`` label, a
    reply on the PR), and only a real reviewer can judge that. Replaying it
    bounced the card back to the implementer until someone pushed a commit. The
    per-PR round cap still bounds what those re-reviews cost. An approval is
    replayed only when ``collect_acceptance`` proves the required checks green
    on the SAME head, so a head whose CI went red since is re-reviewed, never
    re-approved.

    Every ambiguity spawns a real reviewer: dedupe disabled, no verdict, newest
    verdict not an approval (an outcome other than ``completed``, or a
    ``completed`` run whose metadata ``verdict`` is not approve/approved, see
    :func:`_metadata_is_approval`), no 40-hex ``head_sha`` in its metadata, a task
    comment newer than the verdict (a possible new finding; an unreadable stamp
    counts as newer), no PR URL on the card, or an acceptance receipt that is
    not ``ok`` or is for another head. The cheap DB checks run before the one
    GitHub read.
    """
    if not review_dedupe_enabled():
        return False, None
    prior = conn.execute(
        "SELECT outcome, summary, metadata, ended_at FROM task_runs "
        "WHERE task_id = ? AND profile = ? AND outcome IN ('completed', 'changes_requested') "
        "ORDER BY ended_at DESC, id DESC LIMIT 1",
        (task_id, reviewer_profile),
    ).fetchone()
    if prior is None or prior["outcome"] != "completed":
        return False, None
    prior_metadata = _kb._json_dict(prior["metadata"])
    if not _metadata_is_approval(prior_metadata):
        return False, None
    prior_head_sha = prior_metadata.get("head_sha")
    if not isinstance(prior_head_sha, str) or not _SHA_RE.fullmatch(prior_head_sha):
        return False, None
    ended_at = _kb._to_epoch(prior["ended_at"])
    if ended_at is None or any(_kbd._rows_since(
            conn, "task_comments", task_id, ended_at, strict=True, unreadable=int(time.time()))):
        return False, None
    contract = _task_pr_contract(conn, task_id)
    if not contract:
        return False, None
    from hermes_cli.kanban_pr_acceptance import collect_acceptance
    receipt = collect_acceptance(contract, None, assignee=reviewer_profile)
    if not receipt.get("ok") or receipt.get("head_sha") != prior_head_sha:
        return False, None
    return True, {"summary": prior["summary"], "outcome": prior["outcome"], "metadata": prior_metadata}


def _replay_review_dedupe_verdict(
    conn: sqlite3.Connection, task_id: str, prior_verdict: dict,
) -> bool:
    """Approve ``task_id`` again without a model run: ``review -> done`` through
    :func:`hermes_cli.kanban_db.complete_task`, the path a human approval takes,
    plus a ``review_dedupe_replayed`` event so the board shows why no reviewer
    spawned. False when the card changed under us (the next tick decides afresh).
    """
    metadata = prior_verdict.get("metadata") or {}
    summary = f"[replayed: head unchanged, CI green] {prior_verdict.get('summary') or ''}".strip()
    if not _kb.complete_task(conn, task_id, summary=summary, metadata=metadata):
        return False
    with _kb.write_txn(conn):
        run_row = conn.execute(
            "SELECT id FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,),
        ).fetchone()
        _kb._append_event(
            conn, task_id, "review_dedupe_replayed",
            {"head_sha": metadata.get("head_sha"), "prior_run_outcome": prior_verdict.get("outcome")},
            run_id=int(run_row["id"]) if run_row else None,
        )
    return True


def replay_unchanged_approval(conn: sqlite3.Connection, task_id: str, assignee: str, *,
                              lane: str, dry_run: bool) -> bool:
    """Dispatcher entry point: True when the review card was resolved by replaying
    a still-current approval (do not spawn). Never raises into the tick: a failed
    check logs the traceback and spawns a real reviewer."""
    if lane != "review" or dry_run:
        return False
    try:
        unchanged, prior = _review_head_unchanged(conn, task_id, assignee)
        return bool(unchanged and prior) and _replay_review_dedupe_verdict(conn, task_id, prior)
    except Exception:  # health: allow BLE001 -- dispatcher tick boundary: log the traceback, spawn the reviewer
        _log.exception("review dedupe skipped for %s, spawning a reviewer", task_id)
        return False


def post_round_delta_context(conn: sqlite3.Connection, task_id: str, assignee: str) -> None:
    """Rule 3: comment the round >= 2 delta handoff on a just-claimed review card.
    Advisory: on any error the traceback is logged and the reviewer still spawns
    (it then does a full review)."""
    try:
        context = build_round_delta_context(conn, task_id, assignee)
        if context is not None:
            _kb.add_comment(conn, task_id, "dispatcher", context)
    except Exception:  # health: allow BLE001 -- dispatcher tick boundary: log the traceback, spawn the reviewer
        _log.exception("round delta context skipped for %s", task_id)
# --- end review dedupe ----------------------------------------------------------


# Late-bound origin namespaces (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db_dispatch`` imports from it.
from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_dispatch as _kbd
