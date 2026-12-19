# T626: Can Pi act as a Vision Critic for Playwright PNG and WebM artifacts?

Research only. Pi `1.6.1` (`@earendil-works/pi-coding-agent`, the user's version) was installed in `/tmp`, outside the repo.
No `OPENROUTER_API_KEY` exists in the cloud VM, so no real OpenRouter model was called. The wire behavior was instead
captured against a local OpenAI-compatible mock server, registered through `models.json` with one model declaring
`input: ["text","image"]` and one declaring `input: ["text"]`. What Pi sends is decided before the provider is reached,
so the findings carry over. What the mock cannot show is how well a real model reads the image.

## Verdict

- **PNG: yes.** Pi's built-in `read` tool and `@file.png` send PNG as a real image block when the model's `input` includes `image`. No plugin is needed.
- **WebM: no, not natively.** `read t.webm` returned 28 KB of raw binary decoded as text, so the model never sees frames. Board must extract frames with `ffmpeg` into PNGs, which Pi then reads.
- **Text-only model (`deepseek/deepseek-v4.1-flash`): the image is silently dropped.** Pi substitutes a text note and the run still succeeds, so a text-only model would review a screenshot it never saw. Board must check the model's image capability itself and pick a vision model.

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
- `--list-models openrouter` returned nothing offline, so the OpenRouter catalog's `images` flags are unverified here. Run it on the user's PC with the key set.
- Suggested rule: before a UI review, resolve the model through `get_available_models`. If `images` is false, switch to a configured vision slug. Keep that slug in a Board setting (for example `pi_vision_model`) and never fall through to a silent text-only review. Any Gemini, Claude or GPT slug from OpenRouter qualifies once the catalog shows `images: yes`.
- `--tools read` already fits `PI_READ_TOOLS` and keeps the critic read-only.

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

Security and maintenance: no package here was installed or run. Pi extensions run with full user privileges,
because Pi has no sandbox and Board's own gate is the only check (`pi_gate.ts`). A third-party extension is therefore
arbitrary code. If one is adopted, pin the exact version, read its source first, and load it with `-e <path>`
alongside `--no-extensions`, the same way Board loads `pi_gate.ts`. The recommended path below needs no plugin.

## Out of scope for this research

This thread is research plus a recommendation. The cloud VM has no `OPENROUTER_API_KEY`, so a live test is not part of this goal. It is the recommended first step of the implementation thread (follow-up 0 below). Not tested live:

- The `images` flags of the OpenRouter catalog (`--list-models openrouter` returned nothing offline).
- That a real vision model actually reads the pixels of a PNG Pi sends.

Only Pi's request construction was verified, against a local mock server.

## Recommended follow-ups

0. **First step of the implementation thread** (not this one; needs an OpenRouter key): run a live smoke test.
   `OPENROUTER_API_KEY=... pi --list-models openrouter | grep -iE "gemini|claude|gpt"` to read the `images` column, then
   `pi -p --no-session --no-extensions --tools read --model openrouter/<vision-slug> "Read shot.png and name the dominant color and any text in it"`
   on a screenshot of known content (for example solid red with a printed word). Repeat with `openrouter/deepseek/deepseek-v4.1-flash` to confirm the text-only case drops the image.
1. **Implement without plugins (smallest, safest).** Board extracts frames from each `.webm` with `ffmpeg`, using a fixed fps cap and a tile grid. It then runs `pi -p --no-session --no-extensions --tools read --model <vision-slug>` with the PNGs and grids passed as `@file` or `read` targets. `ffmpeg` must be on PATH. Cap the frame count so the grid stays legible.
2. **Add a `pi_vision_model` setting and a capability check** (`get_available_models` or `--list-models`) that refuses or substitutes when the model has no image support. Surface "model cannot see images" as an error, since Pi itself stays silent.
3. **Run a live smoke test with the OpenRouter key**, using one Gemini, one Claude and one GPT slug. Confirm the catalog `images` flags and have the model read a known screenshot (for example colored text) to confirm it actually sees the pixels.
4. **Only if more is wanted**, pilot `@nicknisi/pi-video`'s `contact_sheet` after a source review. Skip the other plugins.
5. **Windows:** the grid step needs `ffmpeg` on the PC. Check availability in `Pi.missing()`-style fashion.
