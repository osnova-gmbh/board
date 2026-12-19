# Torn cloud-request menu

Read-only investigation. No app, test, prompt or workflow edits.

## Observation
The retained full-suite log (a file on the machine that ran the suite, not available to this investigation) reported
`test_user_can_abandon_local_cloud_request_from_page_control[torn]` failing at the 5000 ms
`expect(menuitem "abandon local cloud wait")` check in a 1274 s full run. The retained accessibility
dump showed a row menu with rename and run-on actions only. The isolated case later passed.

## Verdict: not reproduced, historical cause not proven
- Failing source: the suite's head `e1a0a291` (merge of main `3c25c209`, filesystem guard with `request.json`, filter `waiting`).
  Isolated test: 3/3 pass at 8 s. Four more runs with 12 busy-loop CPU burners on 4 cores: 12/12 pass (menu item in ~0.1 s).
- Current main `c67a9262` (SQLite `runs` guard, filter `need`): 3/3 pass.
- The torn-guard UI code path is the same shape in both revisions, so this is not a regression I can point to.
  The retained Windows run environment (PID reuse, suite-long state) cannot be rebuilt here.

## How the menu decides (static/board.js `rowMenu`, board/cloudturns.py `request_info`)
The item needs all of these, in order:
1. Client projection of the row: `t.cloud`, provider `codex`, `run !== "running"`, `status !== "done"`, not `t.held`.
2. `GET /api/threads/cloud-request` (under `store.lock`) returns `available: true`.
3. The menu element must still be the open one when that fetch resolves (`ctx !== menu` drops the item silently;
   `.catch(()=>{})` also swallows fetch failures).

Ownership is NOT part of visibility. `available` is true whenever a guard exists (or a legacy receipt),
even if torn. Ownership gates `can_abandon` and the POST. So a torn-but-owned guard cannot hide the item
by itself; an absent item points at step 1, a missing guard / non-cloud server state, a slow or failed fetch,
or a replaced menu. These are the candidate causes, in order of fit; none is confirmed:
- Page projection of T509 differed at the instant of right-click (async SSE/state update from background loops).
- Fetch slower than 5000 ms behind `store.lock`, or failed, with the error swallowed by the page.
- Guard row/dir swept or replaced by background cloud recovery between setup and click.
PID reuse of the dead claim child (old `runs.pid_alive(pid)` without start-time check) was ruled OUT as the
cause of a missing item: it leaves the item visible and turns `can_abandon` false (control below).

## Matched controls (scratch driver `evidence/torn-request-menu-probe.py.txt`, real server, SQLite/files, real Chromium)
Same results at `e1a0a291` and at main:

| case | menu item | can_abandon | POST abandon |
|---|---|---|---|
| torn guard, owned (run.json matches, watcher gone) | shown ~0.1 s | true | allowed (existing test) |
| torn guard, watcher PID alive (PID reuse) | shown | false: "watcher must be verifiably gone" | 409 |
| torn guard, launch receipt names another guard (foreign) | shown | false: "no trusted native launch identity" | 409 |
| guard and receipt absent | hidden | false | n/a |
| thread not a cloud thread | hidden | false | n/a |

A thread with status `done` is not an owned torn request and is not a case here; the server rule that blocks abandonment for it is unchanged and was not browser-tested.

Torn vs genuinely absent/foreign: torn+owned is `available` + `damaged` with identity recovered from the
native launch receipt (`run.json` + the thread's `log` path + `runId`); foreign/absent lose that identity
and stay blocked. The ownership protections held in every adverse control.

## Limits
- The retained log, run environment and Windows host are not available here, so the original timing and
  PID-reuse conditions cannot be replayed. No Windows verification was requested or run.
- A fix is out of scope. If the flake recurs, the useful evidence is: the `/api/threads/cloud-request`
  response time and body, and the page's `S.threads.T509` fields at right-click, captured in the suite.
