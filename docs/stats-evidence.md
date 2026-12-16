# Stats evidence

T629 implements T627 option A, the quiet scorecard. The signed-in page reads the
same `scorecard` object from `/api/stats` that is available from
`/api/stats/quality`. Use `?period=day` for the preceding 24 hours or
`?period=week` for seven days. The upper endpoint is the snapshot time, exclusive.
The legacy quality fields remain scalar samples. The run breakdown retains its
own historical seven-day series. Token windows include all engines and helpers.

Board records reply provenance, usage, lifecycle transitions, acceptance, review
decisions, SSE frame sizes and request latency locally. The background builder
reads complete lines, including monthly quality and generation files. Unknown
history stays unknown. No migration can reconstruct human acceptance or an
original CI failure from a final answer. The writer is asynchronous and counts
dropped events. Abrupt termination can lose queued samples.

Live SSE and Stats latency samples go to daily files in `stats-live/` under
`BOARD_DATA`. The writer retains the current UTC day and the preceding
14 days for both seven-day windows. The cache reads these files on its next
normal build, typically within a minute while Stats is open. They do not
trigger a rebuild. Existing quality records remain readable and unchanged.

Previous-period comparisons show each window’s observed generations, even
across a rollout. Saved baselines must also match generation scope. Filtered
thread evidence requires matching work in that window. Standalone reports
must supply the selected dimensions. Blank lines in imports are ignored.

## Importing external evidence

Run `python -m board.statsimport < reports.jsonl` with the same `BOARD_DATA` as
the server. Only use trusted exports. Each input is a JSON object on one line.
Times are UTC epoch seconds. Use stable IDs across retries. A later observation
of the same metric and event ID supersedes its earlier version. Do not send
credentials, code, PR bodies or messages. This is a local importer, with no
public write endpoint, automatic provider polling or changes to repository policy.

The following examples use invented data.

```jsonl
{"metric":"mutationKillRate","repo":"o/r","headSha":"abc","suite":"core","version":"v1","at":1800000000,"outcomes":["killed","survived","timeout"]}
{"metric":"checks","thread":"T1","repo":"o/r","pr":5,"firstHead":"abc","required":["test"],"checkVersion":"v1","attempts":[{"at":1800000000,"headSha":"abc","attempt":1,"checks":{"test":"failure"}},{"at":1800000060,"headSha":"abc","attempt":2,"checks":{"test":"success"}}]}
{"metric":"mainChecks","repo":"o/r","states":[{"at":1800000000,"state":"failed"},{"at":1800000600,"state":"green"}]}
{"metric":"quota","source":"provider","eventId":"pool1-1","provider":"Claude","family":"all","pool":"pool1","start":1799900000,"reset":1800504800,"at":1800000000,"used":0.21}
```

* For a linked implementation PR, pass `--github` and an object such as
  `{"metric":"pull","thread":"T1","repo":"o/r","pr":5}`. Board reads the PR
  through GitHub REST. Repeat after merge. Add `episodeId` for reopened work.
  Never infer ownership from a PR mention. Provide the first reviewable head
  and the complete ordered check history as in the checks example. A pending
  or cancelled first attempt stays unknown. For default-branch outages supply
  the required-set state timeline, including explicit unknown gaps.
* Suite reports use the same structure as mutation results. Supply
  `realVsMockTestRatio` with real/mockOnly, `visualRegressionFailRate` with
  failed/passed, or `uiScopeCreepRejectionRate` with rejected/accepted.
  Include the classifier, baseline, browser, viewport or adjudication identity
  in suite and version as appropriate. Other outcomes count as exclusions.
* For `githubReview`, include eventId, repo, thread, requested, started,
  substantive and the verdict time at. For coldLoadMs include source, eventId,
  fixture, browser, device, commit, at and value. The Playwright gate writes
  its individual navigation samples to `cold-load.jsonl` in the capture directory.
* Supply repo, pr, thread, source, eventId and at on pr, merge, hotfix, defect
  and allocation records. For hotfix and defect, at is detection time and
  confirmed must be true. Include confirmedAt for defects. Set hotfixThrough
  and defectThrough on the merge only through verified observation coverage.
  The maturation horizons are one day and seven days. Supply allocationComplete
  only after reconciling all work, review and helper calls. Each allocation
  needs callId, weight, usd, basis of api and priceSource. One allocation per
  call and PR, with total weight across PRs at most one. Unknown USD or
  incomplete attribution suppresses the headline. Subscription invoices are
  a separate cost basis.
* Quota values use a pseudonymous pool, provider (Claude, Codex or Gemini),
  entitlement start and reset, and used fraction. Provide at least two
  snapshots in each selected span for extrapolation. Current and reference
  burn use the actual elapsed time between the first and last readings in
  each pool, family and reset window. They never span a reset. Older saved
  baselines without quota evidence show unavailable. Only weekly windows have a daily
  budget reference. No credentials or token-to-entitlement conversions.

Forecasts are experimental. The last 60 days of creation cohorts supply
phase-matched survival estimates. At least 30 comparable histories and 20
observed endpoints are required. The five-minute rolling-origin backtest
reports coverage and mean absolute error on eligible observed outcomes for up
to 50 recent cases. It cannot certify calibration on a new installation.
