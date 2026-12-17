# Dedicated Paused Tab & Contextual Per-Tab Primary Actions (`paused-tab-actions`)

Owner selection: **Option A (Single-Row Anchored Toolbar + 2-Row Phone Action Strip)** selected explicitly in decision `vobdjcmx`. Production implementation authorized.

## Goal (T988)

1. **Dedicated Tab Separation:**
   - Move held/stopped non-done threads (`hold` and legacy `held`) out of `Waiting` and `Needs you` into their own dedicated **`Paused`** tab (`needs you` · `working` · `paused` · `waiting` · `done` · `all`).
   - Keep **`Waiting`** strictly for scheduled (`startWhen`), dependency-waiting (`waitFor`, `handoff`, `waitingReview`, `waitingProbe`, `waitingWinVerify`, `trunkQueue`), slot-waiting (`slotWait` including `cloud_runs_max`), board rest limits, and actively `snoozed` threads.
   - Remove leftover `Resume held` table-chrome styling/hooks cleanly; keep bulk actions strictly scoped to their tab.
2. **Contextual Terracotta Primary Button per Tab:**
   - `Needs you` → `accept (N)` (accept-eligible complete threads; leaves permission cards untouched)
   - `Working` → `stop (N)` (inline confirmation; stops running agents and puts them on hold so they move into `Paused`)
   - `Paused` → `resume (N)` (lifts user holds and resumes them; leaves orchestrator holds untouched)
   - `Waiting` → `start (N)` (safely starts `startWhen` threads / wakes snoozed threads without forcing `cloud_runs_max` / `slotWait` or `waitFor` dependencies)
   - `Done` / `All` → **no primary action button** (omitted cleanly)

## Structural Options

- **Option A (Recommended) — Single-Row Anchored Toolbar + 2-Row Phone Action Strip**
  - Desktop (`1440px`): Preserves Board's single-row `.toolbar` (zero added vertical height). Places the contextual terracotta primary button immediately **left** of `stats`, `new thread`, theme toggle, and `⚙` so global utilities stay anchored with zero horizontal jump when `Done` / `All` hide the primary button.
  - Phone (`390px`): Row 1 has scrollable 6 tabs + pinned theme/`⚙`; Row 2 keeps `new thread`, `stats`, and the always-visible contextual orange button right above the table (fixing today's phone behavior where the orange button scrolls off-screen).
  - Files: [option-a-1440.svg](option-a-1440.svg), [option-a-390.svg](option-a-390.svg).
- **Option B — Split Navigation Toolbar + Table-Cap Action Strip**
  - Desktop (`1440px`) & Phone (`390px`): Top toolbar holds only the 6 tabs and global utilities (`stats`, `new thread`, theme, `⚙`), giving generous breathing room at 1024–1280px. Directly inside the top of `.table-container` above `<thead>`, a quiet 44px tab-scoped cap bar shows a live breakdown of what the orange button targets (e.g., `2 scheduled · 1 cloud slot · 1 snoozed (slot waits stay queued)` → `start (3)`) and disappears completely on `Done` / `All`.
  - Trade-off: Highest clarity and safety for `Waiting` and `Paused` bulk scope, at the cost of 44px of vertical height on the 4 actionable tabs.
  - Files: [option-b-1440.svg](option-b-1440.svg), [option-b-390.svg](option-b-390.svg).
- **Option C — Hairline-Grouped Active | Deferred Tabs + Action-Column-Header Primary Button**
  - Desktop (`1440px`) & Phone (`390px`): Separates the 6 tabs with a quiet hairline divider into **Active** (`needs you · working · paused`) and **Deferred & Archive** (`waiting · done · all`). Places the contextual terracotta primary button directly inside the table's `action` `<th>` header aligned over per-row action buttons (reverts to plain `action` text on `Done` / `All`).
  - Trade-off: Zero extra vertical height on both desktop and phone with strong column-to-row correspondence, but tighter horizontal width in the `action` column on 390px phones and requires coordination with column-resize drag grips.
  - Files: [option-c-1440.svg](option-c-1440.svg), [option-c-390.svg](option-c-390.svg).

## Artifacts & Prototype Validation

- Side-by-side comparison: [comparison.svg](comparison.svg)
- Interactive self-contained prototype (Options A/B/C × `1440px`/`390px` × Light/Dark, simulated state transitions, no production API calls): [prototype.html](prototype.html)
- Verified with Playwright across all 3 options × both widths × both themes × all 6 tabs (zero console/page errors, zero horizontal overflow, verified live iframe width switching and full simulated Accept / Stop→Paused / Resume / Start transitions) and visually inspected rendered SVG and prototype PNGs with vision.
