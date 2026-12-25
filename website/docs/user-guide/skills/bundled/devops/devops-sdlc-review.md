---
title: "Sdlc Review — Review Kanban handoffs and route verified outcomes"
sidebar_label: "Sdlc Review"
description: "Review Kanban handoffs and route verified outcomes"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Sdlc Review

Review Kanban handoffs and route verified outcomes.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/devops/sdlc-review` |
| Version | `1.2.0` |
| Author | Jakub Wolniewicz (@frizikk) + Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `kanban`, `review`, `quality`, `verification` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# SDLC Review Skill

Independently verify work handed from a Kanban implementation run to the review lane, then approve it, request changes, or escalate. This skill reviews the deliverable and its evidence; it does not take over the implementer's work.

## When to Use

Use this skill when all of the following are true:

- the dispatcher spawned you for a task claimed from the `review` lane;
- an implementer submitted a `review_requested` handoff;
- the task needs an independent verdict before it can be completed.

Do not use it for a separate downstream review card. A downstream card is ordinary implementation work with a review-oriented specification and completes through its own lifecycle.

## Prerequisites

- A Kanban worker context with the current task and run identifiers.
- Native Kanban tools: `kanban_show`, `kanban_comment`, `kanban_complete`, `kanban_request_changes`, and `kanban_block`.
- Workspace access through `read_file`, `search_files`, and `terminal` when the deliverable is code.
- The task's original specification, acceptance criteria, handoff summary, and prior run history must be available through `kanban_show`.

## How to Run

This skill is loaded automatically by the review dispatcher. Start with `kanban_show` before inspecting files or choosing a verdict.

1. Read the task specification and the latest `review_requested` handoff.
2. Inspect the actual deliverable and run relevant verification.
3. Choose exactly one verdict: approve, request changes, or escalate.
4. Record concrete evidence in the terminal Kanban transition.

## Quick Reference

| Verdict | When | Final action |
|---|---|---|
| Approve | Acceptance criteria and verification pass | `kanban_complete` |
| Request changes | Correctable implementation defects remain | `kanban_comment`, then `kanban_request_changes` |
| Escalate | A human decision or external prerequisite is required | `kanban_block` |

A requested-changes transition returns the task to its original implementer. When that implementer requests review again without naming a reviewer, the persisted reviewer provenance routes the re-review back to the same reviewer profile.

## Verdict Metadata Shape (findings + head SHA)

Every verdict (`kanban_complete` approval or `kanban_request_changes`) on a PR review card must set structured `metadata`. The dispatcher's review-cost gate and review-dedupe logic read these keys back on later ticks, so an omitted or malformed key disables that round's cost savings rather than causing a wrong verdict — they fail open and simply re-spawn a full review.

```text
metadata={
    "head_sha": "<40-char PR head commit SHA you reviewed>",
    "reviewed_sha": "<same 40-char SHA, repeated>",
    "findings": [
        {"id": "F1", "severity": "MAJOR", "file": "path/to/file.py", "line": 42, "status": "open"},
        ...
    ],
}
```

- **`head_sha`** — the exact PR head commit SHA you reviewed (`gh pr view <n> --json headRefOid`, or the SHA you diffed against). The review-dedupe check (`_review_head_unchanged`) compares this against the PR's LIVE head SHA on the next tick: if they still match and no new task comment landed, the dispatcher replays this verdict instead of spawning a fresh reviewer. Without this key, dedupe never engages for this task's history and a later tick always re-reviews.
- **`reviewed_sha`** — the same commit SHA as `head_sha`, under the key the round ≥ 2 delta-review context builder (`build_round_delta_context`) reads. Set both keys to the identical value on every verdict; they are read by two different consumers for the same fact and neither substitutes for the other.
- **`findings`** — the list of issues found this round, oldest-first, each either a dict `{"id", "severity", "file", "line", "status"}` or a plain string beginning with the severity (`"MAJOR: file.py:10 missing null check"`). `severity` is one of `NIT`, `MINOR`, `MAJOR`, `CRITICAL`, `BLOCKER`. On round ≥ 2, only a `MAJOR`-or-higher finding should block approval — `MINOR`/`NIT` are advisory and must be said so explicitly in the verdict comment, never used to request changes. This rule is advisory text in the delta-review handoff (`should_block_on_findings`); the dispatcher does not enforce it, so applying it is the reviewer's job. Mark each finding carried over from a prior round `"status": "addressed"` or `"status": "open"` instead of dropping it, so the delta-review handoff on the next round can tell what is still outstanding. An approval with zero open findings still sets `"findings": []` (not an omitted key) so later ticks can tell "no findings" apart from "findings never recorded."

Round ≥ 2 reviewers receive a dispatcher comment built from the PRIOR round's `reviewed_sha` and `findings` (the delta-review handoff) — review only the diff since that SHA plus the carried-over findings, not the whole PR again. Carry the same `head_sha`/`reviewed_sha` convention forward on your own verdict so the round after yours gets the same benefit.

## Review Lenses

Vary how you look at the work on each round instead of repeating the same inspection. Decorrelated lenses catch different defect classes: a cold read of the artifact surfaces design and correctness problems that the implementer's narrative would have framed away, execution surfaces claims that do not reproduce, and a strict contract audit surfaces quiet scope drift. Repeating the round-1 lens on round 3 mostly re-finds what round 1 already found.

Determine the current round from the history the task record already gives you: count the `changes_requested` entries in the "Prior attempts on this task" section of your worker context (also visible as prior runs in `kanban_show`). The current review round is that count plus one. Round 1 therefore shows zero `changes_requested` attempts; round 2 shows one; and so on.

| Round | Lens | How to apply it |
|---|---|---|
| 1 | Artifact | Read the diff or deliverable cold, before the implementer's summary. Form an independent judgment, then compare it against the handoff narrative and investigate every mismatch. |
| 2 | Execution | Check out the work and actually run it via `terminal`: build, test, and exercise the reported behavior yourself. Verify each handoff claim empirically instead of re-reading the artifact. |
| 3+ | Contract | Re-read the ORIGINAL task body and acceptance criteria, then audit the deliverable strictly against them. Also verify that every item from every prior `kanban_request_changes` round actually landed. |

The baseline duties in the Procedure section still apply on every round; the lens sets which inspection you lead with and weight most heavily.

### Structured findings (delta-only review after round 1)

Every verdict — approve or request-changes — records its findings as structured JSON in the `kanban_complete`/`kanban_request_changes` metadata, not only as comment prose:

```json
{
  "findings": [
    {"id": "F1", "severity": "MAJOR", "file": "app/core/handler.py", "line": 42, "status": "open"},
    {"id": "F2", "severity": "MINOR", "file": "tests/test_handler.py", "line": 10, "status": "open"}
  ],
  "reviewed_sha": "<the commit SHA you actually reviewed>"
}
```

`severity` is one of `NIT`, `MINOR`, `MAJOR`, `CRITICAL`, `BLOCKER`. On round 1 you review the whole PR and emit this list fresh. From round 2 on, the dispatcher posts a comment on the card containing the diff since your prior `reviewed_sha` plus your prior findings' `status` — review ONLY that delta, not the whole PR again: mark each prior finding `addressed` or `open`, and append any new one you find in the delta. Only a `MAJOR`-or-higher open finding blocks approval; `MINOR`/`NIT` findings are advisory — state explicitly in your verdict comment that they do not block ("advisory, not blocking").

### Lens variation for ad-hoc review fan-outs

The same principle applies outside the Kanban review lane. When spawning multiple parallel reviewers via `delegate_task`, give each reviewer a different lens — one diff-only brief, one full-context brief, one checkout-and-run brief — rather than identical briefs. Identical briefs produce correlated verdicts and duplicate findings; varied briefs cover more defect classes for the same review spend.

## Procedure

### 1. Orient from the durable task record

Call `kanban_show` and identify:

- the original task body and acceptance criteria;
- the latest implementation summary and structured metadata;
- changed files, commit identifiers, and test evidence;
- comments and decisions from earlier runs;
- findings from prior review rounds.

Treat the handoff as a claim to verify, not as proof that the work is correct.

### 2. Compare requested behavior with delivered behavior

Map every acceptance criterion to concrete implementation or output evidence. Note omissions, changed semantics, and unrelated scope before deciding whether to run deeper checks.

For code work:

1. Use `read_file` and `search_files` to inspect the changed paths and their callers.
2. Use `terminal` to inspect the diff and run the project's existing focused tests, lint, type checks, or build commands.
3. Exercise the reported failure path and at least one ordinary control path when practical.
4. Check error handling, edge cases, concurrency boundaries, data preservation, security boundaries, and cross-platform behavior relevant to the change.
5. Confirm that tests assert behavior rather than merely snapshotting source text or constants.

For non-code work:

1. Inspect the complete deliverable rather than only its summary.
2. Check correctness, completeness, formatting, and provenance.
3. Validate referenced URLs or external facts with the appropriate native tools when they affect the verdict.

### 3. Choose one verdict

#### Approve

Approve only when the acceptance criteria are satisfied and the evidence is sufficient. Call:

```text
kanban_complete(
    summary="Reviewed and approved. <what was verified>",
    metadata={
        "review_outcome": "approved",
        "reviewer_checks": [...],
        "head_sha": "<40-char PR head commit SHA you reviewed>",
        "reviewed_sha": "<same SHA>",
        "findings": [],
    }
)
```

Include the exact checks that passed and any bounded caveat that does not block acceptance. Always include `head_sha` (the PR's head commit SHA you reviewed) in `metadata` — the dispatcher uses it to recognize when a later review spawn would be reviewing an unchanged head and skip the redundant run.

#### Request changes

Use this for specific, correctable defects. First record actionable findings:

```text
kanban_comment(
    task_id="<current-task-id>",
    body="Changes requested:\n1. <file or artifact + defect>\n2. <required correction>",
)
```

Then return the same task to its implementer with the same metadata shape (`head_sha`, `reviewed_sha`, and the `findings` list including every open and newly-addressed item):

```text
kanban_request_changes(
    reason="<concise summary of the required corrections>",
    metadata={
        "head_sha": "<40-char PR head commit SHA you reviewed>",
        "reviewed_sha": "<same SHA>",
        "findings": [{"id": "F1", "severity": "MAJOR", "file": "...", "line": 1, "status": "open"}],
    }
)
```

`metadata` on `kanban_request_changes` needs an install whose tool schema declares it (check the tool's parameters before you call it). An older install rejects the call with `unknown parameter(s): metadata ... Nothing changed.` and leaves the task where it was. In that case call `kanban_request_changes(reason=...)` again without `metadata`, and put `head_sha`, `reviewed_sha` and the findings list in the `kanban_comment` above instead. That comment is then the only record: the dispatcher reads neither key from a comment, so review-dedupe and the delta-review handoff do not engage for that round.

State where the defect is, how it reproduces, why it violates the task, and what minimum outcome would resolve it. The transition does not use blocker recurrence accounting.

#### Escalate

Use escalation only when the reviewer and implementer cannot resolve the problem without a human decision or external prerequisite:

```text
kanban_block(
    reason="escalation: <decision or prerequisite required>"
)
```

Explain the blocked decision and the smallest information needed to continue.

### 4. Preserve role separation

Do not edit the implementation while acting as reviewer. Request changes and let the implementer produce the next candidate; then independently verify that candidate in the next review run.

## Pitfalls

- **Rubber-stamping:** A passing handoff summary is not independent evidence.
- **Reviewer implementation:** Editing the deliverable hides ownership and weakens the re-review boundary.
- **Vague findings:** “Needs work” does not give the implementer a reproducible correction target.
- **Style-only blocking:** Do not request changes for preference-level nits when behavior and repository standards are satisfied.
- **Skipping prior rounds:** Re-review must confirm both the requested corrections and preservation of previously passing behavior.
- **Using blockers for ordinary rework:** Correctable defects belong in `kanban_request_changes`; reserve `kanban_block` for genuine external blockers or human decisions.
- **Completing without evidence:** Every approval summary must name the checks or artifacts actually inspected.

## Verification

Before submitting the verdict, confirm:

- [ ] `kanban_show` was read for the current task and run.
- [ ] Every acceptance criterion was mapped to evidence.
- [ ] The actual deliverable was inspected.
- [ ] Relevant focused checks were run or an explicit reason was recorded when execution was impossible.
- [ ] Prior requested changes were re-tested on re-review.
- [ ] Unrelated regressions and scope changes were considered.
- [ ] The verdict uses exactly one terminal action.
- [ ] The summary contains concrete, non-secret evidence.
- [ ] No implementation files were edited by the reviewer.
- [ ] The verdict's `metadata` sets `head_sha` and `reviewed_sha` to the identical reviewed commit SHA, and `findings` (possibly `[]`) with each carried-over finding marked `addressed` or `open`.
