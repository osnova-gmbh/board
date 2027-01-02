# Super delivery · evidence ledger

[Original findings](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/README.md) · [Composer review](https://github.com/osnova-gmbh/board/blob/ab9f9ee7f5a72c206a62739175da6a616dbe00bb/super-delivery/README.md) · [New desktop film](1440.webm) · [New phone film](390.webm)

Revision 3e89084675e11cf0cba0ae849bbd16039edabc69, the proposed #1781 head. Isolated temporary Board data, seeded ORCH, local HTTP on a dynamic port, Chromium and Playwright on Linux. No shared state. These captures precede the staging merge.

## Super Agent Engine

[Desktop soak](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/video/soak-desktop-1440x900.webm) · [Phone soak](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/video/soak-mobile-390x844.webm) · [Burst](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/shots/soak-desktop-014-queued.png) · [Drain](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/shots/soak-desktop-034-drained-b1.png)

The feed preserves the user/reply rhythm and steering receipt as the burst drains. At phone width the transcript requires more scrolling. Pixels alone cannot establish isolation. The fork test checks that delegated work remains a plan without an ORCH post. The conversation checker rejects both an unmatched final request and an orphan reply. Both fixes passed at this head.

## Full-Screen Supervisor

[Earlier desktop](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/shots/full-1440.png) · [Earlier phone](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/shots/full-390.png) · [After reload desktop](1440-reload.png) · [After reload phone](390-reload.png)

Both recordings show the full-screen button, reload after removing the local preference and Alt+Shift+F return. Both preference writes succeeded. The narrow header wraps without pushing the composer off screen. The channel suite also exercises the normal pane and ORCH tabs.

## ORB and findings

[Before desktop](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/video/orb-desktop-1440x900.webm) · [Before phone](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/video/orb-mobile-390x844.webm) · [After desktop](https://github.com/osnova-gmbh/board/blob/ab9f9ee7f5a72c206a62739175da6a616dbe00bb/super-delivery/1440x900.webm) · [After phone](https://github.com/osnova-gmbh/board/blob/ab9f9ee7f5a72c206a62739175da6a616dbe00bb/super-delivery/390x844.webm) · [Before critique](https://github.com/osnova-gmbh/board/blob/c796e9f7e67c3cfed9fb1e7c3b1fe1ac53d6663f/README.md) · [After frames](https://github.com/osnova-gmbh/board/blob/ab9f9ee7f5a72c206a62739175da6a616dbe00bb/super-delivery/comparison.png)

1. **Hidden queue and Stop — passed.** The original red square gave no depth. The full-screen comparison now shows the waiting count and Stop explanation immediately above the input. [Desktop queue](https://github.com/osnova-gmbh/board/blob/ab9f9ee7f5a72c206a62739175da6a616dbe00bb/super-delivery/orb-1440x900-2-stop.png) · [Phone stop](https://github.com/osnova-gmbh/board/blob/ab9f9ee7f5a72c206a62739175da6a616dbe00bb/super-delivery/orb-390x844-3-stopped.png)
2. **Pending text disappeared — passed.** The in-flight text stays separate from confirmed history. Stop removes the waiting turn and keeps the unconfirmed text with a warning that work may finish. The next accepted turn appears in persisted history. [Desktop](1440-stop.png) · [Phone](390-stop.png)
3. **Wrong speaker — passed.** With ORCH open beside Super, the queue, Stop and reply stay with Super. The ORCH subtitle contained none of these notes. Phone stacks the two inputs so placement matters. [Desktop queue](1440-queue.png) · [Phone queue](390-queue.png) · [Desktop reply](1440-reply.png) · [Phone reply](390-reply.png)

## Verification

- uv run pytest tests/test_super_agent.py tests/test_super_playbook.py tests/browser/test_super_interactive_flow.py -k "not simulated_human" -q --tb=short — 28 passed, one recorded soak excluded. See the pinned soak above.
- uv run pytest tests/browser/test_super_channel_ui.py -q --tb=short — one passed.
- Additional Playwright probe using test_super_orb_ui._seed and test_ui_e2e.server at 1440×900 and 390×844 — both passed. Open ORCH, enable full Super, reload, restore split view, hold an outgoing status POST, enqueue round, stop, send status and check the stored user turns. No synthetic replies. This measures cancellation before delivery only. The new footage shows a brief completion check, then idle. No page errors or horizontal overflow in captured states. The phone Stop line wraps and costs transcript space while keeping Send accessible.
