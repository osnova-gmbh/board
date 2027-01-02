# Settings navigation on staging ad3b1abd

Median milliseconds from ten successful opens each, two warmups each, alternating order.
Raw rows follow in execution order. Total is measured per trial.

| Path | Capture | Decision | Dispatch | Settle | Total |
|---|---:|---:|---:|---:|---:|
| OpenDive |161.81|23.44|41.01|136.74|364.66|
| Playwright |69.35|20.84|45.91|93.97|247.12|

OpenDive took 48% longer overall. Its full desktop PNG over MCP includes browser chrome,
while Playwright captures the page. Both use a DOM box lookup and window geometry read
as the deterministic decision. Dispatch ends at acknowledgement and can overlap rendering.
Settle ends on Settings visibility, including polling, without waiting for network idle.
Startup, reset and planning by a model are excluded. This measures the real app/cua.js
client with direct legacy MCP, without the voice UI or public approval launcher.
Neither hosted agent was timed. Their model and transport costs cannot be inferred here.

## Repeat from repository root

Use a disposable Linux environment with Node 24, Chromium 156, Xvfb and no other
windows. Desktop clicks are global. Use a fresh temporary directory for the checkout
and SDK. The first archive is verified before extraction and suffices for desktop
even if the separate browser archive fails.

```sh
uv sync
uv pip install playwright
git clone https://github.com/elreco/opendive /tmp/dive
git -C /tmp/dive checkout 1439c59be27220ac9d0d6a86d9d2909e4b1c5de4
npm install --prefix /tmp @modelcontextprotocol/sdk@1.32.3
node /tmp/dive/scripts/cua-package.js
Xvfb :77 -screen 0 1280x800x24 -nolisten tcp &
DISPLAY=:77 .venv/bin/python scripts/opendive_bench.py
```

The recorded run used system Python 3.12 with Playwright for the harness and
the project environment for server.py. Use scale one, borderless X11 and a
single display. A viewport-only click missed in setup. Browser chrome added
87 px vertically. The harness requires a hidden-to-visible transition each time.

## Board invocation boundary

On explicit Djinn opt-in, have a local worker own one stdio child per approved
window and serialize observations and actions. Bind the verified foreground window
before each action and invalidate observations on focus change. Stop on refusal
or timeout and reobserve after an uncertain delivery. Keep images out of logs.
The benchmark's isolated global click needs window enforcement before production use.

PR 16 in the plugin repository exposes screenshot, ui_tree, click, type_text and
scroll through a window allowlist and dry run. Insert a stdio adapter there.
Initialize MCP and list tools before enabling the mode. Translate screenshot to
get_desktop_state image content and click to validated screen coordinates only
inside an isolated display. Require a scoped tree and input mapping for the other
tools. Preserve per-action approvals when using the public launcher. The existing
verify_board_opendive_e2e.py covers direct driver framing. The requested independent
computer-use package was unavailable, so its schema and plugin interoperability
remain unverified. No production mode is enabled by this experiment.

```text
path capture decision dispatch settle total
dive 282.08 29.93 46.31 144.44 502.75
pw 60.52 23.94 46.34 108.82 239.62
pw 78.76 38.1 39.72 91.0 247.58
dive 158.89 24.02 40.41 246.65 469.97
dive 154.29 20.33 41.4 134.55 350.56
pw 65.96 20.54 38.36 81.4 206.27
pw 75.37 26.37 49.35 99.38 250.46
dive 200.2 32.27 40.58 195.53 468.57
dive 200.61 17.28 41.03 114.49 373.41
pw 72.75 147.25 39.48 88.46 347.93
pw 75.68 21.14 52.9 96.94 246.65
dive 191.07 31.12 59.55 197.86 479.59
dive 162.13 22.85 41.57 124.12 350.68
pw 55.12 18.01 36.44 83.8 193.36
pw 60.32 19.44 45.47 81.14 206.38
dive 159.2 17.36 40.42 138.93 355.91
dive 161.48 21.36 39.85 125.47 348.16
pw 59.37 20.28 50.66 139.58 269.89
pw 85.55 20.54 54.86 146.59 307.54
dive 151.52 27.23 40.99 117.58 337.32
 ```

## Before translation: launcher discovery

Checked out osnova-gmbh/fatt#16 at db6a94d3c30f370728980f5e7a000fc5d70a3eee.
Cargo install --path crates/fatt-plugin found no binaries or examples. The
locked library build succeeded with Rust 1.101.0. In a disposable checkout,
adapt tests/host_e2e.rs in that crate to replace the mock child with Node
running bin/opendive.cjs mcp from the pinned checkout above. Pass DISPLAY,
HOME and PATH to the child. Keep McpComputerUse, allow only Notes, disable
dry run and print the registered tools before calling click("Notes", 10, 20).
The temporary probe used inherited stderr for diagnostics and recorded stdio
with tee. Only registration and a refused call were exercised on this display.

After npm ci, the Electron installer failed with fetch failed. Downloaded
Electron 45.8.2 for Linux x64 separately and verified its SHA-256 against the
locked package checksums. On Xvfb the real stdio exchange returned OpenDive
1.11.6 for initialize (ID 1, protocol 2025-06-18), followed by
notifications/initialized and tools/list (ID 2). The server advertised
desktop_observe, desktop_act, session_status, stop and resume. The bridge
registered zero matching tools and returned UnknownTool("click") locally.
No tools/call crossed stdio. The original pairing delivered no click.
A separate direct legacy driver registration attempt returned Crashed("computer")
with child stderr suppressed. The reason remains undetermined.

The public path needs an adapter that binds an approved desktop_observe ID
to a single reviewed desktop_act and checks the target before dispatch.
The driver timings above cannot establish this path's performance.

Exact-name lookup for cogit-tool-computer-use returned HTTP 404 from npm,
PyPI, the Cargo sparse index and the organization repository endpoint.
The crates.io API returned 403. Repository search found no exact match.
Accessible code search returned only the bridge documentation, source comment
and mock test. Recursive tree searches for computer-use or computer_use in
cogit-core, cogit-core-legacy, cogit-runtime and cogit-cli yielded no matching
path. No installable artifact was identified. A private distribution may exist.

Published Claude and Codex computer-use latency figures were not measured
here. This run had no authenticated model benchmark session for either.

## Live fatt bridge with the Board adapter

Median elapsed milliseconds for the same Settings transition, two warmups
then ten verified opens per path. All twenty measured opens succeeded.
Each total comes from the original timestamps. The adapter added a second
stdio connection. The desktop path took 200.165 ms longer at the median.

| Path | Capture | Decision | Dispatch | Settle | Total |
|---|---:|---:|---:|---:|---:|
| fatt → OpenDive (sandbox) |216.545|19.54|58.825|107.91|397.705|
| Playwright (same run) |58.28|17.13|37.57|80.025|197.54|
| Claude computer use | unmeasured | unmeasured | unmeasured | unmeasured | unmeasured |
| Codex computer use | unmeasured | unmeasured | unmeasured | unmeasured | unmeasured |

The Rust example calls the unchanged fatt ComputerUse API. The Board stdio
adapter translates screenshot to desktop_observe and click to desktop_act.
The launcher's tools/list schema requires an observation UUID and a step
with action click and integer x and y from 0 to 1000. The adapter consumes
the ID before dispatch, checks kiosk bounds, and scales each screen axis.
OpenDive enforces the 30-second lifetime. The client receives an acknowledgement
after the adapter verifies image delivery. The DOM supplies the decision.

This run used headed Chromium inside a single-use virtual display on a
headless Linux worker. The sandbox starts the pinned app/mcp-server.js
over stdio and supplies its desktop callbacks using app/cua.js and the real
Linux driver. Capture includes conversion from PNG to JPEG and MCP transport.
The server validated each observation and step. The driver sent global input
and Playwright verified the hidden-to-visible transition. No human review
time is included. The packaged launcher with manual approvals remains untested
for clicks. Its review mode requires a person at the display. Never use the
sandbox on a shared desktop. A title check cannot secure desktop focus.

### Repeat with the pinned checkout and driver above

Requires Node 24, ImageMagick convert, xwininfo, xauth, Xvfb, Rust and Cargo.
Use a fresh checkout for the example. Install the pinned project's npm
dependencies before staging the driver. Run from the Board root.

```sh
npm ci --prefix /tmp/dive
git clone https://github.com/osnova-gmbh/fatt /tmp/fatt-clean
git -C /tmp/fatt-clean checkout db6a94d3c30f370728980f5e7a000fc5d70a3eee
mkdir -p /tmp/fatt-clean/crates/fatt-plugin/examples
cp scripts/fatt_opendive.rs /tmp/fatt-clean/crates/fatt-plugin/examples/board.rs
cargo build --locked --manifest-path /tmp/fatt-clean/Cargo.toml -p fatt-plugin --example board
xvfb-run -a -s '-screen 0 1280x800x24 -nolisten tcp' env \
  OPENDIVE_MODE=sandbox OPENDIVE_ROOT=/tmp/dive \
  FATT_BOARD=/tmp/fatt-clean/target/debug/examples/board \
  .venv/bin/python scripts/opendive_bench.py
```

Raw milliseconds in capture, decision, dispatch, settle, total order.

```text
fatt 198.65 16.29 59.6 127.16 401.7
pw 60.52 12.4 45.33 50.11 168.37
pw 54.72 13.05 40.47 79.24 187.48
fatt 202.64 19.13 50.27 107.68 379.73
fatt 210.82 19.95 60.58 102.36 393.71
pw 57.44 17.19 38.11 77.54 190.28
pw 57.62 17.43 48.3 89.19 212.55
fatt 200.4 15.17 54.07 84.8 354.44
fatt 244.34 21.17 60.47 213.35 539.32
pw 61.38 17.07 40.41 76.79 195.66
pw 60.77 19.46 35.85 56.28 172.36
fatt 199.55 21.12 58.84 108.14 387.65
fatt 222.27 11.35 58.81 86.73 379.16
pw 57.17 15.6 33.22 96.52 202.52
pw 60.55 13.77 36.12 160.95 271.38
fatt 242.27 21.16 61.76 89.61 414.79
fatt 225.91 20.29 58.43 114.7 419.32
pw 54.28 19.41 37.03 140.71 251.43
pw 58.94 25.68 33.99 80.81 199.42
fatt 261.75 14.06 52.11 176.14 504.07
```

### Package discovery follow-up

The cloud machine had no /home/board/work directory and the organization
workspace contained only Board. The exact name cogit-tool-computer-use was
absent from plugins, board-skills, board-settings.example.json, package.json,
package-lock.json, pyproject.toml and uv.lock. The repository-wide matches
were a previous report and a verification script. pip index versions returned
no matching distribution and npm view returned E404. gh repo list for the
organization (limit 500) found no matching repository. gh search code scoped
to the organization returned only fatt's README, source comment and mock.
There was no package to install in the searched sources. Its stdio behavior
remains unverifiable.
