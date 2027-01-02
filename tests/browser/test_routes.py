"""Routes DOM and HTTP contract on an isolated board."""
import os

from test_ui_e2e import server, sync_playwright


def test_routes(tmp_path):
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page()
        page.set_default_timeout(4000)
        page.goto(url + "/#plugin/routes")
        api = url + "/api/plugins/routes"
        assert page.request.get(api).json()["routes"] == []
        page.get_by_label("Route name").fill("Dispatch <weekly>")
        page.get_by_label("Stations", exact=True).fill("Collect\nDeliver")
        page.get_by_text("Create route", exact=True).click()
        link = page.locator(".plugin-canvas nav a").first
        link.click()
        route = page.request.get(api).json()["routes"][0]
        assert page.url.endswith("#plugin/routes/" + route["id"])
        assert route["stations"] == ["Collect", "Deliver"]
        page.reload()
        panel = page.locator(".plugin-canvas")
        panel.get_by_text("Pause", exact=True).click()
        panel.get_by_text("Resume", exact=True).wait_for()
        assert panel.get_by_text("Trigger", exact=True).is_disabled()
        panel.get_by_text("Resume", exact=True).click()
        panel.get_by_text("Pause", exact=True).wait_for()
        panel.get_by_label("Feedback for next run").fill("Check totals")
        panel.get_by_text("Adapt next run").click()
        page.wait_for_function("document.querySelector('.plugin-canvas textarea[name=feedback]').defaultValue==='Check totals'")
        panel.get_by_text("Trigger", exact=True).click()
        panel.get_by_text("Complete station").click()
        panel.get_by_text("Deliver · Current").wait_for()
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth")
            page.screenshot(path=tmp_path / f"routes-{width}.png")
        panel.get_by_text("Complete station").click()
        panel.get_by_text("Trigger", exact=True).wait_for()
        run = page.request.get(api).json()["routes"][0]["runs"][0]
        assert run["finished"] >= run["started"]
        assert run["feedback"] == "Check totals"
        browser.close()
