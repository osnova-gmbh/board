"""Live board (real ``server.py`` process, isolated data) with Playwright: the fleet and stats plugins stay unloaded
until first use, and plugin-declared routes mount only on the first request to their namespace.

- fresh board, federation and autoscale off: no federation or fleet module is loaded (fleet status), the stats
  modules are not loaded (stats status), and no plugin route is mounted
- the plugins app lists fleet and stats at 1440x900 and 390x844 with no console errors and no horizontal overflow,
  and rendering it loads neither
- opening the stats view loads the stats plugin; its actions answer over HTTP, concurrently, and refuse a bad period
- fleet: ``status``, ``nodes`` and the page's ``/api/fleet/threads`` load nothing; ``restart_federation`` loads
  federation on demand; an unknown action is a 400
- experiments: disabled and refused (409) by default, enabled from the plugins app, then hypothesis, setups,
  trajectories, compare and bad input over HTTP, stored in its data.json, loading no fleet code; after a restart of the
  server it is still enabled and its data still answers
- a drop-in plugin's declared routes: absent before the first request, 409 while disabled, 200 once enabled, refused
  without the board cookie, 409 again after it is disabled
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from test_ui_e2e import OUT, capture, server

ROUTE_PLUGIN = "route-probe"


def _drop_in(root: Path) -> None:
    """A drop-in plugin that declares two routes (copied from the template, so it follows the standard format)."""
    dest = root / "plugins" / ROUTE_PLUGIN
    shutil.copytree(ROOT / "plugins" / "template", dest)
    manifest = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
    manifest.update(id=ROUTE_PLUGIN, name="Route probe")
    (dest / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (dest / "plugin.py").write_text(textwrap.dedent('''
        from board import plugins

        class RouteProbe(plugins.BasePlugin):
            def routes(self):
                return [{"method": "GET", "path": "hello", "page_only": False,
                         "handler": lambda q: (200, {"hello": q.query.get("name", ["world"])[0]})},
                        {"method": "POST", "path": "echo", "handler": lambda q: (200, {"echo": q.body})}]

        def create_plugin():
            return RouteProbe()
    '''), encoding="utf-8")


def _watch(page, errors, tag):
    page.on("pageerror", lambda exc: errors.append(f"{tag} pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"{tag} console: {msg.text}") if msg.type == "error" else None)


def _get(page, path):
    r = page.request.get(path)
    return r.status, r.json()


def _post(page, path, body):
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(page.url))     # as the page's own fetch sends it
    r = page.request.post(path, data=json.dumps(body), headers={"Content-Type": "application/json", "Origin": origin})
    return r.status, r.json()


def _plugin(page, pid):
    st, body = _get(page, f"/api/plugins?id={pid}")
    assert st == 200, body
    return body["plugin"]


def _plugin_routes(page):
    st, body = _get(page, "/api/plugins/routes")
    assert st == 200, body
    return sorted((r["method"], r["path"]) for r in body["routes"] if r["owner"].startswith("plugin:"))


def _cookieless(url, method, path):
    host = urlsplit(url).netloc
    conn = HTTPConnection(host, timeout=15)
    try:
        conn.request(method, path, body=b"{}" if method == "POST" else None,
                     headers={"Host": host, "Origin": url, "Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def test_fleet_stats_and_plugin_routes_stay_lazy_on_a_live_board(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    _drop_in(tmp_path)
    shots: list[dict] = []
    with server(tmp_path, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []
        try:
            page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
            _watch(page, errors, "desktop")
            page.goto("/#ORCH")
            expect(page.locator("#view-plugins")).to_be_visible()

            # A fresh board with federation and autoscale off has loaded none of the fleet or stats code.
            fleet = _plugin(page, "fleet")
            assert fleet["enabled"] and fleet["status"]["loaded"] == [], fleet["status"]
            assert fleet["status"]["federation"] == {"running": False, "role": "off", "boardId": ""}
            assert fleet["card"]["headline"] == "federation off"
            stats = _plugin(page, "stats")
            assert stats["enabled"] and stats["status"] == {"ok": True, "loaded": False, "ready": False}, stats
            assert stats["card"]["headline"] == "not loaded yet"
            assert _plugin_routes(page) == []

            # The plugins app lists both; rendering it loads neither.
            page.locator("#view-plugins").click()
            app = page.locator("#plugins-view")
            expect(app).to_be_visible()
            app.locator('[data-cv-tab="installed"]').click()
            for pid in ("fleet", "stats"):
                expect(app.locator(f'.cv-row[data-plugin-id="{pid}"]').first).to_be_visible(timeout=15000)
            capture(page, shots, "lazy-plugins-desktop.png", "plugins app: fleet and stats listed, not loaded")
            assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
            assert _plugin(page, "fleet")["status"]["loaded"] == []
            assert _plugin(page, "stats")["status"]["loaded"] is False

            # Opening the stats view is the first use: it loads the stats plugin's modules.
            page.locator("#dash-open").click()
            expect(page.locator("#dash")).to_be_visible()
            page.wait_for_function("fetch('/api/plugins?id=stats').then(r=>r.json())"
                                   ".then(j=>j.plugin.status.loaded===true)", timeout=30000)
            capture(page, shots, "lazy-plugins-stats-view.png", "stats view after first use")
            st, body = _post(page, "/api/plugins/action", {"id": "stats", "action": "metrics", "params": {"period": "day"}})
            assert st == 200 and body["result"]["period"] == "day", body
            assert set(body["result"]) >= {"ready", "stale", "builtAt", "metrics", "scorecard", "progress"}
            st, body = _post(page, "/api/plugins/action", {"id": "stats", "action": "morning_report_tab", "params": {}})
            assert st == 200 and body["result"]["tab"] == "morning-report", body
            assert _post(page, "/api/plugins/action",
                         {"id": "stats", "action": "metrics", "params": {"period": "year"}})[0] == 400
            cookie = "; ".join(f"{c['name']}={c['value']}" for c in page.context.cookies())
            host = urlsplit(url).netloc

            def metrics(period):
                conn = HTTPConnection(host, timeout=60)
                try:
                    conn.request("POST", "/api/plugins/action",
                                 body=json.dumps({"id": "stats", "action": "metrics", "params": {"period": period}}),
                                 headers={"Host": host, "Origin": url, "Cookie": cookie,
                                          "Content-Type": "application/json"})
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read())["result"]["period"]
                finally:
                    conn.close()
            with ThreadPoolExecutor(8) as pool:
                got = list(pool.map(metrics, ["day", "week", "month", "week"] * 4))
            assert got == [(200, p) for p in ["day", "week", "month", "week"] * 4], got
            # The stats plugin's first use loaded no fleet code.
            assert _plugin(page, "fleet")["status"]["loaded"] == []

            # Experiments: off by default, refused while off, enabled from the plugins app, then its whole
            # hypothesis -> setups -> trajectories -> compare flow over HTTP, kept on disk, loading no fleet code.
            exp_file = tmp_path / "plugins" / "experiments" / "data.json"
            exp = _plugin(page, "experiments")
            assert exp["enabled"] is False and exp["defaultEnabled"] is False, exp
            assert not exp_file.exists(), "viewing a disabled plugin writes nothing"
            assert _post(page, "/api/plugins/action", {"id": "experiments", "action": "hypotheses"})[0] == 409
            page.locator("#view-plugins").click()
            app.locator('[data-cv-tab="available"]').click()
            row = app.locator('.cv-row[data-plugin-id="experiments"]')
            expect(row).to_be_visible(timeout=15000)
            with page.expect_response(lambda r: r.url.endswith("/api/plugins/toggle") and r.ok):
                row.locator("[data-cvp-toggle]").click()
            expect(page.locator("#cvp-status")).to_contain_text("experiments enabled")
            assert _plugin(page, "experiments")["enabled"] is True

            def exp_act(action, **params):
                st, body = _post(page, "/api/plugins/action", {"id": "experiments", "action": action, "params": params})
                return st, body.get("result", body)
            assert exp_act("hypothesis_add", id="H1", statement="Model B beats model A", metric="pass_rate")[0] == 200
            assert exp_act("setup_add", id="ma", kind="model", settings={"model": "a"})[0] == 200
            assert exp_act("setup_add", id="mb", kind="model", settings={"model": "b"})[0] == 200
            for passed, arm, cost in [(True, "A", 1.0), (False, "A", 1.0), (True, "B", 2.0), (True, "B", 2.0)]:
                st, body = exp_act("trajectory_record", hypothesis="H1", arm=arm, model="ma" if arm == "A" else "mb",
                                   passed=passed, turns=4, latency_s=2, cost_usd=cost, tokens=10, steps=["plan", "edit"])
                assert st == 200, body
            st, cmp = exp_act("compare", hypothesis="H1", baseline="A")
            assert st == 200 and cmp["baseline"] == "A", cmp
            assert (cmp["arms"]["A"]["pass_rate"], cmp["arms"]["B"]["pass_rate"], cmp["deltas"]["B"]["pass_rate"]) == \
                (0.5, 1.0, 0.5), cmp
            assert exp_act("hypothesis_update", id="H1", status="supported", notes="B wins")[0] == 200
            assert exp_act("hypothesis_add", id="H1", statement="again")[0] == 400           # duplicate id
            assert exp_act("trajectory_record", hypothesis="H1", arm="A", passed="yes")[0] == 400
            assert exp_act("trajectory_record", hypothesis="ghost", arm="A", passed=True)[0] == 400
            assert exp_act("setup_add", id="x", kind="planet")[0] == 400
            assert exp_act("explode")[0] == 400
            on_disk = json.loads(exp_file.read_text(encoding="utf-8"))
            assert on_disk["hypotheses"]["H1"]["status"] == "supported" and len(on_disk["trajectories"]) == 4
            exp = _plugin(page, "experiments")
            assert exp["status"]["trajectories"] == 4 and exp["card"]["headline"] == "1 hypotheses · 4 trajectories"
            assert _plugin(page, "fleet")["status"]["loaded"] == [], "experiments loaded no fleet code"
            app.locator('[data-cv-tab="installed"]').click()
            exp_row = app.locator('.cv-row[data-plugin-id="experiments"]')
            expect(exp_row).to_be_visible(timeout=15000)
            exp_row.scroll_into_view_if_needed()
            capture(page, shots, "lazy-plugins-experiments.png", "experiments enabled from the plugins app")

            # Fleet: status, nodes and the page's fleet rows read without loading anything while federation is off;
            # restarting federation is a real use and loads it, leaving it off as the settings say.
            st, body = _post(page, "/api/plugins/action", {"id": "fleet", "action": "status"})
            assert st == 200 and body["result"]["loaded"] == [], body
            off = {"role": "off", "nodes": [], "threads": []}
            assert _post(page, "/api/plugins/action", {"id": "fleet", "action": "nodes"})[1]["result"] == off
            assert _get(page, "/api/fleet/threads") == (200, off)
            assert _plugin(page, "fleet")["status"]["loaded"] == []
            st, body = _post(page, "/api/plugins/action", {"id": "fleet", "action": "restart_federation"})
            assert st == 200 and body["result"]["queued"] == "restart_federation", body
            page.wait_for_function("fetch('/api/plugins?id=fleet').then(r=>r.json())"
                                   ".then(j=>j.plugin.status.loaded.includes('federation'))", timeout=30000)
            assert _plugin(page, "fleet")["status"]["federation"]["running"] is False
            assert _get(page, "/api/fleet/threads") == (200, off)
            assert _post(page, "/api/plugins/action", {"id": "fleet", "action": "explode"})[0] == 400

            # Plugin-declared routes mount on the first request to their namespace and follow the enable state.
            assert _plugin(page, ROUTE_PLUGIN)["enabled"] is False
            assert _plugin_routes(page) == []
            assert _get(page, f"/api/plugin/{ROUTE_PLUGIN}/hello") == (409, {"error": f"plugin {ROUTE_PLUGIN} is disabled"})
            assert _plugin_routes(page) == [("GET", f"/api/plugin/{ROUTE_PLUGIN}/hello"),
                                            ("POST", f"/api/plugin/{ROUTE_PLUGIN}/echo")]
            assert _post(page, "/api/plugins/toggle", {"id": ROUTE_PLUGIN, "enabled": True})[0] == 200
            assert _get(page, f"/api/plugin/{ROUTE_PLUGIN}/hello?name=ada") == (200, {"hello": "ada"})
            assert _post(page, f"/api/plugin/{ROUTE_PLUGIN}/echo", {"k": "v"}) == (200, {"echo": {"k": "v"}})
            assert _cookieless(url, "POST", f"/api/plugin/{ROUTE_PLUGIN}/echo") == 403
            assert _get(page, f"/api/plugin/{ROUTE_PLUGIN}/missing")[0] == 404
            assert _get(page, "/api/plugin/stats/anything")[0] == 404          # stats declares no routes
            assert _post(page, "/api/plugins/toggle", {"id": ROUTE_PLUGIN, "enabled": False})[0] == 200
            assert _get(page, f"/api/plugin/{ROUTE_PLUGIN}/hello")[0] == 409

            # Phone width: the plugins app still lists both, with no overflow.
            phone = browser.new_page(base_url=url, viewport={"width": 390, "height": 844})
            _watch(phone, errors, "phone")
            phone.goto("/#ORCH")
            phone.locator("#view-plugins").click()
            papp = phone.locator("#plugins-view")
            expect(papp).to_be_visible()
            papp.locator('[data-cv-tab="installed"]').click()
            for pid in ("fleet", "stats"):
                expect(papp.locator(f'.cv-row[data-plugin-id="{pid}"]').first).to_be_visible(timeout=15000)
            papp.locator('.cv-row[data-plugin-id="fleet"]').first.scroll_into_view_if_needed()
            capture(phone, shots, "lazy-plugins-phone.png", "plugins app on a phone")
            assert phone.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
            assert errors == [], errors
        finally:
            browser.close()


def test_experiments_state_and_data_survive_a_board_restart(tmp_path):
    with server(tmp_path, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        try:
            page = browser.new_page(base_url=url)
            page.goto("/#ORCH")
            assert _post(page, "/api/plugins/toggle", {"id": "experiments", "enabled": True})[0] == 200
            assert _post(page, "/api/plugins/action", {"id": "experiments", "action": "hypothesis_add",
                                                       "params": {"id": "H9", "statement": "kept"}})[0] == 200
        finally:
            browser.close()
    with server(tmp_path, reset=False, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        try:
            page = browser.new_page(base_url=url)
            page.goto("/#ORCH")
            assert _plugin(page, "experiments")["enabled"] is True
            st, body = _post(page, "/api/plugins/action", {"id": "experiments", "action": "hypotheses", "params": {}})
            assert st == 200 and [h["id"] for h in body["result"]["hypotheses"]] == ["H9"], body
            assert _plugin(page, "fleet")["status"]["loaded"] == []
        finally:
            browser.close()
