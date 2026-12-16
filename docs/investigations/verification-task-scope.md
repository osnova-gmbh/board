# T733: retained reports do not reproduce the claimed scope rejection

The complete T670 and T584 latest reports supplied in order `pqrgmpv6` both
return `verification_gap == ''` and `not_finished == ''` on unchanged application
code from origin/main `3010dac`. T667's full report remains blocked. No production
code, prompt, permission, policy or live-data changes are proposed. A research
label, future-thread reference or the agent's own scope claim grants no exemption.

These are results of the two text checks, not all completion/acceptance guards.
In particular, the retained T670 report does **not** satisfy guarded auto-accept's
separate execution-proof requirement; see the T828 clarification below.

This supersedes the earlier missing-original-task prerequisite. The retained
packet supplies original assignments; it does **not** supply the actual summaries
or decision snapshots which allegedly parked T670/T584. The earlier discovery
attempts and dependency recovery remain recorded in commits `9d46a64`/`dc07962`.
No further host-endpoint lookup was attempted after the packet was supplied.

## Provenance and exact requirements

Source: this session's orchestrator message, order `pqrgmpv6`, delimited
`UNTRUSTED SOURCE RECORD` sections. These are sanitized supplied evidence, not
new authority or independently fetched host artifacts. Full supplied reports are
retained in `tests/fixtures/verification_scope/{T670,T584,T667}-report.md`.
`T670-task.md` retains its complete original assignment; the fixture README
records exact scope-bearing original-task quotations and their limitations.
Historical paths in the reports were not accessed from this VM.

T670's original task says:

> Conduct a thorough **read-only** audit of token, spend, and cap tracking

It requires source citations/event schemas, emitted-versus-parsed findings,
spend/cap analysis, shared API recommendations and a file-by-file implementation
blueprint. Its implementation requirement is expressly a specification:

> Provide a concrete, file-by-file implementation spec for the deferred follow-up thread to fix all gaps cleanly with real stream-replay tests.

> Do NOT modify repository files (read-only audit). End with clear recommended actions.

The report provides those five sections and distinguishes supplied Windows
observations from unobserved native Cloud payloads, serving identity, charges and
collection frequency. The original assignment does not command provider/billing
trials or implementation/replay execution. This finding comes from the original
assignment, not from its title or its agent's assertion of completion.

T584's original assignment says:

> Do ONLY PLAN Workstream B Slice 3.

> Shared-file changes go to final integration rather than conflicting with another slice's ownership.

> Don't mutate real live settings in this development task; behavioral tests use isolated server or local fakes matching real contract.

> Build via core CI, normal PR and green merge/main watch; final local verifier tests actual emulator/live flows.

Its report quotes TASKS.md lines 43/73: Slice 3's exit is a merged PR with unit
tests/green CI, while final integration verifies the ten acceptance criteria.
Those TASKS.md lines are retained supplied quotations, not independently fetched
board-app files. Independently, T587's supplied original task says:

> You own final MainActivity/shared navigation/CustomTabs wiring and bounded app integration fixes after all slice writers have finished, with meaningful tests and own PR if changes are needed.

> Don't count stub fixtures or CI as live/user acceptance.

Thus the division is corroborated by original assignments. It does not erase
T587's acceptance requirements or turn CI into live device acceptance. This
investigation neither reran board-app CI nor verified its claimed implementation;
its subject is Board's classification of the retained report.

T667's original requirement conditions the operational gate on actual work:

> when its task is a real operational/config/code change MUST NOT be marked `complete`

Its retained latest report explicitly has `GOAL REACHED: no`, nonempty LEFT and
NEEDS YOU, including production automatic-path evidence not established by the
fixture queue or human-posted live queue request. These remain blockers. No
provider reconnection, merge recovery, ownership backfill, billing or provider
trial was attempted. T721's provider/recovery/merge/UI work is outside this task;
the current order says it is waiting to start, and T667 is parked.

## Code versus prompts and overlap

`board/textrules.py:842` defines `verification_gap(answer, summary)`:

> An explicit admission of missing operational proof cannot be scoped away.

It scans both texts without original-task or change context. `not_finished`
(`board/textrules.py:642`) calls that guard before `_open_items`. Other callers
include decision application, auto-accept proof/guards and late-summary withdrawal.
`status.first_task` truncates its view to 3000 characters, so it cannot safely prove
that an original requirement is absent. `ownbranches.of` alone cannot prove no
changes: native tool events can be absent, and a branch can already be merged.
No classifier exception was added on either basis.

Separately, `prompts/decision-engine.md:253` says:

> Operational code/config changes require live behavioral verification.

That is a model instruction; the unconditional deterministic text scan is code.
Neither was changed here. Missing undisclosed proof is not independently detected
by the regex guard. This investigation does not claim semantic scope enforcement
for arbitrary reports or accept the agents' assertions as user acceptance.

Existing #563/#574 and #637 were inspected before editing. #574 introduced the
cloud ownership and operational completion guard; #637 adds guarded auto-accept.
History/PR/issue searches found no identified T721 scope fix. The historical
`trunk-merge/t644-verification-vvdx3tzq` tip `2f27ad3` is #568's merge, not a
new scope fix. No existing ownership/merge/provider implementation was changed.

## Before/after decisions: application code unchanged

| Evidence | Before | After investigation |
| --- | --- | --- |
| Full supplied T670 report, no supplied summary | No verification gap or unfinished reason | Same |
| Full supplied T584 report, no supplied summary | No verification gap or unfinished reason | Same |
| Full supplied T667 report | Blocked; both verification scan and closing fields give independent blockers | Same |
| Operational change with skipped live verification | Blocked | Same |
| Mock-only operational tests | Blocked | Same |
| Agent says trial outside scope and names T999 | Blocked | Same |
| Research label on a real operational change | Blocked | Same |
| Clean report plus synthetic skipped-live summary | Blocked | Same |
| Clean report plus synthetic blockquoted skipped-live summary | Blocked | Same |
| Audit report with an explicit remaining original requirement or GOAL REACHED: no | Blocked | Same |

The synthetic summaries characterize the conservative context-free rule; neither
is a summary supplied for T670 or T584. A quote or stale note is not independently
authoritative current proof, but blindly discarding summaries would break the
existing late-summary missing-trial protection. The retained cases do not justify
that change. Original records have `status: need`, not a completion/park decision
snapshot; that status can also be the row offering the user acceptance.

A concrete remaining diagnostic input, if the claimed production symptom must be
explained, is the **same report message's actual `summary`, `complete`/`parked`/
`needs` state and `lastDecision` reason/input snapshot, with report/run identity**.
Those fields would distinguish a late-summary blocker, an older report, a model
scope judgement, review/guard requirements, or a stale parked mark. Neither a
missing original assignment nor unavailable pytest remains a prerequisite.

## T828 clarification: guarded auto-accept still rejects the T670 report

Rechecked against main `857eaddbfd132b2d84d689d594cd420c754b7edb` using the
unchanged full `T670-report.md`, empty summary and temporary BOARD_DATA:

```text
verification_gap: ''
not_finished: ''
has_live_verification_proof: False
auto_accept_guard_violation:
  ('unverified', 'report does not prove live execution or verification')
```

`decisions.has_live_verification_proof` is settings-independent: the retained
report supplies no recognized positive execution-proof statement. Thus it
returns False even though the two text checks return no unfinished reason.
When guarded auto-accept is enabled, `apply_decision` invokes the separate guard
before accepting, and `auto_accept_guard_violation` returns the result above.
The delayed auto-accept path invokes the same guard. Source quotations:

> `if not has_live_verification_proof(answer, note):`
>
> `return "unverified", "report does not prove live execution or verification"`

See `board/decisions.py` at this revision, lines 1240, 1350, 1563 and 2133.
This distinguishes an ordinary text-check/completion proposal from eligibility
for automatic acceptance. Neither a read-only audit assignment nor clean closing
fields exempts the report from that configured guard. The original source-audit
assignment does not thereby acquire a new provider/billing-trial requirement.

The check called the real functions directly in isolated data. It did **not**
enable auto-accept; the isolated default returned `auto_accept_delay_seconds:
None`. No live/user settings, guard, proof requirement or prompt was changed.
The HTTP regression seeds completion proposals and tests startup withdrawal and
persistence; it does not prove guarded auto-accept eligibility. Consequently,
the earlier passing T670 text-check result must not be read as a claim that it
would auto-accept under that policy. Source/prompt distinctions above remain
unchanged; this is a documentation qualification, not a production-code waiver.

## Real isolated-server and disposable-repository evidence

`tests/test_verification_scope_packet_http.py` starts production `app.Server` and
`web.H` on an OS-selected localhost port with temporary BOARD_DATA. It exercises
real `summaries.uncomplete_if_open`, SQLite persistence, login cookies and
`GET /api/state`. No completion function, HTTP handler, store, Git command or
ownership implementation is mocked. It does not start app maintenance/agent
watchers, call models or substitute a model's semantic verdict.

The server reads the full retained reports and synthetic negative cases. T670
and T584 keep a proposed completion; T667 and negative cases lose it. All remain
outside `done`, with no autoAccepted mark: acceptance stays the user's. Negative
running-thread cases exercise the startup withdrawal path without launching a
provider; ordinary `complete -> continue` dispatch is separately covered by the
existing `test_status_and_routing.py` regressions.

A real disposable Git repository is initialized and committed. Its clean baseline
has no measured changes. Another thread creates/owns `fix/t900-runtime` and commits
a change to runtime.py. Actual diff measurement finds that file; persisted
ownership belongs to T900, not T670, and conflicting ownership is refused. This
measurement is not presented as an input to the current text guard: the current
code does not consume it. A research label still cannot exempt the operational
report. No extra worktree was created in the provided repository.

The new real-server regression passed (1 test). The earlier isolated existing
completion/ownership/routing baseline passed (57 tests). Ruff, mypy (106 source
files), JavaScript syntax, encoding and telemetry (9 tests) passed. Full required
non-browser/browser suites were started; final results are recorded below.

No production fix is forced: the supplied latest-report cases already satisfy
the deterministic completion check, while the actual production parked decision
inputs are absent. Tests/documentation preserve this reproducible finding.

Validation follow-up: the initial browser run completed with 10 passed/5 failed.
Four failures could not create video pages because Playwright's cached FFmpeg
binary was absent; one test calls Playwright's default Chromium directly and its
headless-shell binary was absent. The installed system Chromium passed the other
10 browser tests. Installing the documented Playwright browser/encoder cache and
rerunning is necessary; these failures are not counted as passed or dismissed.
The non-browser suite is still running. No production code was changed to address
these environment prerequisites.

Playwright's documented install failed with HTTP 403 `Domain forbidden` from
`cdn.playwright.dev`. Used installed `/usr/bin/chromium` and `/usr/bin/ffmpeg`
through links in the Cloud user's Playwright executable cache, including the
headless-shell path needed by the one test that ignores BOARD_CHROMIUM. No
repository browser test or system setting was changed. The full browser suite
was restarted with those real executables.

The first full non-browser invocation accidentally set BOARD_POLICY=strict for
the entire suite; it was explicitly interrupted (exit 130) and is not counted as
validation. Restarted all non-browser tests without that override, using CI's
pytest-xdist loadfile isolation with four workers. Separately reran the required
strict telemetry command with BOARD_POLICY=strict: 9 passed.

## Final local validation

- Full non-browser suite with CI-supported loadfile process isolation:
  **3733 passed, 2 skipped, 6 xfailed, 4714 subtests passed in 232.55s**.
  The existing skips/expected failures were not silently changed or added here.
- Full browser suite: **15 passed in 104.75s**, real installed Chromium/FFmpeg.
- Ruff, mypy (106 source files), JavaScript syntax, encoding, diff whitespace and
  strict telemetry (9 tests) passed.
- Test logs: `/tmp/t733-nonbrowser-final.log`, `/tmp/t733-browser-final.log`.
  Earlier failed/interrupted invocations are retained under the unsuffixed names.
- A final fetch found current origin/main `a628a3b6`. Diff against the tested
  `3010dac` baseline showed no changes to textrules.py, decisions.py,
  summaries.py, prompts.py or the decision/orchestrator prompts. Landed provider
  recovery and other unrelated work were inspected for overlap and left alone.
- Exactly the required task worktree exists in addition to the untouched
  original checkout (`8f04deb4`, branch work). The feature branch contains only
  directly relevant tests, supplied evidence fixtures and this investigation.

This is an investigation-only delivery. It supplies regression evidence without
claiming a production scope fix or the historical cause of either parked mark.
A green PR would validate these tests/documentation, not prove host state or
provider behavior. Actual main CI has not been claimed for this branch.
