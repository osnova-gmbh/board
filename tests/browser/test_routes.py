"""Routes DOM and HTTP contract on an isolated board."""
import os

from test_ui_e2e import OUT, capture, server, sync_playwright


def test_routes(tmp_path):
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page()
        OUT.mkdir(parents=True, exist_ok=True)
        screenshots = []
        page.set_default_timeout(5000)
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(url)
        page.click("#menu-btn")
        page.click("#tab-plugins")
        link = page.get_by_role("button", name="Routes", exact=True)
        link.wait_for()
        capture(page, screenshots, "routes-plugins.png", "Installed plugins")
        link.click()
        api = url + "/api/plugins/routes"
        assert page.request.get(api).json()["routes"] == []
        page.get_by_label("Route name").fill("Dispatch <weekly>")
        page.get_by_label("Stations", exact=True).fill("Collect\nDeliver")
        with page.expect_response(api) as first:
            page.get_by_text("Create route", exact=True).click()
        route = first.value.json()["routes"][0]
        page.wait_for_url(url + "/#plugin/routes/" + route["id"])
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
            capture(page, screenshots, f"routes-{width}.png", "Routes in progress")
        panel.get_by_text("Complete station").click()
        panel.get_by_text("Trigger", exact=True).wait_for()
        run = page.request.get(api).json()["routes"][0]["runs"][0]
        assert run["finished"] >= run["started"]
        assert run["feedback"] == "Check totals"
        panel.locator("summary").click()
        panel.get_by_label("Route name").fill("Returns")
        panel.get_by_label("Stations", exact=True).fill("Receive\nRefund")
        with page.expect_response(api) as created:
            panel.get_by_text("Create route", exact=True).click()
        second = created.value.json()["createdId"]
        assert second != route["id"]
        page.wait_for_url(url + "/#plugin/routes/" + second)
        panel.locator('nav a[aria-current=true]').filter(has_text="Returns").wait_for()
        panel.locator("article").get_by_text("Receive · Waiting").wait_for()
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth")
            capture(page, screenshots, f"routes-created-{width}.png", "Second route selected")
        browser.close()
