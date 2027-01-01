"""Reach every Board filter by touch: the phone tabs wrap and stay fully visible."""
import os
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ui_e2e import build, capture, server


def test_phone_filter_tabs(tmp_path):
    build(tmp_path)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
        page.goto(url)
        expect(page.locator('#rows [data-t="T510"]')).to_be_visible()
        page.evaluate("document.fonts.ready")
        bar = page.locator(".toolbar .threads-tabs")
        bar.evaluate("el => el.scrollIntoView({block:'center', behavior:'instant'})")
        # Phone tabs wrap onto rows instead of scrolling, so no label is cut mid-word.
        assert bar.evaluate("el => getComputedStyle(el).flexWrap") == "wrap"
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        for key in ("working", "paused", "waiting", "done", "all", "need"):
            tab = bar.locator(f'[data-f="{key}"]')
            expect(tab).to_be_in_viewport(ratio=0.99)
            box = tab.bounding_box()
            assert box is not None
            page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            expect(tab).to_have_attribute("aria-selected", "true")
            expect(tab).to_be_in_viewport(ratio=0.99)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            if key == "waiting":
                capture(page, [], "phone-tabs.png", "phone filters")
        browser.close()
