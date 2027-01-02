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
