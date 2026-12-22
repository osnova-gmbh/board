"""The shipped row menu renames through HTTP and preserves the title on reload."""
import os
import sys
import time
from uuid import uuid4
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from http_board import HTTPBoard


class RenameBrowser(HTTPBoard):
    def prepare_seed(self, seed):
        self.uid = str(uuid4())
        seed["threads"]["T5"].update(uuid=self.uid, displayId="T5")

    def test_row_menu_rename_survives_reload(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            try:
                page = browser.new_page(viewport={"width": 970, "height": 800})
                page.goto(self.origin + "/#" + self.uid)
                orch = page.locator('#rows tr[data-t="ORCH"]')
                expect(orch).to_be_visible()
                orch.click(button="right")
                expect(page.locator('[data-rename]')).to_have_count(0)
                page.locator('[data-f="all"]').click()
                row = page.locator('#rows tr[data-t="T5"]')
                expect(row).to_have_attribute("aria-selected", "true")
                expect(row.locator(".row-id")).to_have_text("T5")
                page.goto(self.origin + "/#T6")
                expect(page.locator('#rows tr[data-t="T6"]')).to_have_attribute("aria-selected", "true")
                page.goto(self.origin + "/#T5")
                expect(row).to_have_attribute("aria-selected", "true")
                row.click(button="right")
                page.once("dialog", lambda dialog: dialog.accept("  Renamed   work  "))
                with page.expect_request("**/api/threads/rename") as request:
                    page.get_by_role("menuitem", name="rename", exact=True).click()
                assert request.value.post_data_json["thread"] == self.uid
                expect(row).to_contain_text("Renamed work")
                page.reload()
                page.locator('[data-f="all"]').click()
                expect(row).to_contain_text("Renamed work")
                # The page shows the new title as soon as the board publishes it, a moment before the database write
                # lands: wait for the stored title instead of reading it once.
                deadline = time.monotonic() + 10
                title = self.snapshot()["threads"]["T5"]["title"]
                while title != "Renamed work" and time.monotonic() < deadline:
                    time.sleep(0.2)
                    title = self.snapshot()["threads"]["T5"]["title"]
                self.assertEqual(title, "Renamed work")
            finally:
                browser.close()
