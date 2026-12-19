# Stats Page Redesign · Verified 4-Engine Accounting, Decisions/Day & Power of the Swarm (`stats-redesign`)

**Status:** Option A (recommended) implemented in `static/board.js` / `static/board.css`; no owner pick was recorded, so the recommended option shipped and B/C stay here for reference.

All backend accounting fixes (T989) and core KPI calculations are already implemented and verified on this branch:
- Verified 4-engine token & cost accounting (`Claude`, `Codex`, `Antigravity`, `Pi` — local + cloud, cumulative Codex differencing, subagent `threadId` isolation, Antigravity Cloud & helper ingestion, Claude `result.usage` fallback, `cloud-helper` poll isolation, non-destructive `knownUSD` + coverage).
- Core KPIs computed canonically in `board/scorecard.py`, `board/stats.py`, and `board/measurements.py`:
  - **Power of the Swarm** (`pts/day`: complexity-weighted merged PRs + non-PR completed work threads, zero double-count, with triaged share).
  - **Decisions per thread** (active work threads only) AND **Decisions per day** (total user attention load across work/ORCH/stale, with reason mix).
  - **Cost per clean merged PR** (live canonical merge + allocation emitters, hybrid API + subscription coverage, shifted 24h mature cohort).
  - **First-pass green rate** (live GitHub `statusCheckRollup` emitter locked to first reviewable head).

## Three Structurally Distinct Options

- **Option A (Recommended) — Editorial Two-Tier Hierarchy ("North Stars + Quiet Scorecard")**
  - **Structure:** Single centered editorial reading column (`max-width: 1020px`). Top row elevates the two Owner North Stars (**Power of the Swarm** + **Decisions `/thread` & `/day`**) as full-width hero paper cards with subtle top sage/terracotta accents, sparkline, and reason bar. Row 2 holds **Cost per clean merged PR** and **First-pass green rate**. Row 3 displays the verified **Engines & tokens** table open by default (so all 4 engines + `knownUSD` are immediately visible, while 3,000+ `cloud-helper` polls stay tucked inside a nested disclosure). Secondary disclosures (`Leading quality`, `Delivery & cycle`, `Run breakdown`, `Methodology`) stay cleanly collapsed below.
  - **Desktop / Phone trade-off:** Preserves Board's calm warm-editorial reading rhythm and zero horizontal crowding; stacks linearly on `390px` phone with both North Stars above the fold.
  - **Wireframes:** [option-a-1440.svg](option-a-1440.svg) · [option-a-390.svg](option-a-390.svg)
- **Option B — Sticky KPI Rail + Tabbed Workspace**
  - **Structure:** Two-column asymmetric split (`336px` sticky left KPI summary rail + wide right workspace) reusing Board's `.tabs`/`.tab` strip (`Engines & tokens` | `Quality & delivery` | `Cycle & velocity` | `Compare & runs`).
  - **Desktop / Phone trade-off:** Keeps all 4 KPIs pinned while inspecting deep tables and eliminates vertical page scroll on `1440px` desktop; trade-off is a tighter KPI rail and a `2×2` KPI grid + horizontal tab strip collapse on `390px` phone.
  - **Wireframes:** [option-b-1440.svg](option-b-1440.svg) · [option-b-390.svg](option-b-390.svg)
- **Option C — Compact Executive Ledger**
  - **Structure:** Single hairline-divided 4-cell KPI band at top, followed by a 2-column analytical split (`4-engine token & cost ledger` left, `Swarm complexity & decision mix` bars right) and flat disclosures beneath.
  - **Desktop / Phone trade-off:** Maximum above-the-fold density for rapid daily scanning; trade-off is denser visual rhythm with less typographic hierarchy separating the two North Stars from Cost/CI metrics.
  - **Wireframes:** [option-c-1440.svg](option-c-1440.svg) · [option-c-390.svg](option-c-390.svg)

## Artifacts

- Side-by-side comparison: [comparison.svg](comparison.svg)
- Interactive self-contained prototype (Options A/B/C × 1440px/390px × Light/Dark × fixtures): [prototype.html](prototype.html)
- Playwright vision-verified renders: [option-a-1440.png](option-a-1440.png), [option-a-390.png](option-a-390.png), [option-b-1440.png](option-b-1440.png), [option-b-390.png](option-b-390.png), [option-c-1440.png](option-c-1440.png), [option-c-390.png](option-c-390.png), [option-a-1440-dark.png](option-a-1440-dark.png).
