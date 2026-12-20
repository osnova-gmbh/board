"""The held-step states in the real page: a card nobody answered in time is asked in "needs you" with each command and
the rule that matched it, with its own buttons; and a held step an approver said yes to shows who approved it, in their
own name, never as the user. Real server, real SQLite store, Chromium."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from test_ui_e2e import OUT, SqliteBoardStore, server

KEY = "cat ~/.ssh/id_ed25519"
RELEASE = "gh release create v1.0 --notes done"
HELD = (f"These steps got no answer on their cards: 1) run `{KEY}` (rule: reading out credentials); "
        f"2) run `{RELEASE}` (rule: publishing a release). Go ahead?")


def seed(db: SqliteBoardStore, cwd: Path) -> None:
    base = dict(engine="claude", driver="board", cwd=str(cwd), run="idle", updated="2026-01-01T00:00:00Z")
    threads = {
        "ORCH": dict(base, id="ORCH", title="ORCH", kind="orch", status="working", needs=""),
        "T5": dict(base, id="T5", title="Held steps", status="need", needs=HELD, askedClasses=["change-credentials", "publish"],
                   options=[{"label": "yes, go ahead", "text": f"Yes, go ahead (12:00): {HELD}", "rec": True},
                            {"label": "not now", "text": "Not now (12:00): leave this step for later", "rec": False}]),
        "T6": dict(base, id="T6", title="Approved step", status="working", needs=""),
    }
    messages = [
        dict(id="orchyes", thread="T6", state="answered", at="2026-01-01T08:30:00Z", answeredAt="2026-01-01T08:31:00Z",
             text="Yes, go ahead (08:29): run `git push -u origin feat/held-step`", principal="orchestrator",
             from_orch=True, heldApproved={"by": "ORCH", "classes": ["push-feature"]}, summary="Pushed.", answer="Pushed."),
        dict(id="supyes", thread="T6", state="answered", at="2026-01-01T08:40:00Z", answeredAt="2026-01-01T08:41:00Z",
             text="Yes, go ahead (08:39): run `gh release create v1.1`", principal="supervisor:desktop",
             heldApproved={"by": "supervisor:desktop", "classes": ["publish"]}, summary="Released.", answer="Released."),
    ]
    db.write_state(dict(threads=threads, permissions=[], messages=messages))


def open_chat(page: Page, tid: str) -> None:
    page.locator(f'[data-t="{tid}"] .row-name').click()
    if page.locator("#scr-feed").is_visible():
        page.locator("#panel-view").click()


@pytest.mark.parametrize("width", [1440, 390])
def test_held_card_fallback_and_approval_attribution(tmp_path: Path, width: int) -> None:
    db = SqliteBoardStore(tmp_path / "board.db")
    seed(db, tmp_path)
    with server(tmp_path, claude=tmp_path / "absent") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        ctx = browser.new_context(base_url=url, viewport={"width": width, "height": 900})
        page = ctx.new_page()
        page.goto("/")
        # the fallback: the held cards wait in "needs you", each command with the rule that matched it
        row = page.locator('[data-t="T5"]').first
        expect(row).to_be_visible()
        open_chat(page, "T5")
        # On phones the table is hidden behind the selected thread. Check the visible card itself.
        page.locator("#panel-view").click()
        body = page.locator("#scr-feed .scr").filter(has_text="got no answer on their cards").first
        expect(body).to_be_in_viewport()
        expect(body).to_be_visible()
        expect(body).to_contain_text("got no answer on their cards")
        expect(body).to_contain_text(KEY)
        expect(body).to_contain_text("rule: reading out credentials")
        expect(body).to_contain_text(RELEASE)
        expect(body).to_contain_text("rule: publishing a release")
        expect(page.locator("#scr-actions").get_by_role("button", name="yes, go ahead", exact=True)).to_be_visible()
        assert body.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight")
        page.screenshot(path=OUT / f"held-steps-{width}-fallback.png")
        # the approval: who approved the held step, in their own name
        open_chat(page, "T6")
        approved = page.locator("#conv .held-approved")
        expect(approved).to_have_count(2)
        expect(approved.nth(0)).to_contain_text("approved the held step in its own name: orchestrator · push-feature")
        expect(approved.nth(1)).to_contain_text("approved the held step in its own name: Supervisor (desktop) · publish")
        for who in page.locator("#conv .message .who").all_inner_texts():
            assert not who.startswith("you ·"), who      # never shown as the user's own yes
        approved.nth(0).scroll_into_view_if_needed()
        page.screenshot(path=OUT / f"held-steps-{width}-approved.png")
        ctx.close()
        browser.close()
