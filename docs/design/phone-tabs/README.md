# Board filters at 390 × 844

[Current clipping](before.png) · [Compare layouts](compare.svg) · [Offline prototype](prototype.html)

Using the browser suite's scale fixture and live HTTP server, tap Working, then
Paused, then the visible portion of Waiting. In Chromium, the selected Waiting
button ended at x=310 while the tab strip ended at x=283. Playwright measured
66.8% visibility. A locator click can hide this bug by scrolling automatically.

All three options keep the 1440 px toolbar unchanged.

- [A](A.svg) keeps one swipeable row and reveals the full selection on tap.
- [B](B.svg) shows six tabs in two rows, with less space for counts.
- [C](C.svg) uses three rows for wider targets and leaves less room for threads.

The prototype simulates filter selection. Download the HTML and open it locally.

Selected **A**. [Waiting after selection](after.png) shows the whole button and count.
