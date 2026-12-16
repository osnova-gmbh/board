# T744 verification

Option A selected in decision kuugum5i. PR: https://github.com/osnova-gmbh/board/pull/700

## Code versus prompts

Only production browser code/styles changed; no files under `prompts/`, no agent instructions and no prompt-generation code changed. Design documents record the requested selection and evidence.

- `static/board.js:117`: “Parse source tokens before generating HTML: raw HTML is always text, never markup.” Inline formatting operates on source before HTML generation, with escaped output and allowlisted destinations. Repository destinations use the existing file discovery/reader; Windows links retain the open action and thread links retain `data-go`.
- `static/board.js:156`: “Block parsing is recursive for list items and quotes, and never accepts HTML.” Adds compact h3–h6, lists, quotes, rules, fences with language labels and aligned tables.
- `static/board.js:755`: summary output now calls `${mdb(m.summary)}`; reply summaries use `${mdb(rep.summary)}` at line 745. Screens calls `${mdb(s.lines.join("\n"))}` at line 1890. User text passes through block rendering while preserving attachments at line 1407.
- `static/board.css:703`: “Continuous editorial Markdown; palette variables follow light and html.dark.” Structural spacing, code/table scroll and bounded preview styling use theme variables. Phone thread-table column hiding is overridden for Markdown tables.

## Feature checks before synchronizing main

- `node --check static/board.js`: passed.
- `npm run lint`: passed.
- `python -I scripts/check_encoding.py`: passed.
- `python -m ruff check .`: passed.
- `python -m mypy` and `python -m mypy --platform win32`: passed, 114 source files each.
- `BOARD_POLICY=strict python -I tests/test_signals_telemetry_review_wave5b.py`: 9 passed.
- `python -m pytest tests --ignore=tests/browser -q -p no:cacheprovider -n 6 --dist loadfile`: 3825 passed, 4736 subtests passed; 2 existing skips and 6 expected failures. A sequential invocation was interrupted after 69 passes to use six workers. No new skips were added.
- Focused production-JS calls (`tests/test_markdown_rendering.py`) plus existing page logic (`tests/test_index_ui.py`): 172 passed. Coverage includes snake_case, nesting, continuation, XSS payloads, fences, tables and links.
- `BOARD_CHROMIUM=/usr/bin/chromium python -m pytest tests/browser/ -vs`: 22 passed. Focused Markdown browser checks passed again after the final Screen-button contrast selector adjustment.

The first full Python run found a legacy contrast test treating the final CSS color declarations as the light palette. It now explicitly reads the light root palette; live tests check computed light/dark foreground and background contrast (at least 4.5:1). No failing assertion was disabled.

## Live evidence

`tests/browser/test_markdown.py` starts the actual `server.py` with temporary disk-backed `BOARD_DATA`, performs HTTP loading, then exercises Chat, replies, summaries, full answers and Screens at 1440×1000 and 390×1000 in both themes. Real file discovery opens `board/web.py#L67` in the reader, and a real thread link selects its thread. Assertions check nested lists, visible table columns and computed alignment, actual code overflow, bounded card previews, page overflow, and absence of injected elements/script execution and page errors.

The environment denied the Playwright browser download domain (HTTP 403). Tests used installed `/usr/bin/chromium` and `/usr/bin/ffmpeg`; local Playwright cache entry points were connected to those binaries. CI uses the normal Playwright installation.

Recorded screenshots: `live/markdown-chat-*`, `live/markdown-screens-*`, `live/markdown-table-*` (False = light, True = dark). Full interaction recordings: [desktop](live/desktop.webm), [phone](live/phone.webm). Sampled video frames: [contact sheet](live/video-frames.png).

Visual review: inspected captures for each view/theme/width and sampled both recordings. Compact hierarchy, nested markers, escaped HTML text, quote borders and code/table scrolling are legible. Preview clipping is deliberate; opening full answer exposes all content. Review found phone column hiding and low-contrast inherited dark surfaces/primary buttons; these were corrected and affected live flows rerun. No layout redesign, extra product controls or theme toggle was added.

Queue/restart/dispatch changes are outside this renderer task. Existing browser regression contracts cover settings restart persistence and thread flows; no production queue was mutated.

Recorded production source SHA256 before synchronizing main:

- board.js: `53824d6ec26267f26a580b62e55597be6740ba9f0d3c3c52e0b97dace22dedb5`
- board.css: `f333fef7b4048d1bdb4845520745b68bd7829b811162df878084d4ea57ea7e55`

Final head status is recorded by the PR's GitHub checks; landing is requested only after those checks finish successfully.

## Main synchronization

Merged `786ecf54fc20f330a3d2dd14cc0e927f30017f27` into the feature branch after main changed overlapping browser assets. Git merged cleanly; Markdown source references above remain valid. Syntax, ESLint, encoding and Ruff passed immediately after the merge; full local suites and CI were rerun on the combined tree. Final counts and head-pinned status are reported in PR #700 and the thread's closing report.

One preceding CI run timed out in `test_status_and_routing.Parked.test_a_later_finished_answer_can_be_accepted` while waiting for backend decision state, before asserting any Markdown behavior. It had passed in the full local run and the preceding CI run. The whole routing test module was rerun for diagnosis; no backend assertion was disabled or changed by this task.

Post-synchronization local results: **3846 passed**, 4736 subtests passed (2 existing skips, 6 expected failures); **24 browser tests passed**; mypy Linux/Windows passed on 116 source files. The preceding CI routing timeout did not recur.

CI then exposed an existing browser-test persistence race in `test_paid_cap_http_dispatch_persists_without_launch[per_day]`: the test read the old queued SQLite snapshot immediately after a successful HTTP response. `board/store.py:354` coalesces persistence when background saving is enabled. The test now polls the real database for up to five seconds before making its unchanged failed-state/cap-reason/no-process assertions. No backend behavior or assertion was weakened.
