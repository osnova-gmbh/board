"""Reach every Board filter by touch, including a partially visible edge tab."""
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
        bar = page.locator(".toolbar .tabs")
        bar.evaluate("el => el.scrollIntoView({block:'center', behavior:'instant'})")
        assert bar.evaluate("el => ['auto', 'scroll'].includes(getComputedStyle(el).overflowX) && el.scrollWidth > el.clientWidth")
        for key in ("working", "paused", "waiting", "done", "all", "need"):
            tab = bar.locator(f'[data-f="{key}"]')
            # Expose at least a fingertip of the tab. Locator.tap() would
            # auto-scroll the entire button into view and hide clipping.
            x, y = tab.evaluate("""el => {
                const bar = el.parentElement, box = bar.getBoundingClientRect();
                let r = el.getBoundingClientRect();
                if (r.left > box.right - 32) bar.scrollLeft += r.left - box.right + 32;
                if (r.right < box.left + 32) bar.scrollLeft += r.right - box.left - 32;
                r = el.getBoundingClientRect();
                return [(Math.max(box.left,r.left)+Math.min(box.right,r.right))/2, r.top+r.height/2];
            }""")
            page.touchscreen.tap(x, y)
            expect(tab).to_have_attribute("aria-selected", "true")
            expect(tab).to_be_in_viewport(ratio=0.99)
            if key == "waiting":
                capture(page, [], "phone-tabs.png", "phone filters")
        browser.close()
