# Djinn mode in board.app

## Settings navigation evidence

[PR 1712](https://github.com/osnova-gmbh/board/pull/1712) used branch
`feature/c1d955d3fc6327bf826f4e7fc1326637`. Its six commits added a Python
harness, JS client, geometry test and report. The clean work checkout at
ff9018be had none of these. This independent run uses its scripts verbatim.

Median milliseconds across ten successful opens each after two warmups per
path, alternating order. Recalculating the original total column gives
364.660 and 247.115 ms (247.12 rounded). The rerun on d2b73d1f follows.

| Input | Capture | Decision | Dispatch | Settle | Total |
|---|---:|---:|---:|---:|---:|
| OpenDive |229.375|35.525|47.975|203.940|515.605|
| Playwright |79.885|33.365|61.860|125.945|294.835|

The desktop path took 75% longer here. Capture includes full desktop image
transfer through MCP versus a page screenshot. Decision reads DOM geometry
and window offsets at scale one. Dispatch ends on acknowledgement and may
overlap rendering. Settle includes polling until #who becomes visible after
a hidden reset. Each total spans all four operations. Component medians
need not sum to the median total. Startup and reset are outside the clock.

### Claude and Codex comparison

Neither agent ran a model turn here. For either agent using this same
desktop worker, compare a single successful step by adding its measured
image upload, queue, inference and tool routing time to the desktop trial
after removing that trial's DOM decision. For example, a hypothetical
1,000 ms combined decision and transport budget gives an estimated
1,481.29 ms using the median of total minus decision (see rows below).
This sensitivity calculation applies equally to both agents. Their native
capture, scaling, retries and action batching can differ. To rank them,
record each client version and model, time from capture request through
the same visibility assertion, correlate tool timestamps with each model
response and report retries and misses alongside successful trials.

### Repeat

Use an empty disposable environment with Chromium 156, Xvfb, Node, uv and
the project dependencies. The driver controls the entire display. Use
a fresh temporary directory as /tmp in the sandbox. The benchmark opens
a temporary Board data directory. This run used Python 3.11 and the
verified Linux desktop driver 0.87.0.

```sh
uv sync
git fetch origin pull/1712/head
git archive eeb6cec030caad3fa31e016de4deb01860f6d6ac scripts/opendive_bench.py scripts/opendive_bench.cjs | tar -x -C /tmp
git clone https://github.com/elreco/opendive /tmp/dive
git -C /tmp/dive checkout 1439c59be27220ac9d0d6a86d9d2909e4b1c5de4
npm install --prefix /tmp @modelcontextprotocol/sdk@1.32.3
node /tmp/dive/scripts/cua-package.js
Xvfb :77 -screen 0 1280x800x24 -nolisten tcp &
display_pid=$!
trap 'kill "$display_pid"' EXIT
DISPLAY=:77 .venv/bin/python /tmp/scripts/opendive_bench.py
```

## Proposed invocation and trust boundary

On explicit Djinn selection, board.app sends a scoped task to a local
worker over authenticated IPC. The worker owns a disposable display,
one approved Board window, and one stdio child per session. Release the
store lock before launching it. Serialize capture, model decision, action
and verification. Keep screenshots in memory and record only durations,
tool names and outcomes. On cancel close stdin, reap the child and discard
the display. On timeout after dispatch observe again before retrying.

[Plugin PR 16](https://github.com/osnova-gmbh/fatt/pull/16) names
`cogit-tool-computer-use`. At merge 68a18f3a, register a pinned executable
with capability `mcp_computer_use` via the plugin host. Start with an empty
window allowlist and dry run. The ComputerUse wrapper checks exact window
names before dispatch. The host sends initialize (2025-06-18), checks
negotiation, sends notifications/initialized and pages through tools/list.
Reserve stdout for newline-delimited JSON-RPC. Require the needed tools
before enabling actions and treat isError as failure.

For an OpenDive backend insert a stdio translator behind this wrapper.
Map screenshot({window}) to get_desktop_state and normalize the image to
the host's supported result format. Map click({window,x,y}) to desktop
click only after checking focus, current bounds, scale and screenshot
generation. Translate window-relative coordinates using the observed
origin. Reject stale or out-of-bounds requests. Desktop capture requires
isolation even with the wrapper's window check. Omit ui_tree, type_text
and scroll until their schemas and semantics are verified.

The live run exercised OpenDive app/cua.js over MCP directly. The plugin
README, host and typed wrapper were accessible. The organization lookup
for cogit-tool-computer-use returned HTTP 404 and the executable was absent
from PATH. To qualify the actual package, launch its approved manifest
through the host, verify discovery, refuse an unlisted window, capture
the approved window, confirm dry-run click leaves Settings hidden, then
enable one click and assert Settings visible and a successful latency
record. Repeat through the translator before enabling Djinn in production.

## Rerun rows in milliseconds

```text
path capture decision dispatch settle total
dive 283.91 44.2 59.12 219.21 606.44
pw 82.64 32.58 67.25 116.97 299.44
pw 107.34 19.49 72.6 104.3 303.72
dive 172.15 25.25 46.44 163.34 407.18
dive 178.12 28.48 40.65 145.93 393.18
pw 71.63 25.92 38.79 119.99 256.33
pw 82.51 37.94 30.63 76.43 227.5
dive 219.96 31.07 43.49 93.19 387.71
dive 227.89 28.65 46.01 188.92 491.46
pw 61.97 33.52 48.64 133.71 277.84
pw 77.26 33.21 56.47 131.9 298.85
dive 230.86 71.16 55.47 221.58 579.08
dive 198.55 29.89 47.94 138.78 415.17
pw 68.41 27.57 45.39 149.45 290.82
pw 61.24 34.56 79.9 107.71 283.42
dive 232.81 39.98 48.01 218.96 539.75
dive 462.56 78.89 54.05 561.14 1156.64
pw 118.57 37.77 153.18 148.2 457.73
pw 101.21 62.33 161.33 243.54 568.41
dive 308.54 50.95 62.76 269.1 691.34
```
