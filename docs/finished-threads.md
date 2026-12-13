# finished threads that pile up: what exists, and a proposal

*13 Dec 2026. A proposal: the quiet-period close below is not built. The one-click bulk accept and bulk merge, and the
counter that keeps decisions apart from finished threads, are built (`board/bulk.py`). This continues finding L4 of
`docs/architecture-review.md` (a user's "close this thread as done" in words closes it, fixed by #269).*

## why they pile up

A thread whose goal is reached stops with "the goal looks reached: accept as done". Until now only the user closed it,
with one click on its own row. On 13 Dec about 45 threads waited for that click, and the counter on the screen deck
counted them as decisions ("1 / 48, 47 need you" when 41 of them only waited for accept).

## what exists

- **One click for the many.** A bar over the needs-you list and over the screen deck: "accept N as done…" and
  "merge green PRs (M)…". Each opens a dialog that lists the titles and the count, and one confirm does it. A thread
  that needs a decision (a question, a permission card, a hold, a wait, a card, work running) never gets either button.
- **The counter.** "need you" counts decisions only; the finished threads are shown apart ("· 41 to accept · 1 to
  merge"), their cards lie after the decisions, and the place in the deck counts the decision cards and the finished
  cards apart ("6 / 6", then "finished 1 / 42").
- **The merge dialog's "green"** is the board's own merge check read from GitHub: open, not a draft, every check
  passed, and GitHub can merge it cleanly. A head that contains the base but that GitHub calls conflicting is not green.

## proposal: close by itself after a quiet period

A thread whose goal is reached, with reviews passed or not needed and nothing left, is offered "accept as done" and
closes by itself after a fixed quiet period, 24 hours by default (a setting), unless the user reopens it or writes in it
first.

- A thread with an open decision, a permission card, a hold, a wait, or a message queued or running never closes.
- The close is logged as "accepted after N hours quiet", counts as complete (not discarded) in the stats, and the thread
  can be reopened as after a click.
- The board does the closing; the orchestrator never accepts threads on its own.
- Nothing merges by this rule: a merge stays the user's click.
