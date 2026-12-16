# Settings Sheet · Reusable `.tabs`/`.tab` & Theme Tokens (`settings-reusable-tabs`)

Goal: Fix two design-system violations in the Settings sheet (`#who`):
1. Replace the custom `.settings-tabs` strip with Board's existing toolbar `.tabs` / `.tab` component ("Needs you", "Working", ...).
2. Replace all hardcoded light-only hex colors (`#faf9f5`, `#181a18`, `#d8d8cd`, `#2f4f3e`, `#f3f1ea`, `#fffefa`, `#64675e`) in `#who` and its child rules with Board's CSS variables (`--paper`, `--ink`, `--rule`, `--green`, `--wash`, `--field`, `--muted`, `--btn`, `--btn-line`, `--line`, `--row`) so Light and Dark themes share exact tokens without dark-mode patches.
3. Coordinate `agents` (Primary engine) -> `continuity.order` sync + expose `Work failover order` and clarify `default_where="cloud"` in `Runs`.

## Options

- **Option A (Recommended)** — Direct toolbar `.tabs` / `.tab` match beneath the `Settings` header:
  - Identical visual grammar to main Board tabs (`var(--green)` active pill, `3px` `var(--orange)` bottom bar, `1px solid var(--rule)` baseline).
  - Zero new tab CSS paradigm; horizontal scroll on 390px phone matches `.toolbar > .tabs`.
  - Files: [option-a-1440.svg](option-a-1440.svg), [option-a-390.svg](option-a-390.svg).
- **Option B** — Left vertical `.tabs` rail on desktop (1440px) collapsing to a top horizontal `.tabs` strip on phone (390px):
  - Maximizes vertical scroll area on desktop, but diverges from horizontal toolbar orientation and narrows the form column inside the modal.
  - Files: [option-b-1440.svg](option-b-1440.svg), [option-b-390.svg](option-b-390.svg).
- **Option C** — Inline header `.tabs` beside `Settings` title + two-column card groups in `Runs` on desktop:
  - Compact header height on wide desktop, but crowds intermediate widths (700–900px) and breaks the uniform single-column scan across tabs.
  - Files: [option-c-1440.svg](option-c-1440.svg), [option-c-390.svg](option-c-390.svg).

## Artifacts

- Side-by-side comparison: [comparison.svg](comparison.svg)
- Interactive self-contained prototype (Options A/B/C × 1440px/390px × Light/Dark): [prototype.html](prototype.html)
