# Super playtest evidence (PR #1748)

This branch holds the media from the browser playtest of the Super agent engine, full-screen Super mode and the Super ORB. It has no code and is not meant to be merged.

All captures come from real boards started by the tests in `tests/browser/`, with seeded test data only. The playtest ran on 2 Jan 2027.

## Recordings

| file | what it shows |
| --- | --- |
| `video/soak-desktop-1440x900.webm`, `video/soak-mobile-390x844.webm` | `tests/browser/test_super_interactive_flow.py`: a simulated person types key by key and sends a 5-message burst with a steer note in the middle. Two rounds, then 3 forks. |
| `video/orb-desktop-1440x900.webm`, `video/orb-mobile-390x844.webm` | `tests/browser/test_super_orb_ui.py`, in full-screen Super mode: the ORB sends a message and turns to stop while a message is on its way. A second message queues, stop is clicked, and the next message goes out normally. |

## Screenshots

| file | state |
| --- | --- |
| `shots/full-1440.png`, `shots/full-390.png` | full-screen Super mode (`tests/browser/test_super_channel_ui.py`) |
| `shots/orb-*-1-open.png` | full-screen Super mode with the composer and the ORB in view |
| `shots/orb-*-2-stop.png` | a message on its way to the board: the ORB is a red stop button |
| `shots/orb-*-3-stopped.png` | after stop: the ORB is a send button again, and nothing queued was sent |
| `shots/orb-*-4-after.png` | the next message (`round`) is answered as usual |
| `shots/soak-*-014-queued.png`, `shots/soak-*-034-drained-b1.png`, `shots/soak-*-038-final.png` | the burst while it queues, the queue after it has emptied, the end of the run |

## Vision critique

The captures above were read directly.

**Good:**
- The layout is clean at 1440x900 and at 390x844, with 0 px horizontal overflow at both.
- The composer keeps saying "write to Super", in and out of full-screen mode.
- Replies come back in the order sent, and each one sits under the message it answers.
- The burst empties completely, and the steer note's receipt is shown (`steer → /#ORCH`).
- The ORB's three states are easy to tell apart: send (dot), stop (red square), sent (green check).
- The mobile full-screen view keeps the mode, escalation and noise header readable.

**Findings, not fixed in this PR** (UI changes go through the design-board sketch step first):
1. In full-screen mode the ORB's text feedback can't be seen. The "queued (1): Super answers in order." and "Stopped waiting. Super may finish the current action." notes go to the ORCH panel's subtitle (`#p-sub`), which full-screen hides. A probe confirmed `#p-sub` is hidden with that text set, at both viewports. The color of the ORB is the only sign.
2. A message on its way is not echoed in the chat. The box clears at once, but the message only shows up once Super answers. If Super is slow, or the user clicks stop, the message just disappears.
3. Outside full-screen mode, the same notes show under the ORCH panel's title ("super answered." beside ORCH). That reads as if ORCH said it.

## Measured (soak, 2 rounds per viewport)

| viewport | reply p50 / p95 | fork p50 / p95 | burst drain | console errors | overflow |
| --- | --- | --- | --- | --- | --- |
| desktop 1440x900 | 34.8 / 53.1 ms | 6.3 / 6.8 ms | 679 / 632 ms | 0 | 0 px |
| mobile 390x844 | 31.2 / 60.0 ms | 7.4 / 8.7 ms | 538 / 560 ms | 0 | 0 px |
