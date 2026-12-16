---
name: design-board
description: Design or significantly change any Board UI view, modal, tab, navigation, or interaction using three sketch-first options and owner selection before production edits. Use when designing, redesigning, or changing Board UI views, modals, tabs, navigation, or interactions.
---

# Sketch first

Load automatically before designing or significantly changing a Board view, modal,
tab, navigation, or interaction, including UI fixes during recovery.

1. Read `server.py`, the relevant `board/` handlers, `static/` assets and browser
   tests. Inventory the actual capabilities and current behavior being changed.
   Identify the owner's goal, constraints and acceptance interactions.
2. Before modifying any production UI file, produce **three structurally distinct
   layouts**, Option A / B / C. Explain information hierarchy, navigation,
   interaction and desktop/phone trade-offs; color variations alone do not count.
3. Save clean SVG wireframes for **all three** options, plus a side-by-side
   comparison SVG with consistent scale and labels. Show both 1440px desktop and
   390px phone geometry for each option. Use readable labels and realistic data.
4. Save a self-contained interactive HTML prototype covering **all three** options.
   Include option selection and Desktop (1440px) / Phone (390px) viewport switching;
   switch the actual rendered viewport width, not just its label. Use inline CSS,
   JavaScript and SVG, embed needed font assets, and require no server, CDN or
   network requests. Keep presentation controls outside the proposed Board UI.
   Implement meaningful interaction state for the real controls under discussion
   (for example thread selection, filtering, settings or permission actions only
   when supported by Board). Label simulated actions; never call production APIs.
5. Match Board's **Dec 12 warm editorial light** aesthetic strictly: background
   `#faf9f5`, surfaces `#f3f1ea`, text `#181a18`, accent `#2f4f3e`; DM Sans for UI,
   JetBrains Mono for identifiers and Newsreader for editorial headings. Inspect
   existing assets for spacing, density, typography and subtle borders. Do not
   invent capabilities or diagnostic/meta panels such as "Live Predicted Effects"
   or "Spec Acceptance Checks". Keep the product UI minimal.
6. Open the HTML with Playwright, exercise every proposed control in every option
   at both widths, capture desktop/phone screenshots, and directly inspect the
   rendered PNG images with your own vision (plus SVG rendering)—never rely
   only on DOM queries or text summaries. Fix overflow, hierarchy, spacing,
   legibility and keyboard/focus defects before presenting.
7. Present file links to every SVG, the comparison and HTML, with concise A/B/C
   trade-offs. **Wait for the owner's option selection and feedback before editing
   production UI files.** Record the selection and requested revisions; a vague
   acknowledgement is not selection. Iterate sketches when feedback changes layout.
8. Implement only the selected design, then exercise real interactions in
   `tests/browser/` at both widths and directly inspect the rendered screenshots
   with vision against the approved prototype and owner rules before reporting
   done. Report remaining deviations rather than silently changing the selected design.

Store artifacts in a task-specific folder under `docs/design/`; keep their links
and the recorded selection with the task. This skill creates design artifacts
when invoked for a UI task; installing the skill itself does not require UI sketches.
