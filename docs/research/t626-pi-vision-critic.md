# T626: Can Pi act as a Vision Critic for Playwright PNG and WebM artifacts?

Research only. Pi `1.6.1` (`@earendil-works/pi-coding-agent`, the user's version) was installed in `/tmp`, outside the repo.
No `OPENROUTER_API_KEY` exists in the cloud VM, so the cloud runs called no real OpenRouter model. The wire behavior was
captured there against a local OpenAI-compatible mock server, registered through `models.json` with one model declaring
`input: ["text","image"]` and one declaring `input: ["text"]`. What Pi sends is decided before the provider is reached,
so the findings carry over. What the mock cannot show is how well a real model reads the image; a later live probe on the user's PC covers that (see Live probe).

## Verdict

- **PNG: yes.** Pi's built-in `read` tool and `@file.png` send PNG as a real image block when the model's `input` includes `image`. No plugin is needed.
- **WebM: no, not natively.** `read t.webm` returned 28 KB of raw binary decoded as text, so the model never sees frames. Board must extract frames with `ffmpeg` into PNGs, which Pi then reads.
- **Text-only model (for example `deepseek-v4-flash`): the image is silently dropped.** Pi substitutes a text note and the run still succeeds, so a text-only model would review a screenshot it never saw. Board must check the model's image capability itself and pick a vision model.
- **Correction:** `deepseek/deepseek-v4.1-flash` reads images. The earlier claim that it is text-only came from the task's premise and was wrong (see Live probe).

## Live probe (real OpenRouter models, from the probe summary)

Run on the user's PC (thread T1317) with Pi 1.6.1 and the OpenRouter key. The cloud VM had no key and cannot reach `openrouter.ai`.
These results are quoted from the T1317 probe summary, not re-derived from its raw files (r1–r5, a1–a4, c1). Thread T1317 holds the raw files; they are not copied into this report.
Commands: `pi -p --no-session --no-extensions --no-context-files --no-skills --tools read --model openrouter/<slug> "Read shot.png …"`, and the `@shot.png` / `@clip.webm --no-tools` variants.

| Case | Result |
|---|---|
| PNG (red, text "ZEBRA-913"), `gemini-3-flash-preview` | read correctly |
| PNG, `deepseek-v4.1-flash` | read correctly: it is not text-only |
| WebM | never seen by any model |
| PNG, `deepseek-v4-flash` (text-only) | the model says it cannot see the image; Pi gives no warning |

The `images` column of `pi --list-models openrouter` matched these results.

## Evidence (mock server, request bodies captured)

| Case | Request sent to the model |
|---|---|
| `pi -p @shot.png "describe"`, vision model | `image_url` block with a `data:image/png;base64,...` URL |
| `read shot.png` tool call, vision model | tool result `Read image file [image/png]`, then a user message "Attached image(s) from tool result:" with an `image_url` data URL |
| `@shot.png`, text-only model | `(image omitted: model does not support images)`, no image |
| `read shot.png`, text-only model | tool result `Read image file [image/png]\n(tool image omitted: model does not support images)` |
| `read t.webm`, vision model | raw bytes as text (28,409 chars of `\x1aE...webm...`), no image block |

Mechanism, from `dist/core/tools/read.js`: images are detected for jpg, png, gif and webp. They are resized
(`images.autoResize`, default on) and attached as image content. If `model.input` lacks `image`, a note replaces the image.
The `images.blockImages` setting exists and defaults to false.

`ffmpeg` keyframe grid, tested here and loadable by `read` as a PNG:
`ffmpeg -y -i t.webm -vf "fps=1,scale=160:-1,tile=3x1" -frames:v 1 grid.png`

## Detecting vision support (for Board)

- The model catalog has an `images` column: `pi --list-models <search>` prints it. The RPC command `get_available_models` exposes the same data, and `get_state` shows the current model. Board already drives Pi over `--mode rpc` (`board/engines/pi.py`).
- Local `models.json` entries need an explicit `input: ["text","image"]`. Without it Pi assumes text only.
- `--list-models openrouter` returned nothing offline in the cloud VM. On the user's PC with the key set, the catalog `images` column matched the live probe (from the probe summary).
- Suggested rule: before a UI review, resolve the model through `get_available_models`. If `images` is false, switch to a configured vision slug. Keep that slug in a Board setting (for example `pi_vision_model`) and never fall through to a silent text-only review. Any Gemini, Claude or GPT slug from OpenRouter qualifies once the catalog shows `images: yes`.
- `PI_READ_TOOLS` in `board/engines/oneshot.py` is `read,grep,find,ls` (no shell, no edits), so Board's Pi runs are already read-only and include `read`. `--tools read` is the narrower set used in the tests here; either keeps the critic read-only.

## Plugin ecosystem (npm, `pi-package` keyword; metadata read, not run)

| Package | Purpose | Assessment |
|---|---|---|
| `@getpipher/vision` 0.5.3 (github.com/getpipher/vision, MIT) | Delegates image analysis to a vision model only when the primary model is text-only; passes images straight through otherwise | Closest to the text-only-model problem. One `fetch` call, last updated 2026-09. Its delegation endpoint and keys need review before use |
| `pi-vision-handoff` 0.10.17 (github.com/monotykamary/pi-vision-handoff, MIT) | A vision model describes the image, then the text goes to a non-vision model. Uses an interactive picker | The picker makes it awkward for headless Board runs. Updated 2026-12-12 |
| `@nicknisi/pi-video` 0.2.2 (github.com/nicknisi/pi-extensions, MIT) | `contact_sheet` and `audio_waveform` tools built on `ffmpeg`. PNGs up to 1.2 MB are returned inline as images | Best fit for WebM: a contact sheet is the keyframe grid. It also bundles ElevenLabs tools, which add network and API-key surface. Updated 2026-12-14 |
| `pi-web-access` 0.49.0 (github.com/nicobailon/pi-web-access, MIT) | Web search plus YouTube and local video analysis | About 5.4 MB, heavy dependencies, 100+ `execFile` calls, broad network access. Too large for a critic |
| `pi-mcp-adapter` 7.0.1 (github.com/nicobailon/pi-mcp-adapter, MIT) | MCP bridge | Only worth it if a Playwright MCP is wanted. Not needed for file inspection |
| `@artale/pi-watch` 1.0.1 (gitlab.com/artale93/pi-watch, MIT) | `/watch`: yt-dlp, `ffmpeg`, transcription | Aimed at URLs, a skill rather than a tool, last updated 2026-05. Skip |
| `pi-agent-browser-native` 0.9.90 | Drives a browser | Not relevant: Board already produces the artifacts with Playwright |

Security and maintenance: no package here was installed or run, so the fit of `@nicknisi/pi-video`'s `contact_sheet` for WebM is untested; it is judged from package metadata only. The `ffmpeg` grid above was tested without any plugin. Pi extensions run with full user privileges,
because Pi has no sandbox and Board's own gate is the only check (`pi_gate.ts`). A third-party extension is therefore
arbitrary code. If one is adopted, pin the exact version, read its source first, and load it with `-e <path>`
alongside `--no-extensions`, the same way Board loads `pi_gate.ts`. The recommended path below needs no plugin.

## Verified by the live probe

The cloud VM has no `OPENROUTER_API_KEY`, so the mock-server section above verifies only Pi's request construction. The live probe above closes the two gaps that remained:

- The `images` flags of the OpenRouter catalog: verified, they matched the observed behavior.
- That a real vision model reads the pixels of a PNG Pi sends: verified on `gemini-3-flash-preview` and `deepseek-v4.1-flash`.

## Recommended follow-ups

0. **Live smoke test: done** (see Live probe). Re-run it only when the model set changes.
   Command used: `pi -p --no-session --no-extensions --no-context-files --no-skills --tools read --model openrouter/<slug> "Read shot.png …"`.
1. **Implement without plugins (smallest, safest).** Board extracts frames from each `.webm` with `ffmpeg`, using a fixed fps cap and a tile grid. It then runs `pi -p --no-session --no-extensions --tools read --model <vision-slug>` with the PNGs and grids passed as `@file` or `read` targets. `ffmpeg` must be on PATH. Cap the frame count so the grid stays legible.
2. **Add a `pi_vision_model` setting and a capability check** (`get_available_models` or `--list-models`) that refuses or substitutes when the model has no image support. Surface "model cannot see images" as an error, since Pi itself stays silent.
3. **Live smoke test: done** (see Live probe). Only Gemini and `deepseek-v4.1-flash` were probed as vision models; a Claude and a GPT slug were not (not in the probe summary).
4. **Only if more is wanted**, pilot `@nicknisi/pi-video`'s `contact_sheet` after a source review. Skip the other plugins.
   WebM contact-sheet run for the implementation thread, after the source review and with the version pinned: `pi -e <path-to-reviewed-pi-video> --no-extensions -p --no-session --tools read,contact_sheet --model openrouter/<vision-slug> "Use contact_sheet on clip.webm, then describe what happens across the frames"`. The tool's argument names are not confirmed (the package was not run), so check them in its source first. Compare the result with the plain `ffmpeg` grid from the Evidence section and keep the plugin only if it is clearly better.
5. **Windows:** the grid step needs `ffmpeg` on the PC. Check availability in `Pi.missing()`-style fashion.
