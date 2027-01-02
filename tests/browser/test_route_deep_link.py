"""A recurring process's green button is a deep app link: run the morning report process on a live board, click
"view report" on its thread under needs you, and the stats canvas app opens on its morning report tab in place (no
dialog, no reply sent), the run is acked and the same thread settles into done; the next run reopens that same thread,
and the link in the address opens the tab too."""
import os
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ui_e2e import OUT, build, capture, server


def _run(page, url):
    r = page.request.post(url + "/api/processes/morning-report/run", data={}, headers={"Origin": url})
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
        capture(page, [], "process-needs-you.png", "morning report process under needs you")

        button.click()
        expect(page.locator("#dash")).to_be_visible()
        expect(page.locator('.stats-tabs [data-stab-go="morning"]')).to_have_attribute("aria-selected", "true")
        assert page.evaluate("location.hash") == "#plugin/stats/morning-report"   # the stats' own address
        expect(page.locator("#dash-morning")).to_be_visible()
        expect(page.locator("#mr-sum")).not_to_have_text("loading the report…", timeout=15000)
        assert page.evaluate("document.querySelectorAll('dialog[open]').length") == 0, "no pop-up"
        expect(page.locator("#dash-body")).to_be_hidden()
        capture(page, [], "process-deep-link-report.png", "stats canvas, morning report tab")

        # acked: the one thread is done, and no reply was sent to it
        page.wait_for_function("() => fetch('/api/processes/morning-report').then(r => r.json())"
                               ".then(j => j.process.lastRun.acked === true)", timeout=10000)
        state = page.request.get(url + "/api/state").json()
        assert state["threads"][tid]["status"] == "done"
        assert not [m for m in state["messages"] if m.get("thread") == tid and m.get("text") == "view report"]

        # another stats tab follows in the address; leaving the stats app drops the app link
        page.locator('.stats-tabs [data-stab-go="latency"]').click()
        assert page.evaluate("location.hash") == "#plugin/stats/latency"
        page.locator("#dash-open").click()
        expect(page.locator("#dash")).to_be_hidden()
        assert not page.evaluate("location.hash").startswith(("#app/", "#plugin/stats/"))

        # the next run lands on the same thread, back under needs you; the address alone opens the tab too
        assert _run(page, url)["thread"] == tid
        expect(row.locator("button[data-act-opt]", has_text="view report")).to_be_visible(timeout=15000)
        page.goto(url + "/#app/stats/morning-report")
        expect(page.locator("#dash-morning")).to_be_visible()
        expect(page.locator('.stats-tabs [data-stab-go="morning"]')).to_have_attribute("aria-selected", "true")
        browser.close()


def test_processes_tab_shows_each_route_with_its_stations_runs_and_kpis(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    build(tmp_path)
    with server(tmp_path, overrides={"BOARD_MORNING_GH": "0"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(url + "/#app/stats/processes")
        expect(page.locator('.stats-tabs [data-stab-go="processes"]')).to_have_attribute("aria-selected", "true")
        route = page.locator('#dash-processes [data-route="R-morning-report"]')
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
        tid = page.request.get(url + "/api/processes/morning-report").json()["process"]["thread"]
        expect(route.locator(f'a[data-goto="{tid}"]')).to_be_visible()
        assert page.evaluate("document.querySelectorAll('dialog[open]').length") == 0
        capture(page, [], "processes-tab.png", "stats canvas, processes tab")

        # the route's own deep link goes to the morning report tab, in place
        route.locator('a[href="#app/stats/morning-report"]').click()
        expect(page.locator("#dash-morning")).to_be_visible()
        browser.close()
