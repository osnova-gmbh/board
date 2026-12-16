# T722 theme implementation and verification

Option A (toggle beside Settings) was selected in decision `abodzoi2`. The implementation is in [PR #691](https://github.com/osnova-gmbh/board/pull/691). No prompt or agent-instruction files changed. These are captures of a real Board server, not the earlier design prototype.

## Code changes and source evidence

| Source | Change and exact source quote |
| --- | --- |
| [index.html](../../../static/index.html) | The head runs before the stylesheet: `if(theme==="dark") document.documentElement.classList.add("dark");`. It validates the URL override, saves it or reads `localStorage`, and synchronously sets `meta[name="theme-color"]`. Storage failures do not prevent an explicit URL override. |
| [board.js](../../../static/board.js) | The button reads the actual root class: `const dark=root.classList.toggle("dark");`, then `localStorage.setItem("theme",dark?"dark":"light")`. `button.setAttribute("aria-label",label)` and `button.title=label` advertise the next action. Both paths update the browser theme color. |
| [board.css](../../../static/board.css) | The task's original root light colors are preserved `--table:#f4f2eb; --paper:#fbfaf5; --ink:#292d27`, `--green:#3b5948`, `--orange:#ad5c3a`. The added `html.dark` sets `color-scheme:dark`, charcoal surfaces, readable off-white ink, muted borders and green accents. The highlight tokens are `--orange:#e0855f; --orange-dark:#ec9d7c`. The dark Accept rule uses `color:var(--table)` to give terracotta buttons dark ink rather than low-contrast white text. |
| [web.py](../../../board/web.py) | A first visit previously redirected to `/`, losing the override, and the HTML route matched the entire raw path. It now uses `self.send_header("Location", f"/?theme={theme}" if theme in {"dark", "light"} else "/")` and `if url.path in ("/", "/index.html"):`. The existing cookie/authentication checks remain in force. |
| [browser contracts](../../../tests/browser/test_ui_e2e.py) | Theme bootstrapping is checked with `board.js` withheld, both at stylesheet discovery and the first animation frame. Rendered contrast, real interactions, storage, metadata, icons, labels, viewport bounds and screenshot captures run against HTTP/SSE and isolated disk state. The old source-only contrast test was moved here because flattening light and dark declarations into one dictionary was invalid. The old blanket inline-script prohibition was replaced by the required early-bootstrap behavior. |

No change was made to `prompts/`, `AGENTS.md`, model instructions, dispatch prompts, or agent authority. The implementation changes code; it does not ask an agent to simulate a theme. Source-reference behavior was reviewed from Academy's [theme toggle](https://github.com/osnova-gmbh/osnova-academy-landing/blob/main/src/components/ui/theme-toggle.tsx), [head bootstrap](https://github.com/osnova-gmbh/osnova-academy-landing/blob/main/index.html), and [dark tokens](https://github.com/osnova-gmbh/osnova-academy-landing/blob/main/src/index.css).

The toggle inherits the Settings button's height, border and hover background: 40px on desktop, 36px on phones. CSS chooses Moon in light mode and Sun in dark mode, with no toggle animation. The 821-1120px desktop toolbar can wrap to keep bulk Accept readable with the extra icon and wide fallback fonts. The existing phone filter strip still scrolls horizontally. Dark-only timestamp wrapping, horizontally contained dense Stats comparisons, and readable copy/snoozed-row opacity avoid clipped or overly faint text. Current main's new Decisions presets and file reader are included in dark coverage.

## Live evidence

[Manifest and asset hashes](manifest.json), [desktop measurements](theme-manifest-1440.json), [phone measurements](theme-manifest-390.json), and [light comparison](light-baseline-comparison.json) record the tested assets and results. The UAT application revision is `f6eb04421107d65ced9f6eff989ef6ca6fe4c85b`, based on merged main `843f772a`. The subsequent commit retaining this evidence does not change application assets.

The 56 untouched viewport screenshots cover 14 views in both palettes at both requested sizes: main table, batches, snooze menu, permission/chat/code, file reader, Screens, Settings menu, all four Settings tabs, New Thread, Stats overview and Stats chart. Contact sheets provide an index; full-size originals accompany them.

| View | Light desktop | Dark desktop | Light phone | Dark phone |
| --- | --- | --- | --- | --- |
| Main table | [1440](theme-light-1440-main.png) | [1440](theme-dark-1440-main.png) | [390](theme-light-390-main.png) | [390](theme-dark-390-main.png) |
| Screens | [1440](theme-light-1440-screens.png) | [1440](theme-dark-1440-screens.png) | [390](theme-light-390-screens.png) | [390](theme-dark-390-screens.png) |
| Settings: Runs | [1440](theme-light-1440-settings-runs.png) | [1440](theme-dark-1440-settings-runs.png) | [390](theme-light-390-settings-runs.png) | [390](theme-dark-390-settings-runs.png) |
| Settings: Reviews | [1440](theme-light-1440-settings-reviews.png) | [1440](theme-dark-1440-settings-reviews.png) | [390](theme-light-390-settings-reviews.png) | [390](theme-dark-390-settings-reviews.png) |
| Settings: Limits & Safety | [1440](theme-light-1440-settings-limits.png) | [1440](theme-dark-1440-settings-limits.png) | [390](theme-light-390-settings-limits.png) | [390](theme-dark-390-settings-limits.png) |
| Settings: Decisions | [1440](theme-light-1440-settings-decisions.png) | [1440](theme-dark-1440-settings-decisions.png) | [390](theme-light-390-settings-decisions.png) | [390](theme-dark-390-settings-decisions.png) |

Main changed its global palette and shipped new Stats/Settings functionality while this task was running. The task explicitly requires the original `#f4f2eb` / `#fbfaf5` / `#292d27` / `#3b5948` / `#ad5c3a` light palette, so those tokens are retained; main's newly shipped features and fonts are retained as well. The light comparison served current main assets with those required historical root colors and the new assets against the same live backend. The added toggle was removed for this comparison, volatile timestamps/live/release metadata were masked, native number spinners and conversation scroll were stabilized identically, and layout was allowed to settle. All six comparisons (table, Screens, Settings at both sizes) had **zero changed pixels**. No additional light color or typography change is made by the theme beyond retaining that explicit original-palette contract.

Dark measured text samples have a minimum **5.47:1** contrast. The top Accept button measures **7.231:1** normally and **9.103:1** after the hover transition settles to `#ec9d7c`. Normal small text is checked against AA's 4.5:1 threshold; Accept is checked against 7:1. Both palettes also exercise the original muted/head-on-paper/table/button contrast regression using the live cascade.

Visual inspection covered the original captures and [light desktop](review-light-1440.png), [dark desktop](review-dark-1440.png), [light phone](review-light-390.png), and [dark phone](review-dark-390.png) contact sheets. Header controls and Settings close/save/tab controls remain inside the viewport; the document has no horizontal overflow. Existing intentional scrolling and ellipsis remain. The dark mobile timestamp, small copy labels, wide-font tablet toolbar, new presets and file reader were specifically reviewed and corrected where necessary.

Both complete interaction sequences were recorded before navigation. [Desktop video frames](video-review-1440.png) and [phone video frames](video-review-390.png) have timestamps; their JSON companions identify the local recordings under `/tmp/t722-uat/theme-videos/`. Full videos and regenerated captures are also uploaded by CI's `ui-gate` as the `board-uat` artifact. The recordings include default-light loading, both palette flows, dialogs, reload persistence, and the deliberate switch back to light at the end. Separate early-load tests verify saved/query dark mode before app code and first content paint.

The theme flow uses real `server.py`, real HTTP/SSE, temporary `BOARD_DATA`, and a separate temporary workspace document. A harmless real stdin-waiting process keeps the permission card current; it never contacts an agent provider. The file reader correctly denies private Board data, so its test document lives outside that boundary. Existing real settings save/restart, stop projection, offline worktree and lost-receipt tests also passed. No production queue or user data was mutated for UAT.

## Checks

All local checks passed on the merged implementation:

```sh
python -m ruff check .
python -m mypy
python -m mypy --platform win32
npm ci --ignore-scripts
npm run lint
node --check static/board.js
python -I scripts/check_encoding.py
BOARD_POLICY=strict python -I tests/test_signals_telemetry_review_wave5b.py
BOARD_POLICY=strict python -m pytest tests --ignore=tests/browser -q -p no:cacheprovider -ra -n 4 --dist loadfile --no-loadscope-reorder
BOARD_CHROMIUM=/usr/bin/chromium BOARD_UAT_OUT=/tmp/t722-uat BOARD_RECORD_UAT=1 python -m pytest tests/browser/ -vs
```

The non-browser result was **3849 passed, 4736 subtests passed**, with two existing Windows-only skips (access lists and file sharing) and six existing `KnownGaps` policy xfails. The full browser result was **32 passed and one failure** in the first integrated run; the isolated desktop snooze rerun then passed. A full confirmation run follows, including both final theme viewports and current main's new Markdown, file-reader, full-history and Decisions-preset trials. Strict policy telemetry ran nine tests successfully. Local Chromium was `156.0.8078.79`; Python was 3.12. Playwright's download hosts were denied by the VM network policy, so the existing Chromium and FFmpeg binaries were used successfully. CI installs its own supported browser.

The first full run exposed obsolete light-only source assumptions; those were replaced with behavioral coverage rather than skipped. After main changed during verification, the stale rerun was stopped, current main was merged, additive conflicts were resolved, and the complete suites were rerun. No current failure was silently skipped.

Required CI, including `ui-gate`, is checked on the final head in [PR #691](https://github.com/osnova-gmbh/board/pull/691/checks) before the head-pinned `MERGE REQUEST`. The Board performs the merge; main's resulting run can be verified when it returns the merge commit. This report does not claim that merge has already happened.

The first browser run after integrating Markdown encountered an intermittent desktop snoozed-deck End-key failure (position 2 / 39 rather than the last card). The unchanged isolated test passed on rerun; it was not skipped or weakened. The full suite is rerun to confirm the final result.
