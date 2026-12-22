# Fleet panel: three sketches

Design only. Nothing in `static/`, `board/` or any route changed; no board call is made. Open the HTML files from disk.
Each sketch links the page's real `static/board.css` and fonts, so colours, type and the hand-drawn borders are the
board's own. Machine names, loads and prices are made up. Every button only changes the sketch's own copy and says
so in a line at the bottom.

What the panel shows: each fleet machine (from `board/fleet.py`) with its state, load, threads, cost per hour and idle
timer; the autoscale setting (on/off, min, max, daily budget); and drain, snapshot, delete and add machine.
Delete is disabled while threads run on the machine, as `fleet.delete` already refuses to do.

| | [A: table](option-a.html) | [B: cards](option-b.html) | [C: list and detail](option-c.html) |
|---|---|---|---|
| Idea | one row per machine, like the thread list; autoscale in one strip above | one card per machine; totals and autoscale in two boxes on top | short list left, the chosen machine's detail and buttons right; autoscale as one line that opens |
| Best at | comparing machines side by side; closest to the board's existing grammar | reading health at a glance; idle timer shown as a bar | a fleet that grows past a screen; room for more detail per machine |
| Weak at | wide: seven columns need about 1000 px; many machines make a long page | cards use the most space; comparing numbers means scanning across cards | one machine at a time; two taps to act on another; autoscale hidden until opened |
| Desktop | [screenshot](option-a-desktop.png) | [screenshot](option-b-desktop.png) | [screenshot](option-c-desktop.png) |
| Phone (375) | [rows become stacked cards](option-a-mobile.png) | [one column](option-b-mobile.png) | [list](option-c-mobile-list.png), then [detail](option-c-mobile.png) |
| Phone after pressing every control | [screenshot](option-a-mobile-after.png) | [screenshot](option-b-mobile-after.png) | [screenshot](option-c-mobile-after.png) |

**Recommendation: A.** It reuses the table the owner already knows, shows every number the owner asked for in one
glance, keeps all three buttons on the row they act on, and the autoscale controls stay visible without a click. B is the
runner-up if the fleet stays at a handful of machines; C pays off only for a much larger fleet.

## Not in the registry yet

`fleet.view` today returns name, state, labels, pinned and running commit, and the last health check. These need new
data before any option can be built: load, thread count (the delete check already reads it over SSH), cost per hour,
the idle timer, the autoscale setting with its budget, a `draining` state, and a snapshot action. The "health read 40 s
ago" line comes from `checkedAt`. Where the panel lives (a "fleet" key next to "stats", or a board-menu entry) is open.

## Checks

`capture.py` opens each sketch in headless Chromium at 1440 and 375 px, presses every control (autoscale switch, min and
max steppers, add, drain, snapshot, delete with its confirm and its cancel; in C, picking machines and going back), and
fails if anything is wider than the window or its text is clipped. It passed at both widths, before and after the
presses. The screenshots here were taken by it:

```sh
uv run python -I docs/design/fleet-panel/capture.py
```

Not done: no keyboard-only pass beyond the visible focus ring, and no dark theme.
