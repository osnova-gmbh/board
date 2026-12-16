# T722 theme design review

Owner selection: Option A, beside Settings, selected explicitly in decision abodzoi2. Production implementation authorized.

- A (recommended): toggle immediately beside Settings in the table header. Matches the requested sibling button behavior. On phones the existing conversation-first layout puts this header below the conversation.
- B: toggle before the filter navigation. Theme control leads the table controls, but shifts the familiar filter order and consumes wrapping space on phones.
- C: toggle beside the Board name in the conversation header. Visible immediately on phones, but separated from the global Settings control and consumes chat toolbar space.

All options use identical requested light/dark palettes; these are placement alternatives, not palette alternatives. Desktop 1440×900 and phone 390×844 SVGs accompany the interactive HTML. Prototype actions are simulated and never call production APIs. Existing Poppins/system and IBM Plex Mono/Consolas font stacks are preserved; no font downloads or external dependencies.

Reference reviewed through configured GitHub access: Academy `theme-toggle.tsx`, `index.html`, `src/index.css`. Its inline script persists URL overrides and reads saved preference; Board will extend it to update theme-color and remain functional when storage is blocked.

Prototype validation: Playwright exercised the simulated controls for A/B/C at both widths and verified SVG rendering. These design-phase captures are not production proof. The selected implementation, installed tooling, full checks and real screenshots are documented in [the implementation evidence](../../evidence/t722-theme/README.md).
