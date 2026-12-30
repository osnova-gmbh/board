# Detachable Floating Orchestrator Window

[Option A (In-App PiP)](option-a.svg) · [Option B (Browser Pop-Out)](option-b.svg) · [Option C (Hybrid — Selected)](option-c.svg) · [Side-by-Side Comparison](comparison.svg) · [Interactive Offline Prototype](prototype.html)

## Design Options

- **Option A — In-App Floating Panel (PiP Overlay)**: Detaches the orchestrator panel inside the Board tab as a draggable, resizable overlay with snap-to-corner and a minimize pill while the thread table expands to full width. Zero popup friction, but cannot leave the Board browser tab onto a second monitor.
- **Option B — Dedicated Browser Pop-Out Window**: Opens `/?floating_orch=1` in an independent OS window using the existing Board auth cookie, synchronized with the main tab via `BroadcastChannel('board-floating-orch')`, with fallback to a floating overlay if popups are blocked. Ideal for multi-monitor layouts, heavier for quick single-screen glances.
- **Option C — Hybrid Docked ↔ Floating ↔ Pop-Out (Selected)**: Combines all three modes behind compact header controls (`Float` / `Pop out` / `Dock back`) and `Alt+O` keyboard toggle. Persists `{mode, x, y, w, h, minimized}` in `localStorage`, clamps coordinates inside viewport bounds, falls back cleanly to Floating mode when popups are blocked, and adapts to a collapsible bottom sheet / docked view on 390 px phones.

## Selection

Selected **Option C (Hybrid Docked ↔ Floating ↔ Pop-Out)** on branch `dev/floating-orchestrator`.
