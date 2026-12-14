# repository structure: which module owns which decision

*13 Dec 2026, on main at `70bb935`. The decision points are numbered as in the table in
`architecture-review.md`. The engine side is designed in `engines.md`; this document places it in the whole.*

## what the code looks like today

`board/` is 50 flat modules, about 23,000 lines. Three of them are over 1,400 lines (`policy.py` 3,068, `decisions.py`
1,484, `web.py` 1,574); `runs.py` (1,243), `useronly.py` (1,161) and `reviewgate.py` (1,027) follow. Next to the package
sit seven programs started as separate processes (`policy_hook.py`, `perm_mcp.py`, `pi_gate.py/.ts`, `steer_runner.py`,
`codex_runner.py`, `cloud_runner.py`) and `skills.py`.

The flat layout is not the problem by itself. The problem is that the name of an engine appears in about 250 places in 18
files, and most decisions have two or three modules that each own part of them:

| concern | modules that each hold a piece |
|---|---|
| "which engine is this thread on" | `steer.engine_of`, `store.py`, `usage.engine_of`, `runs.py`, `continuity.failover`, `reviews.py`, `prompts.py`, `cloud.py` |
| the engine's list and capabilities | `agents.ENGINES`, `WORK_ONLY`, `continuity.PAID`, `READ_ONLY_ENGINES`, `reviews.REVIEW_ENGINES`, `runs.COMPACT_ENGINES`, `decider.FALLBACKS`, `steer.LIVE`, `steer_runner.ADAPTERS`, `continuity.SIDS`, `threads.ENGINE_SID` |
| the command line of an engine | `agents.py`, `runs.py` (start and compact), `reviews.py`, `decider.py`, `summaries.py`, `cloud_runner.py`, the three runners |
| limit wording | `continuity.SIGNATURES`, `limits.NOTICE`, `textrules.usage_limit_at`, `decider.py` |
| the command check | `policy_hook.py`, `pi_gate.py`, the agy form of `pi_gate.py`, `permissions.py`, `perm_mcp.py` |
| who stops a thread | the eighteen mechanisms in `thread-stops.md` |

## the layers

Each layer may import only from the layers below it. That is the whole rule; it is what keeps the next change from
needing eight modules.

```mermaid
flowchart TB
  subgraph surface[surface: what people and agents call]
    web[web, payload, pagefiles, buttons, status]
  end
  subgraph orchestration[orchestration: what happens to a thread over time]
    loop[events loop: limits, waits, startwhen, holds, ciwatch, rounds, selfupdate]
    runs[runs: start, read, end a run]
    decide[decisions: decider, decisions, brakes, summaries, reviewgate, reviews, orch, intake]
  end
  subgraph authority[authority: may this step happen]
    auth[policy, permissions, grants, useronly, peers, ownbranches, gate]
  end
  subgraph engines[engines: how an agent CLI is driven]
    eng[engines: base, registry, claude, codex, pi, antigravity, cloud]
    run[runner programs: steer_runner, codex_runner, cloud_runner, hook and gate programs]
  end
  subgraph core[core: state and shapes]
    store[store, shapes, config, events, threads, usage, stats, statscache, statsview, decision log]
  end
  surface --> orchestration
  orchestration --> authority
  orchestration --> engines
  authority --> core
  engines --> core
  engines -. "board.gate.check" .-> authority
  loop --> runs
  decide --> runs
```

The one dotted edge is deliberate: a gate program started by an engine asks the board's single check. The check itself
is in `authority`, and an engine never decides anything by itself.

## which module owns which decision

"Owns" means: it is the only module that makes the decision; other modules call it and do not repeat its rule.

| owner (target) | decision points | modules today | what moves or is removed |
|---|---|---|---|
| `engines/` | how to start, resume, steer, stop and read an agent CLI; what it reported; what its own limit text means; which engines exist and what they can do; one-shot calls | `agents.py` (engine parts), `runs.py` (the per-engine branches of `start_run`, `start_compact`, `launch_facts`), `steer.py`, `usage.py` (argv parsing), the runners, `decider.run_engine_*`, `reviews.start_review`, `summaries.py` (argv), `cloud.py` | each adapter holds its own piece; the capability tuples become one table |
| `authority/gate` | 1: the command check as one function and the per-engine translators | `policy_hook.py`, `pi_gate.py`, `permissions.route` | one `board.gate.check`; three wrappers shrink to translators |
| `authority/permissions` | 3: card or answer for a step the check sent to the board | `permissions.py`, `perm_mcp.py`, `grants.py` | unchanged here; the per-step yes and the explicit `allow` are in flight |
| `authority/useronly` | 4: whether a quoted yes counts | `useronly.py` | unchanged |
| `authority/identity` | 23: who sent a request | `web.py` (`_agent`, the route guards), `peers.py`, `relay.py` (the user's own assistant session) | the seven route guards become one helper (review H7) |
| `decisions/` | 5, 6, 7, 8, 9: summary, brakes, hand-over, the engine's decision, the returns | `summaries.py`, `brakes.py`, `decisions.py`, `decider.py` | `decider.py` loses its per-engine runners to `engines/` |
| `decisions/review` | 10, 11, 12: gate, other starts, rounds | `reviewgate.py`, `reviews.py`, `rounds.py` | one function starts every review (review H1) |
| `orchestration/orch` | 13, 14, 15: events, re-ask, the orchestrator's turn | `orch.py`, `intake.py` | unchanged |
| `orchestration/blockers` | 16–19, 21 and the stop mechanisms of `thread-stops.md` | `limits.py`, `holds.py`, `waits.py`, `startwhen.py`, `brakes.py`, `ciwatch.py`, `status.py` | the blocker function proposed in `thread-stops.md`; limits read their engine's wording from `engines/` |
| `orchestration/continuity` | 20: which engine next, which account is out, the hand-over | `continuity.py` | keeps order, accounts and caps; its signature tables and `model_for` go to `engines/` |
| `surface/` | 22, the page, the API | `web.py`, `payload.py`, `buttons.py`, `pagefiles.py`, `status.py` | `web.py` split by route group later |
| `core/` | state, the decision log, usage ledger, settings | `store.py`, `shapes.py`, `config.py`, `events.py`, `threads.py`, `usage.py`, `stats.py`, `statscache.py`, `statsview.py` | `usage.py` keeps the ledger, loses argv parsing; `statscache.py` keeps the stats' facts ready so the page opens at once |

## the package layout, when it is time

Moving files is a last step, not a first one: a rename of 50 modules is one enormous diff that every open pull request
conflicts with. The layout the plan ends in:

```
board/
  core/           store, shapes, config, events, threads, usage, stats, statscache, statsview
  authority/      policy, permissions, grants, useronly, peers, ownbranches, gate
  engines/        base (Capabilities, Engine, Event, RunPlan), registry,
                  claude, codex, pi, antigravity, cloud, oneshot
  decisions/      decider, decisions, brakes, summaries, reviewgate, reviews, rounds
  orchestration/  runs, orch, intake, limits, holds, waits, startwhen, ciwatch, continuity, selfupdate
  surface/        web, payload, pagefiles, buttons, status
runners/          steer_runner, codex_runner, cloud_runner     (started as separate programs, `python -I`)
gates/            policy_hook, pi_gate.py, pi_gate.ts, perm_mcp
```

Until then `board/engines/` is the one new package and everything else stays where it is. Its only imports are `core`
modules (`config`, `store`, `shapes`) and, for the gate, `authority`.

## migration, in small steps

Each step is one pull request that ships alone, keeps the tests green and changes no behaviour unless it says so.

1. **This document set.** No code. *Done.*
2. **The interface and the capability table.** `board/engines/base.py` (`Capabilities`, `Engine`, the event and plan
   types) and `registry.py` with one `Capabilities` per engine. Replace the tuples and dicts named above with reads
   of that table, `engine_of` with one function, and add a test that counts engine string literals outside `board/engines/`
   and fails when the count rises (a ratchet, lowered with every later step). No behaviour changes. *Done:* `caps.py` is the
   one table; the registry is `engines/__init__.py`; `tests/test_engine_table.py` holds the ratchet.
3. **Pi behind the interface** (the smallest engine, with the cleanest edges). `pi_args`, `pi_gate`, `PI_THINKING`,
   `pi_handover`, its signatures, its compaction and its branch of `start_run` become `engines/pi.py`; `runs.start_run`
   calls `engines.get("pi").plan_run(ctx)` for Pi. A conformance test runs the interface against a fake `pi` program.
   *Done* except `pi_gate` (the gate environment is shared with Antigravity and Codex and stays in `agents.py` until step 5).
4. **Antigravity**, same pattern (its hook folder, git rules, transcript reader, signatures). Shares nearly all of Pi's
   gate, which now has one owner. *Done* (`engines/antigravity.py`; the limit wording of Pi and Antigravity is in
   `engines/wording.py`, a data module with no board imports).
5. **The gate as one function.** `board.gate.check` with the wrappers (Claude's hook, Pi, Antigravity, and Codex's, which
   the command-check work already added as `pi_gate.py --codex`) as translators. Fail-closed rules are tested once for all. *Done* (`pi_gate.FORMATS`, `board/engines/gate.py`,
   `tests/test_engine_gate.py`; Claude's hook stays its own program: it speaks Claude's form).
6. **Claude.** The largest: `claude_args`, `claude_settings`, the opus-plans switch, the bridge, and the other five places
   that build a Claude argv. The in-flight hook and classifier work lands first so this is a move, not a rewrite. *Done:* the run a thread starts is planned in `engines/claude.py`, which also holds `claude_args` and
   `claude_settings` (wrappers stay in `agents.py`); the model routing stays in `agents.py`.
7. **One event shape.** `Engine.read` replaces the two parsers in `runs._read_run`, `RunActivity.see`, `intake.read`
   and `usage._head_facts`. *First slice done:* `board/engines/events.py`
   (`read(line)`), used by `RunActivity` and `ownbranches`; the other readers follow, one per pull request.
8. **One-shot calls.** `engine.ask` replaces `decider.run_engine_*`, the review starts and `summaries.py`'s own argv.
9. **Limits in one place.** The signatures, `limits.NOTICE` and `textrules.usage_limit_at` collapse into
   `classify_ending`; `continuity` reads capabilities only.
10. **Codex behind the interface.** The per-run hook is already in place (the command-check work). What is left is
    `approval_policy=never` with a sandbox the board picks, answering `requestApproval` through the board instead of
    declining it, and moving Codex's command lines (three places) into `engines/codex.py`. *Moved:* the run a thread starts
    and its compaction are planned in `engines/codex.py`; the command line of a plain `codex exec` (reviews, the decision
    engine) stays in `agents.py` until step 8. *Done:* `approval_policy=never`, the board's sandbox pick, and the runner answering `requestApproval` through the
    board's check, proven with a real Codex run on a second board (`tests/real_codex_approval_once.py`).
11. **Cloud** behind the interface, with the rule that a thread holding a user-tier go-ahead is not moved there. *Done:* `engines/cloud.py`, the
    guard in `cloud.set_cloud` and a command check after the fact on what the session ran (it cannot be put in front of it).
12. **Package moves** (`core/`, `authority/`, …), one package per pull request, with a re-export shim for a release so
    open pull requests still import. *Started:* `core/shapes.py` and `core/textrules.py` hold the shared
    helpers. The statistics group (`cleanup`, `periods`, `stats`, `statscache`, `tokenstats`, `usage`) also lives in `core/`.
    Core siblings import each other directly, so circular imports share the implementation module. Old paths alias
    the same module, preserving patches and mutable state. The layer test inspects the
    packaged implementations; the other modules remain at their existing paths.
13. **Layer test.** A test that reads every module's imports and fails when a layer imports one above it. *Done:*
    `tests/test_layers.py` gives every module a layer (core, authority, engines, orchestration, surface: the decision
    modules and the timers share the orchestration layer, as in the diagram), reads each module's module-level imports and
    fails on an import that goes up. An import inside a function is how a cycle is broken and is not counted. The twelve
    that go up today are listed in the test (`KNOWN_UPWARD`) and may only be removed: `store` imports `orders`, `payload`,
    `peers` and `quiet`; `agents` imports `prompts` and `status`; `permissions` imports `intake` and `quiet`; `steer` imports
    `looking` and `orders`; `stats` imports `threads`; `cleanup` imports `peers`. Each is a part that belongs lower or an
    import that belongs inside its function; they go one per pull request.

Done after step 3: one engine has a single file that owns it, and the interface has been used by something real. Steps 4
to 11 are mechanical copies of that pattern. The risk to watch is `runs.py`: three of the steps edit `start_run`, so each
one removes its branch completely before the next starts, and the three open pull requests that touch it are merged first.

## rules for new code

- A new engine is one file in `board/engines/`, one table row, and a conformance test; it needs no change in `runs.py`,
  `continuity.py`, `usage.py` or `web.py`.
- A string compare with an engine name outside `board/engines/` is a defect; ask the capability instead (`caps.steerable`,
  not `engine in ("claude", "pi")`).
- A decision has one owner. If two modules need the same answer, one calls the other; neither copies the rule.
- Every engine's own refusal is recorded as a decision. A refusal the board cannot see is a defect of the adapter.

## Standalone entry points

The runner implementations live in `runners/`. The original `steer_runner.py`, `codex_runner.py` and `cloud_runner.py` paths execute those implementations in the same globals, preserving imports, patches and `python -I` execution. Type checks follow the same implementations as before the move.

The gate implementations live in `gates/`. Old Python entry points preserve isolated execution; the Pi extension re-exports its default entry point. Frozen runtime files keep their original names and copy the complete packaged sources, preserving hash checks and standalone loading.

## Package paths in review

The old files are compatibility imports. Their implementations are retained at these paths:

- `board/adopt.py` → `board/orchestration/adopt.py`
- `board/agents.py` → `board/engines/agents.py`
- `board/app.py` → `board/surface/app.py`
- `board/batches.py` → `board/orchestration/batches.py`
- `board/brakes.py` → `board/orchestration/brakes.py`
- `board/bulk.py` → `board/orchestration/bulk.py`
- `board/buttons.py` → `board/orchestration/buttons.py`
- `board/ciwatch.py` → `board/orchestration/ciwatch.py`
- `board/classifier.py` → `board/authority/classifier.py`
- `board/cleanup.py` → `board/core/cleanup.py`
- `board/clearcheck.py` → `board/orchestration/clearcheck.py`
- `board/cloud.py` → `board/orchestration/cloud.py`
- `board/cloudmerge.py` → `board/orchestration/cloudmerge.py`
- `board/config.py` → `board/core/config.py`
- `board/continuity.py` → `board/orchestration/continuity.py`
- `board/decider.py` → `board/orchestration/decider.py`
- `board/decisions.py` → `board/orchestration/decisions.py`
- `board/discard.py` → `board/orchestration/discard.py`
- `board/drivers.py` → `board/authority/drivers.py`
- `board/effective.py` → `board/orchestration/effective.py`
- `board/events.py` → `board/orchestration/events.py`
- `board/followups.py` → `board/orchestration/followups.py`
- `board/ghcalls.py` → `board/core/ghcalls.py`
- `board/grants.py` → `board/authority/grants.py`
- `board/holds.py` → `board/orchestration/holds.py`
- `board/intake.py` → `board/orchestration/intake.py`
- `board/limits.py` → `board/orchestration/limits.py`
- `board/looking.py` → `board/orchestration/looking.py`
- `board/orch.py` → `board/orchestration/orch.py`
- `board/orders.py` → `board/orchestration/orders.py`
- `board/ownbranches.py` → `board/authority/ownbranches.py`
- `board/pagefiles.py` → `board/surface/pagefiles.py`
- `board/payload.py` → `board/surface/payload.py`
- `board/peers.py` → `board/authority/peers.py`
- `board/periods.py` → `board/core/periods.py`
- `board/permissions.py` → `board/authority/permissions.py`
- `board/policy.py` → `board/authority/policy.py`
- `board/probes.py` → `board/orchestration/probes.py`
- `board/prompts.py` → `board/orchestration/prompts.py`
- `board/quiet.py` → `board/orchestration/quiet.py`
- `board/reader.py` → `board/orchestration/reader.py`
- `board/relay.py` → `board/surface/relay.py`
- `board/reviewgate.py` → `board/orchestration/reviewgate.py`
- `board/reviews.py` → `board/orchestration/reviews.py`
- `board/rounds.py` → `board/orchestration/rounds.py`
- `board/runs.py` → `board/orchestration/runs.py`
- `board/runsettings.py` → `board/orchestration/runsettings.py`
- `board/selfupdate.py` → `board/orchestration/selfupdate.py`
- `board/shapes.py` → `board/core/shapes.py`
- `board/startwhen.py` → `board/orchestration/startwhen.py`
- `board/stats.py` → `board/core/stats.py`
- `board/statscache.py` → `board/core/statscache.py`
- `board/statsview.py` → `board/surface/statsview.py`
- `board/status.py` → `board/orchestration/status.py`
- `board/steer.py` → `board/engines/steer.py`
- `board/steps.py` → `board/orchestration/steps.py`
- `board/store.py` → `board/core/store.py`
- `board/summaries.py` → `board/orchestration/summaries.py`
- `board/textrules.py` → `board/core/textrules.py`
- `board/threads.py` → `board/orchestration/threads.py`
- `board/tokenstats.py` → `board/core/tokenstats.py`
- `board/told.py` → `board/orchestration/told.py`
- `board/usage.py` → `board/core/usage.py`
- `board/useronly.py` → `board/authority/useronly.py`
- `board/waits.py` → `board/orchestration/waits.py`
- `board/web.py` → `board/surface/web.py`
