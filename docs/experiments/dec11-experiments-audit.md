# December 11–13 Experiments & Duplicate Threads Audit

*Prepared 2026-12-14 before closing stale woken threads during board recovery. All threads below are safe to mark `done` in `data/state.json`.*

## How These Threads Woke Up on Dec 14

They were **not** intentionally restarted as new work:
1. PR `#358` / `#364` (`effective_state`) added arbitrary 24-hour expiration clocks to older holds and stops.
2. On Dec 14, `orchRounds` / `orchTold` flagged these Dec 11–13 threads (`T176`–`T195`, `T237`–`T245`, `T451`–`T459`) as `expired`.
3. Between `20:29–20:34Z` (`21:29–21:34 +0100`), they were re-dispatched, hit Claude's weekly quota limit, failed over to local Codex (contributing to the 54-process local storm), and were manually stopped by the user at `21:18Z` (`"stopped by you."`).

---

## 1. Skills vs. No-Skills Experiment — **INVALID (Must Re-Run)**

- **Summary report:** [docs/experiments/skills-2026-12.md](skills-2026-12.md)
- **Why INVALID:** The `core` skills plugin was installed *after* cloud sessions started, so **the Skill tool returned `"Unknown skill"` in all 10 skills-arm runs**. Neither group actually loaded skills natively (agents self-reported reading `SKILL.md` manually). On `2026-12-14T21:06:39Z`, coordinator thread **`T171`** explicitly retracted the report's conclusion:
  > *"**Neither group loaded skills.** I incorrectly presented the tie as evidence about their effectiveness. I retract that conclusion."*
- **Required future Experimental Engine safeguard:** Add a **pre-flight invariant check** on turn 1 (confirm the Skill tool actually resolves and loads the target skill). If any experimental invariant fails, **abort the entire experiment immediately** instead of running all 20 threads and generating an invalid summary.

| Thread | Arm | Repo / Task | Draft PR | Recorded Outcome | Validity |
|---|---|---|---|---|---|
| `T171` | Coordinator | `experiment: agent-db without skills` | — | Produced `docs/experiments/skills-2026-12.md`; retracted conclusion Dec 14 21:06Z | **INVALID** |
| `T176` | Skills | `board` task 1: Test run-log parsing for own branches | closed unmerged | Hit `Unknown skill`; judge 7.5 (lost to no-skills 8.8) | **INVALID** |
| `T177` | Skills | `board` task 2: Make stats inputs robust to damaged data | `#106` (closed) | Hit `Unknown skill`; checks passed; judge 8.4 | **INVALID** |
| `T178` | Skills | `board` task 3: Show the board's goals on stats page | closed unmerged | Hit `Unknown skill`; judge 8.8 | **INVALID** |
| `T179` | Skills | `board` task 4: Measure decisions per hour on stats | closed unmerged | Hit `Unknown skill`; judge 8.5 | **INVALID** |
| `T180` | Skills | `board` task 5: Propose rules for recurring user questions | closed unmerged | Hit `Unknown skill`; read nonexistent log source; judge 7.0 | **INVALID** |
| `T181` | No skills | `agent-db` task 4: cheaper `begin_request` | `agent-db#365` (closed) | All 9 checks passed; judge 8.0 | **INVALID** (paired arm failed) |
| `T182` | No skills | `agent-db` task 5: OpenAPI compat check | `agent-db#369` (closed) | Checks passed; judge 8.5 | **INVALID** (paired arm failed) |
| `T183` | No skills | `agent-db` task 1: strict CLI args | `agent-db#367` (closed) | 15 tests passed; judge 7.5 | **INVALID** (paired arm failed) |
| `T184` | No skills | `agent-db` task 3: backlog trigger on outcome | `agent-db#373` (closed) | Checks green, follow-up hit limit; judge 8.0 | **INVALID** (paired arm failed) |
| `T185` | No skills | `agent-db` task 2: `compose up --build` | `agent-db#371` (closed) | Checks green; judge 8.5 | **INVALID** (paired arm failed) |
| `T186` | Skills | `agent-db` task 1: Strict argument parsing for agentdb service CLI | `agent-db#368` (closed) | Hit `Unknown skill`; judge 9.0 (not fully blind) | **INVALID** |
| `T187` | No skills | `board` task 3: goals on stats page | `#111` (closed) | Checks green; judge 8.6 | **INVALID** (paired arm failed) |
| `T188` | No skills | `board` task 2: robust stats inputs | `#108` (closed) | All 4 criteria verified; checks green; judge 8.1 | **INVALID** (paired arm failed) |
| `T189` | No skills | `board` task 5: recurring question rules | `#112` (closed) | Checks green; judge 7.9 | **INVALID** (paired arm failed) |
| `T190` | No skills | `board` task 1: run-log parsing tests | `#116` (closed) | Checks green; judge 8.8 | **INVALID** (paired arm failed) |
| `T191` | No skills | `board` task 4: decisions per hour | closed unmerged | Already marked `done`; judge 7.4 | **INVALID** (paired arm failed) |
| `T192` | Skills | `agent-db` task 5: OpenAPI breaking-change detection | `agent-db#366` (closed) | Hit `Unknown skill`; judge 8.0 | **INVALID** |
| `T193` | Skills | `agent-db` task 2: Compose up always rebuilds Postgres image | `agent-db#387` (closed) | Hit `Unknown skill`; Windows 17 test failures; judge 7.5 | **INVALID** |
| `T194` | Skills | `agent-db` task 3: Skip backlog trigger on non-outcome updates | `agent-db#374` (closed) | Hit `Unknown skill`; follow-up hit limit; judge 8.5 | **INVALID** |
| `T195` | Skills | `agent-db` task 4: Cheaper `begin_request` context row | closed unmerged | Hit `Unknown skill`; follow-up hit limit; judge 7.5 | **INVALID** |
| `T265` | Follow-up test | `skill linking end-to-end test (claude and pi)` | — | Broke off repeatedly on Dec 14 without completing | **INCOMPLETE** (re-test before re-running Skills experiment) |

---

## 2. CleanFilm Judge Model Comparison — **PARTIAL / INCOMPLETE (Must Re-Run if Needed)**

Six benchmark threads created Dec 12 (`T237`–`T241`, `T245`) comparing Claude Haiku / Sonnet / Opus judge tiers across 247 photo candidates:

| Thread | Task | Result | Status |
|---|---|---|---|
| `T237` | `cleanfilm judge haiku-medium` | Hit Claude weekly limit on re-wake; stopped | Incomplete |
| `T238` | `cleanfilm judge haiku-xhigh` | 10 sessions covering all 247 candidates completed earlier | Results saved |
| `T239` | `cleanfilm judge sonnet-medium` | Original worktree and verdict files missing on disk | Missing artifacts |
| `T240` | `cleanfilm judge sonnet-high` | Verified 10 sessions / 247 candidates across 10 photos | Completed |
| `T245` | `cleanfilm judge opus-medium` | Original worktree and `PLAN.md` missing on disk | Missing artifacts |
| `T241` | `cleanfilm scoring sheet` | Incomplete — stalled on local execution tools before scoring sheet was written | Incomplete |

*(Note: `T242`, `T243`, `T244` in this numeric range were unrelated board PRs `#145`/`#151` and a review, all already `done`.)*

---

## 3. Duplicate Already-Merged Board Threads — **SUPERSEDED (Safe to Mark `done`)**

| Thread | Title | Reason Safe to Close |
|---|---|---|
| `T451`, `T452` | `board: detachable, floating orchestrator panel` | Duplicate threads for already-merged PR `#332` (now archived/deferred to `docs/specs/detachable-orchestrator.md`). |
| `T455`, `T456`, `T457`, `T458`, `T459` | `board: restart and update never blocked by a waiting card` | 5 duplicate threads for already-merged PR `#323` (now isolated on `feature/restart-survival`). |

---

## 4. Old Non-Done Threads Explicitly **KEPT** (Not Closed in Wave 8)

- `T112` (`invoice manager book`), `T114` (`agentdb: production-grade filesystem artifact store`), `T116` (`agentdb: G6 full tenant purge`), `T154` (`phase 2: first manual ephemeral run`)
- `T196`–`T199` (`Invoice processor post-mortem` & `Invoice 2: business specification and golden set` — `T198` and `T199` remain deferred waiting to start).
