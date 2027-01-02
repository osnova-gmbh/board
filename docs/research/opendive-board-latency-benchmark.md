# OpenDive and Freefall for Board UI testing: latency evidence

Question: should Board adopt OpenDive (`elreco/opendive`, MIT) or Freefall (`walidboulanouar/freefall`, MIT) to click through its own UI in end-to-end and vision tests?

## What the two projects are (from their READMEs only)

| | OpenDive | Freefall |
|---|---|---|
| Role | Voice/desktop assistant that controls apps through Cua Driver | Desktop-control loop with a latency profiler |
| Stack | Node.js 24, Electron | macOS app in Swift (macOS 14+), Python 3.11+ brain and CLI |
| Control path | Drive mode targets controls by name through Cua Driver; snapshots and a live screen go to the model | Pixel clicks and typed input, optional local pointer model |
| Local fast path | Simple commands ("open Firefox", "scroll down") run with no model call | "Instant commands" run with no model call |
| Model choice | Own choice: ChatGPT via Codex, Gemini Live, OpenAI, OpenRouter, custom OpenAI-compatible endpoint, local Ollama | Any provider; measured with Gemini 3.1 Flash Lite via OpenRouter |
| Safety | Dry run previews actions; "Allow once" approval; stops on an uncertain click | Separate pixel-click safety decision (about 0.4 s median on the OpenAI Decisions API) |
| Latency | Compares 11 models on ten tasks; its README says these are not speed benchmarks; figures are in `docs/latency.md`, not read for this report | Six clocks per action (observation, transport, inference, dispatch, app response, feedback) to local JSONL; 20-run numbers for an M1 Pro |

Freefall's published p50, offline with a simulated 20 ms app: instant command 23 ms; typing 46 ms alone and 1,232 ms with model times; pixel click 45 ms alone and 1,678 ms with model times.

Not verified: OpenDive's architecture docs (`docs/cua-driver.md`, `docs/latency.md`, `docs/linux.md`) were not read, and neither project was run. The README does not use the term "accessibility tree" for OpenDive. Both projects target a person's desktop (macOS first); neither is a Linux CI tool today.

## What was measured here

**Scope.** A headless/Xvfb benchmark of a real Board server on a seeded temp board with the zero-cost fixture engine, not a run against a live Board with real agents and a full-size history, and not a run of OpenDive, Freefall or any vendor click loop. Page-side times (act, app) and snapshot/screenshot costs are measured; model times are assumptions. A live-Board run is not needed for the adopt/adapt decision below.

`scripts/bench_opendive_board.py` starts a real `server.py` on a seeded 60-thread board (fixture engine, temp data folder) and drives it with Playwright Chromium, headless or headed under Xvfb. Four actions, 20 rounds each after one warm-up round, 1440x900:

- click a filter tab, open a thread, switch the Bridge view (screens/chat key), toggle Settings (the gear, which opens the settings canvas app), on the `staging` UI.

Measured clocks: **see** (`aria_snapshot` or PNG screenshot), **act** (the click call), **app** (pointer down until the next frame that shows the result, timed in the page), **check** (a second snapshot or screenshot). Modeled clocks, not measured: **think** (assumed 1,000 ms for an a11y-snapshot loop and 1,500 ms for a screenshot loop, in line with Freefall's 1.2-1.7 s) and **send** (screenshot bytes at an assumed 50 Mbit/s uplink). No Codex, Claude or Antigravity loop was run: the `a11y` and `vision` profiles show where the time of a snapshot-per-step and a screenshot-per-step loop goes on this UI. Override the assumptions with `--think-a11y-ms`, `--think-vision-ms`, `--uplink-mbps`.

Median ms, headed Xvfb run (headless `local` totals: 100, 86, 221 and 71 ms):

| Action | act | app | local (no model) | a11y loop | vision loop |
|---|---:|---:|---:|---:|---:|
| click tab | 49 | 52 | 103 | 1,213 | 1,768 |
| open thread | 63 | 20 | 82 | 1,127 | 1,745 |
| switch Bridge view | 0 | 203 | 203 | 1,262 | 1,893 |
| toggle Settings | 53 | 13 | 66 | 1,159 | 1,760 |

What it shows:

- The Board answers a click in 65-205 ms. A model step costs 1-1.5 s, so about 80-90% of a model-driven step is think time; see, send and check add 100-250 ms. The UI is not the bottleneck of a vision loop.
- A snapshot loop saves about 600 ms a step over a screenshot loop in this model, almost all of it the assumed think gap, and about 100 ms measured (smaller snapshot, no upload).
- Switching the Bridge view is the slowest transition (203 ms page time, about 4x a tab switch): the one UI action worth a look on its own.
- A test that already knows its selector needs no model at all: that is the `local` column, and it is what the existing Playwright tests do.

## Recommendation

- **Adapt, do not adopt.** Take Freefall's idea, a per-action log of the six clocks, and keep the measuring inside Board's Playwright tests. Use `scripts/bench_opendive_board.py` for that; it runs on Linux CI and under Xvfb.
- **Do not add OpenDive or Freefall as a dependency for Board UI tests.** Both drive a person's macOS desktop through an accessibility driver or pixels, and Board's UI is a web page where Playwright already has selectors, snapshots and screenshots, faster and reproducible. Neither README shows a Linux or CI path that would beat that.
- **Revisit OpenDive** only for tests outside the browser (the desktop app, native dialogs, Windows staging), after reading its `docs/latency.md` and `docs/linux.md` and running it against a Board window. Its dry-run and "allow once" safety model is the part worth borrowing for any agent that clicks on its own.
- For vision checks, keep the screenshot-per-assertion pattern already in `tests/browser/` and spend model time on judging, not on finding the button.

## Reproduce

```sh
uv run python -I scripts/bench_opendive_board.py --rounds 20 --json out.json
xvfb-run -a uv run python -I scripts/bench_opendive_board.py --headed
uv run pytest tests/test_bench_opendive_board.py tests/browser/test_board_action_latency.py
```

Set `BOARD_CHROMIUM` to a Chromium binary when Playwright's own download is not installed.
