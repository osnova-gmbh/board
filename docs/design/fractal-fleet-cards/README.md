# Fractal Fleet Cards — UI Prototype (`fractal-fleet-cards`)

**Status:** Sketch-first design prototype (`[HOLD POST-#1456]`). **No production UI files (`static/`, `index.html`, `server.py`, `board/`) were edited.** Waiting for owner option selection before any production implementation.

## Owner Revisions Applied

All three options incorporate every revision from the initial v1 review:

1. **Minimal copy:** Removed streaming thread IDs/descriptions at fleet level (`T218`, task prose) and dropped the redundant `"healthy"` text label — the green `#2f4f3e` status indicator communicates ok status on its own.
2. **Strict Board warm editorial palette only:** Every SVG and the HTML prototype use exclusively `#faf9f5` (bg), `#f3f1ea` (surfaces), `#181a18` (ink), `#2f4f3e` (accent/ok green), `#b5692c` (warn amber), and `#b3402f` (err rust), plus warm alpha/tints derived strictly from those six hexes. Cool/slate grays are eliminated.
3. **No top summary pill bar:** Removed the top telemetry and autoscale summary pills from the fleet header; the workspace opens directly on the `fleet` editorial heading and live heartbeat timestamp.
4. **Left-to-right fractal tree flow:** Largest root/focus boards (`4×`) anchor the left edge of the fleet canvas and scale down modularly by powers of two (`2×` active/alert → `1×` quiet/lifecycle leaves) toward the right.
5. **Calm left Supervisor panel + muted ORCH side-drawer:** Keeps the calm human feed on the left (`342px` desktop) while collapsing high-frequency orchestrator chatter (`base-orch`, `batch-release`, `exp-bench`) into an on-demand toggleable side-drawer so it never floods the human feed.

## Artifacts

- **Side-by-side comparison:** [comparison.svg](comparison.svg)
- **Interactive offline prototype (Options A / B / C × `1440px` / `390px` viewport switcher, zero network calls):** [prototype.html](prototype.html)
- **Option A wireframes:** [option-a-1440.svg](option-a-1440.svg) · [option-a-390.svg](option-a-390.svg)
- **Option B wireframes:** [option-b-1440.svg](option-b-1440.svg) · [option-b-390.svg](option-b-390.svg)
- **Option C wireframes:** [option-c-1440.svg](option-c-1440.svg) · [option-c-390.svg](option-c-390.svg)

## Three Structurally Distinct Options

| Dimension | Option A (Recommended) — Stepped Fractal Cascade | Option B — Explicit Branching Tree Lanes | Option C — Recursive Binary Mosaic |
|---|---|---|---|
| **Desktop (`1440px`) geometry** | Three strict L→R modular bands (`4×` left \| `2×` middle \| `1×` right) packing 24/24 grid units with zero gaps | Two horizontal subtree trays (`local & prod`, `staging & cloud`) with orthogonal SVG connectors (`4× → 2× → 1×`) | True spatial halving: `4×` occupies left 50%, `2×` occupies upper-right 25%, `1×` micro-grid occupies lower-right 25% |
| **Board inspection mechanic** | Quiet docked single-band inspector bar along the bottom of the fleet canvas | Right slide-over inspector drawer (`224px`, collapsible) with full key-value detail | Pinned focus card at the top of the left Supervisor panel (zero overlay or mosaic shift) |
| **Phone (`390px`) adaptation** | Top segmented switcher (`fleet` \| `supervisor (1)` \| `orch (3)`) + `4× → 2× → 2-up 1×` + bottom detail sheet | Collapsible Supervisor alert banner at top with inline `Approve` + indented vertical tree stems below | Sticky bottom dock (`fleet` \| `supervisor (1)` \| `orch (3)`) + `4× → 2× → 3-up 1×` + bottom detail sheet |
| **Strengths** | Fastest horizontal L→R scan; zero wasted space; alerts pop at top of `2×` without displacing `4×` roots; cleanest phone ergonomics | Strongest explicit parent-child subtree model; deep inspector without vertical height cost | Generous canvas area for `4×` flagship sparklines; selecting any node never shifts or covers tiles |
| **Trade-offs** | Parent-child subtree links are implicit rather than drawn | Cards compress horizontally on `1440px` while the right drawer is open; requires explicit subtree assignment | Pinned focus card trims Supervisor scroll space on desktop; 3-up `1×` leaves on `390px` are tighter tap targets |

**Recommendation: Option A.** It gives the cleanest left-to-right power-of-2 scan at `1440px`, keeps every tile generously legible while inspecting a board in the docked bottom strip, and collapses cleanly to a `4× → 2× → 2-up 1×` phone layout without squeezing the Supervisor feed.

## Modular Tile Sizing Rules (`4×` vs `2×` vs `1×`)

Every board maps deterministically to one of three power-of-2 area tiers so tile size communicates priority without reading text:

| Tier | Grid Span (Desktop) | Area | Promotion Rule (any match promotes) | Visual Payload Shown | Phone (`390px`) Collapse |
|---|---|---|---|---|---|
| **`4×` Root & Focus** | `2×2` (left anchor) | 4 units | 1. Designated root host (`tier=root`, e.g. `main-local`)<br>2. Pending human decision (`needs_you > 0`)<br>3. Sustained flagship load (`open_runs >= 8` **or** `load_per_core >= 0.70`)<br>*(Capped at max 2 simultaneous `4×` roots; tie-break: `needs_you` → `tier=root` → highest `open_runs`)* | Status dot, name, role tag, `runs/cap` or `needs you` badge, 1h load sparkline, run dot-matrix, radial load ring, short pin or action cue | Full width (`2/2` cols), compact vertical height |
| **`2×` Active & Alert** | `2×1` wide or `1×2` tall (middle tier) | 2 units | 1. **Unhealthy / offline promotion:** any `state == "unhealthy"` board promotes immediately to top of `2×` so failures pop without displacing `4×` roots<br>2. Active worker (`3 <= open_runs <= 7` **or** `0.30 <= load_per_core < 0.70`)<br>3. Active A/B experiment runner (`role=bench`, `1×2` tall with arm bars) | Status dot, name, `runs/cap · load%` or `down Nm` alert pill, compact sparkline, dot-matrix, role tag, 7-char pin | Full width (`2/2` cols), single-band compact height |
| **`1×` Quiet Leaves** | `1×1` square (right tier) | 1 unit | Light workers (`1–2` runs and `load_per_core < 0.30`), `draining`, `idle` (scale-down countdown), `provisioned` (`ready`), and the dashed `+ add board` tile | Status dot, subtle top-right tag (`vps` or countdown), radial load/timer ring, name, 1–2 word state (`2 runs`, `draining`, `idle`, `ready`) | 2-up square grid (`1/2` col each in A/B; 3-up in C) |

### Anti-Thrash Hysteresis & Ordering

- **Immediate escalation:** Entering `needs_you` or `unhealthy` promotes on the very next health poll so human decisions and outages never lag.
- **Debounced demotion:** Dropping below a tier threshold (`open_runs < 8` or `< 3`) holds the board's current tile size for **120 s (2 consecutive health polls)** before stepping down, preventing layout jitter while short runs turn over.
- **Deterministic tie-breaking inside each tier:** `unhealthy` / `needs_you` first → highest `open_runs` → lexicographical machine name (`board-1`, `board-2`, ...).

## Alignment with Real `board/fleet.py` Capabilities

The prototype models only real Board fleet concepts from `board/fleet.py` and `docs/fleet.md`:

- **Already in registry (`fleet.view`) & `/api/health`:** `name`, `state` (`created`, `provisioned`, `healthy`, `unhealthy`, `deleted`), filtered `labels` (`role`, `pool`, `tier`, `purpose`), `pinned` / `running` 7-char commit (`onPin`), `checkedAt`, plus live `/api/health` signals (`open_runs`, `queued`, `runs_max`, `load_per_core`).
- **Already in `board/fleet_lifecycle.py`:** `drain` / `undrain`, `snapshot`, `delete` (refused while runs are active — reflected by disabled `delete (busy)` controls in every inspector), and `create` (`+ add board`).
- **Still needed before production build:** A read endpoint exposing the aggregated fleet telemetry (`open_runs`, `runs_max`, `load_per_core`, 1h sparkline ring buffer, drain countdown) and a Supervisor-level decision/ORCH-mute bridge for multi-board feeds.

## Playwright & Vision Verification Summary

- **Offline & Palette Audit:** Verified all 7 SVGs and `prototype.html` contain **zero** external URLs, **zero** occurrences of `"healthy"`, and strictly the 6 approved Board palette hexes (`#faf9f5`, `#f3f1ea`, `#181a18`, `#2f4f3e`, `#b5692c`, `#b3402f`).
- **Interactive Verification (Playwright):** Exercised Options A, B, and C at both `1440px` desktop and `390px` phone (confirmed true iframe `clientWidth` switches between `1440` and `390`, `scrollWidth <= clientWidth` across all views, all three local fonts `DM Sans`, `JetBrains Mono`, and `Newsreader` loaded offline, zero console/page/network errors). Verified tile selection across all 3 inspector styles, ORCH side-drawer open/close/mute, Supervisor `Inspect` & `Approve` state transitions, busy-node `delete` guard, and phone view switchers/sheets.
- **Vision Inspection Fixes Applied:** Directly inspected rendered PNGs of every SVG and prototype state; fixed sparkline `non-scaling-stroke` vertical stretching in `prototype.html`, narrowed `exp-bench` dot-matrix columns in Option B so it never truncates or overflows into `board-9`, and added a dedicated compact height mode for `390px` phone SVGs so `4×` and `2×` cards never clip their footers.
