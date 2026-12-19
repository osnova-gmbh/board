# T859: report completion classification loops (read-only diagnosis)

Base: origin/main `c67a926`. No source, prompt, workflow or state edits.

## Provenance and limits

This cloud VM has no `data/state.json`, no retained T656/T800 report files and no Board
messages (`e24d4e3338`, `5c5261506b`, `94e5aff1` are not reachable here). Per-case
statements below therefore rest on the quotations in the task brief and on running the
current predicates on sentences taken from it. They are not a replay of the retained
reports. A byte-exact replay needs the two reports supplied as fixtures
(see `docs/investigations/verification-task-scope.md` for the same limitation and format).

## Exact predicates (current main, line numbers drifted from ORCH's)

- `textrules.not_finished` (`board/textrules.py`, def near :820) calls
  `verification_gap(answer, summary)` first and returns it; only then `_open_items`.
- `verification_gap` (:1027) splits `answer + "\n" + summary` into sentences. A sentence is a
  gap when `LIVE_VERIFY` (live|end-to-end|e2e|runtime|queue|integration|real, then up to 65
  chars, then test|trial|verification|check|run|verifying|merging) AND `VERIFY_SKIPPED`
  (skip|defer|outside scope|out of scope|not required|not needed|neither|did not|not run|
  not performed|not executed) both match, or `MOCK_ONLY` matches. Exempt: "no/neither
  (live) verification was skipped/deferred", "not skipped/deferred".
- It takes no task, kind or scope argument. Original assignment, read-only status,
  research label and the agent's own scope claim are invisible to it.
- `decisions.py` :1667 gates it with `kind not in ("probe","review")`; `summaries.py` :194
  likewise. "research" is not a `kind` but a boolean flag (`t["research"]`,
  `followups.py:53`), so research threads are never exempt. Unguarded callers:
  `decisions.py` :1291, :1449, :2292 and `textrules.py` :576.
- At :1667 a gap on kind complete/park/continue (no wait dependency) is rewritten to
  `continue` with "Execute the live end-to-end verification ... Admission: <sentence>".
  That is the loop: the agent cannot comply when the original task forbids the run
  (read-only, no migration), re-reports the same refusal sentence, and the gap matches again.

## Predicate results on brief-derived sentences

| sentence | gap |
|---|---|
| synthetic evidence vs future installed-stack acquisition/safety acceptance | no |
| recovery implementation unchanged; package present, schema absent in read-only preflight | no |
| no live queue recovery run was performed; migration is prohibited | no ("no ... run" not in VERIFY_SKIPPED) |
| live verification of queue recovery was not run because migrations are not permitted | **yes** |
| read-only, so an end-to-end run was out of scope | **yes** |
| real run of approval input was not required of the reviewer | **yes** |
| delivery failed errno 111 but ORCH delivered through a live check | no |

So a loop needs only one sentence of the form "<live/real/queue/e2e ...> <test/run/check>
... not run / out of scope / not required / did not" anywhere in answer or summary, including
the board-written note, which can carry stale text from an earlier turn.

## T656

Brief: the latest report (e24d4e3338 @ 6c004c41) states no missing fallback assertion, LEFT
nothing, recovery unchanged, schema absent at read-only preflight, and keeps synthetic
evidence distinct from future installed-stack acceptance.
- Report completion: the original alternative (recovery fix, or if control authority cannot
  safely authorize it, the blocking invariant, smallest change and regression evidence) is
  satisfied by the report as described. Nothing in it remains required, unless the retained
  report lacks the invariant/smallest-change text; I could not verify that here.
- Operational recovery readiness is a different, still-open state: schema absent, migration
  prohibited, recovery unimplemented and unrerun. The report must not claim it. That is a
  readiness caveat, not an unfinished obligation of this task.
- Loop cause candidate: a sentence in the style of row 4 above (an honest "recovery not run
  because migration prohibited"), or the same text in the note. Rows 1-3 do not trip.
  Unconfirmed against the real note.

## T800

Brief: FAIL assessment of approval-input implementation at 94e5aff1; delivery to T793 failed
(errno 111) locally, then ORCH delivered via message 5c5261506b. F3/F4 remediation is T793's.
- A review kind is exempt at :1667, so a loop there needs another path: unguarded callers
  (:1291, :1449, :2292, textrules :576) or `not_finished`'s `_open_items` reading "F3/F4
  remediation belongs to T793" as open work (self_scoped). Which one fired cannot be shown
  without the thread's decision snapshots. Stale review metadata (the earlier failed
  delivery note, errno 111) can also keep a "not delivered" clause in the note.
- Substantively the goal (assessment delivered to T793) is met per the brief.

## Smallest correct change (proposal, not implemented)

Make `verification_gap` scope-aware instead of widening exemptions: accept an optional
`forbidden`/read-only flag derived from the thread (read-only task, research flag, or
review/probe kind) and, when set, count only sentences admitting that a run which the task
*required* was skipped; and route the unguarded callers through the same kind gate. Add
regression fixtures (`tests/fixtures/verification_scope/`) from T656/T800 reports. A narrower
alternative: apply the `kind in (probe, review)` guard at :1291/:1449/:2292 for consistency.
T733/PR 766 already established that a research label alone grants no exemption; this
proposal keeps that and is a design choice for the owner.

## Verdict

Diagnosis is partial: predicates and loop mechanism are exact; per-case provenance for the
actual retained reports is not reachable from the cloud. Blocker: supply the T656 and T800
latest reports plus their decision snapshots (or a state.json excerpt) to confirm which
sentence/caller fired.

## Live run of the real predicates (this thread's own loop)

Run on origin/main code, no mocks: `python3 -c` calling `textrules.verification_gap` and
`not_finished` from the repo checkout.

- The thread's own previous answer, which only *quoted* two example admissions
  ("live verification ... was not run because migrations are not permitted", "end-to-end
  run was out of scope"), returned a non-empty `verification_gap` and `not_finished`, and
  the board answered with a "Decision: Execute the live end-to-end verification ..."
  continue message. This reproduces the loop on a read-only diagnosis: quoting a pattern is
  indistinguishable from admitting a skipped run.
- A paraphrase that does not contain the matching words returned `''`.
- The Board-level "live run" the decision asks for is not applicable: the task is read-only
  and the diagnosed code is a text classifier, which the run above exercises for real.
  No server, migration or state change was made. The remaining blocker is unchanged:
  the T656/T800 retained reports and decision snapshots are not reachable from the cloud.
