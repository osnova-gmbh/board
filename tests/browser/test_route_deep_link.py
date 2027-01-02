"""A scheduled route's green button is a deep link into a plugin: run the morning report route on a live board, click
"view report" on its thread under needs you, and the stats plugin opens on its morning report tab in place (no
dialog, no reply sent), the run is acked and the same thread settles into done; the next run reopens that same thread,
and the link in the address opens the tab too."""
import os
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ui_e2e import OUT, build, capture, server


def _run(page, url):
    r = page.request.post(url + "/api/routes/morning-report/run", data={}, headers={"Origin": url})
    assert r.status == 200, r.text()
    return r.json()["run"]


def test_view_report_button_opens_the_stats_morning_report_tab_in_place(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    build(tmp_path)
    with server(tmp_path, overrides={"BOARD_MORNING_GH": "0"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(url)
        expect(page.locator("#rows tr[data-t]").first).to_be_visible()
        first = _run(page, url)
        tid = first["thread"]
        row = page.locator(f'#rows tr[data-t="{tid}"]')
        expect(row).to_be_visible(timeout=15000)
        button = row.locator("button[data-act-opt]", has_text="view report")
        expect(button).to_have_class("act primary")
        capture(page, [], "route-needs-you.png", "morning report route under needs you")

        button.click()
        expect(page.locator("#dash")).to_be_visible()
        expect(page.locator('.stats-tabs [data-stab-go="morning"]')).to_have_attribute("aria-selected", "true")
        assert page.evaluate("location.hash") == "#plugin/stats/morning-report"   # the stats' own address
        expect(page.locator("#dash-morning")).to_be_visible()
        expect(page.locator("#mr-sum")).not_to_have_text("loading the report…", timeout=15000)
        assert page.evaluate("document.querySelectorAll('dialog[open]').length") == 0, "no pop-up"
        expect(page.locator("#dash-body")).to_be_hidden()
        capture(page, [], "route-deep-link-report.png", "stats canvas, morning report tab")

        # acked: the one thread is done, and no reply was sent to it
        page.wait_for_function("() => fetch('/api/routes/morning-report').then(r => r.json())"
                               ".then(j => j.route.lastRun.acked === true)", timeout=10000)
        state = page.request.get(url + "/api/state").json()
        assert state["threads"][tid]["status"] == "done"
        assert not [m for m in state["messages"] if m.get("thread") == tid and m.get("text") == "view report"]

        # another stats tab follows in the address; leaving the stats app drops the app link
        page.locator('.stats-tabs [data-stab-go="latency"]').click()
        assert page.evaluate("location.hash") == "#plugin/stats/latency"
        page.locator("#dash-open").click()
        expect(page.locator("#dash")).to_be_hidden()
        assert not page.evaluate("location.hash").startswith(("#app/", "#plugin/stats/"))

        page.goto(url + "/#plugin/stats")
        expect(page.locator("#dash")).to_be_visible()
        expect(page.locator('.stats-tabs [data-stab-go="overview"]')).to_have_attribute("aria-selected", "true")
        page.locator("#dash-open").click()
        expect(page.locator("#dash")).to_be_hidden()

        # the next run lands on the same thread, back under needs you; the address alone opens the tab too
        assert _run(page, url)["thread"] == tid
        expect(row.locator("button[data-act-opt]", has_text="view report")).to_be_visible(timeout=15000)
        page.goto(url + "/#plugin/stats/morning-report")
        expect(page.locator("#dash-morning")).to_be_visible()
        expect(page.locator('.stats-tabs [data-stab-go="morning"]')).to_have_attribute("aria-selected", "true")
        browser.close()


def test_routes_tab_shows_each_route_with_its_stations_runs_and_kpis(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    build(tmp_path)
    with server(tmp_path, overrides={"BOARD_MORNING_GH": "0"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(url + "/#plugin/stats/routes")
        expect(page.locator('.stats-tabs [data-stab-go="routes"]')).to_have_attribute("aria-selected", "true")
        route = page.locator('#dash-routes [data-route="R-morning-report"]')
        expect(route).to_be_visible(timeout=15000)
        assert route.locator(".pr-st").all_inner_texts()[0].startswith("1. refresh")
        assert [x.get_attribute("data-station") for x in route.locator(".pr-st").all()] == \
            ["refresh", "summarize", "dispatch", "deliver"]
        expect(route.locator(".who-note")).to_have_text("no runs yet.")

        route.locator("[data-pr-run]").click()                       # run now, from the route's own card
        expect(route.locator('tr[data-run="1"]')).to_be_visible(timeout=15000)
        expect(route.locator('.pr-st[data-station="refresh"]')).to_have_class("pr-st s-ok")
        expect(route.locator('.pr-st[data-station="deliver"]')).to_have_class("pr-st s-waiting")
        expect(route.locator('[data-kpi="runs"] b')).to_have_text("1")
        expect(route.locator('[data-kpi="success"] b')).to_have_text("100%")
        tid = page.request.get(url + "/api/routes/morning-report").json()["route"]["thread"]
        expect(route.locator(f'a[data-goto="{tid}"]')).to_be_visible()
        assert page.evaluate("document.querySelectorAll('dialog[open]').length") == 0
        capture(page, [], "routes-tab.png", "stats plugin, routes tab")

        # the route's own deep link goes to the morning report tab, in place
        route.locator('a[href="#plugin/stats/morning-report"]').click()
        expect(page.locator("#dash-morning")).to_be_visible()
        browser.close()


def _route_row_button(page, url, tid):
    row = page.locator(f'#rows tr[data-t="{tid}"]')
    expect(row).to_be_visible(timeout=15000)
    return row.locator("button[data-act-opt]").first


def test_an_app_link_opens_its_app_and_a_link_that_cannot_open_is_not_acked(tmp_path):
    build(tmp_path)
    with server(tmp_path, overrides={"BOARD_MORNING_GH": "0"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(url)
        expect(page.locator("#rows tr[data-t]").first).to_be_visible()
        patch = page.request.fetch(url + "/api/routes/morning-report", method="PATCH", headers={"Origin": url},
                                   data={"deep_link": "#app/settings/appearance"})
        assert patch.status == 200, patch.text()
        assert patch.json()["route"]["deepLink"] == "#app/settings/appearance", "an app link is kept as it is"
        tid = _run(page, url)["thread"]
        _route_row_button(page, url, tid).click()
        page.wait_for_function("document.body.dataset.mainView === 'settings'", timeout=10000)
        page.wait_for_function("() => fetch('/api/routes/morning-report').then(r => r.json())"
                               ".then(j => j.route.lastRun.acked === true)", timeout=10000)

        # a link to a plugin this page doesn't have opens nothing: the run is not acked and its thread stays open
        page.goto(url)
        expect(page.locator("#rows tr[data-t]").first).to_be_visible()
        patch = page.request.fetch(url + "/api/routes/morning-report", method="PATCH", headers={"Origin": url},
                                   data={"deep_link": "#plugin/no-such-plugin/tab"})
        assert patch.status == 200, patch.text()
        _run(page, url)
        _route_row_button(page, url, tid).click()
        page.wait_for_timeout(1500)
        got = page.request.get(url + "/api/routes/morning-report").json()["route"]["lastRun"]
        assert got["acked"] is False
        assert [s["status"] for s in got["stations"]][-1] == "waiting"
        assert page.request.get(url + "/api/state").json()["threads"][tid]["status"] == "need"
        browser.close()


def test_the_routes_tab_fits_a_phone(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    build(tmp_path)
    with server(tmp_path, overrides={"BOARD_MORNING_GH": "0"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
        page.goto(url)
        expect(page.locator("#rows tr[data-t]").first).to_be_visible()
        _run(page, url)
        _run(page, url)
        page.goto(url + "/#plugin/stats/routes")
        route = page.locator('#dash-routes [data-route="R-morning-report"]')
        expect(route.locator('tr[data-run="2"]')).to_be_visible(timeout=15000)
        route.scroll_into_view_if_needed()
        assert page.evaluate("document.documentElement.scrollWidth") <= 390, "the page does not widen"
        box = route.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390
        summary = route.locator('tr[data-run="2"] td').last
        sbox = summary.bounding_box()
        assert sbox is not None and sbox["width"] >= 250, f"the summary has room to read: {sbox}"
        assert sbox["x"] + sbox["width"] <= box["x"] + box["width"] + 1, "the summary stays inside its card"
        capture(page, [], "routes-tab-phone.png", "routes tab, phone")
        browser.close()
