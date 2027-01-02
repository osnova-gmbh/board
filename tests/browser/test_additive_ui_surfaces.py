"""Real-server Playwright verification for additive Phase B UI surfaces and visual defect fixes:
- Settings -> Plugins tab (list, toggle, reload, graceful install 404)
- Limits & Safety + Stats compaction telemetry (GET /api/usage) & Supervisor Handover status/check
- Left-rail header has no session / attach, cards or engine buttons; their backend endpoints still answer 200
- Orchestrator Super mode pill, Scoped Orchestrators + Retire
- Mobile 390x844 Quota table readability inside .sc-scroll with 0px page overflow
- Long thread title composer placeholder truncation without bottom-border clipping
- Welcome / done cards rendered with inline editorial SVGs and zero raw Unicode emoji glyphs
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from test_ui_e2e import OUT, capture, server

CLAUDE_SID = "11111111-2222-4333-8444-555555555555"
CODEX_SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
LONG_TITLE = (
    "Audit and harden multi-orchestrator routing, scoped threads, session attach, "
    "and redacted result cards across every viewport"
)


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def _seed_board(data: Path) -> None:
    now = time.time()
    work = data / "work"
    work.mkdir(parents=True, exist_ok=True)
    db = SqliteBoardStore(data / "board.db")
    db.write_state({
        "threads": {
            "ORCH": {
                "id": "ORCH",
                "title": "orchestrator",
                "driver": "board",
                "engine": "claude",
                "run": "idle",
                "status": "need",
                "cwd": str(work),
            },
            "T42": {
                "id": "T42",
                "uuid": "00000000-0000-4000-8000-000000000042",
                "kind": "work",
                "driver": "board",
                "engine": "claude",
                "ccid": CLAUDE_SID,
                "run": "idle",
                "status": "need",
                "title": LONG_TITLE,
                "goal": "Verify quiet additive UI drawers and composer truncation",
                "cwd": str(work),
                "updated": _stamp(now),
            },
            "T43": {
                "id": "T43",
                "uuid": "00000000-0000-4000-8000-000000000043",
                "kind": "work",
                "driver": "board",
                "engine": "codex",
                "ccid": CODEX_SID,
                "run": "idle",
                "status": "done",
                "outcome": "closed",
                "title": "Finished task with clean done card",
                "done": "All checks passed.",
                "cwd": str(work),
                "updated": _stamp(now),
            },
        },
        "messages": [],
        "permissions": [],
        "quota": {
            "claude": {
                "five_hour": {
                    "window": "five_hour",
                    "used": 97.0,
                    "resets": _stamp(now + 3 * 3600),
                    "at": _stamp(now),
                    "status": "allowed_warning",
                    "basis": "subscription_allowance",
                },
            },
            "codex": {
                "primary": {
                    "window": "primary",
                    "used": 24.5,
                    "resets": _stamp(now + 2 * 3600),
                    "at": _stamp(now),
                    "status": "",
                    "basis": "subscription_allowance",
                },
            },
            "pi": {
                "primary": {
                    "window": "primary",
                    "used": 85.0,
                    "resets": "",
                    "at": _stamp(now),
                    "status": "",
                    "basis": "subscription_allowance",
                },
            },
        },
        "accounts": {
            "antigravity": {"until": _stamp(now + 5 * 3600), "why": "usage limit"},
        },
    })
    db.upsert_result_card({
        "card_id": "rc-t42-xss-check",
        "thread_id": "T42",
        "turn_id": "turn-1",
        "kind": "escalation",
        "title": '<img src=x onerror="window.__xss=1"> Release verification',
        "summary": "Ready to settle <script>window.__xss=2</script> with redacted evidence.",
        "status": "open",
        "artifacts": [
            {"kind": "link", "label": "safe report", "ref": "https://example.com/report"},
            {"kind": "link", "label": "bad link", "ref": "javascript:alert(1)"},
        ],
        "actions": [
            {"id": "approve_release", "label": "Approve", "rec": True},
        ],
        "created_at": _stamp(now),
    })
    db.upsert_result_card({
        "card_id": "rc-t42-mobile-check",
        "thread_id": "T42",
        "turn_id": "turn-2",
        "kind": "review",
        "title": "Mobile drawer layout verification",
        "summary": "Open card kept available for 390x844 drawer inspection.",
        "status": "open",
        "artifacts": [
            {"kind": "link", "label": "preview", "ref": "https://example.com/mobile"},
        ],
        "actions": [
            {"id": "approve_mobile", "label": "Approve", "rec": True},
        ],
        "created_at": _stamp(now + 1),
    })


def _launch_browser(pw):
    return pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))


def _context_opts(url: str, width: int, height: int) -> dict:
    opts: dict = {"base_url": url, "viewport": {"width": width, "height": height}}
    if os.getenv("BOARD_RECORD_UAT") == "1":
        opts["record_video_dir"] = str(OUT)
        opts["record_video_size"] = {"width": width, "height": height}
    return opts


DECLUTTERED = ("#attachkey", "#cardskey", "#enginekey", "#panel-attach-drawer", "#panel-cards-drawer")


def _assert_rail_decluttered(page) -> None:
    for sel in DECLUTTERED:
        assert page.locator(sel).count() == 0, sel


def _api(page, method: str, path: str, body: dict | None = None) -> dict:
    return page.evaluate(
        """async ([method, path, body]) => {
            const r = await fetch(path, {method, headers: {'Content-Type': 'application/json'},
              body: body ? JSON.stringify(body) : undefined});
            return {status: r.status, body: await r.json()};
        }""",
        [method, path, body],
    )


def _assert_attach_and_cards_apis(page, card_id: str, *, settle: bool) -> None:
    attach = _api(page, "GET", "/api/session-attach?thread=T42")
    assert attach["status"] == 200, attach
    assert attach["body"]["session_id"] == CLAUDE_SID, attach
    cards = _api(page, "GET", "/api/threads/T42/cards")
    assert cards["status"] == 200, cards
    assert card_id in {c["card_id"] for c in cards["body"]["cards"]}, cards
    if settle:
        res = _api(page, "POST", f"/api/cards/{card_id}/settle", {"action_id": "settle", "status": "settled", "note": ""})
        assert res["status"] == 200, res
        assert res["body"]["card"]["settlement"]["action_id"] == "settle", res


def test_additive_ui_surfaces_live_desktop_and_mobile(tmp_path):
    """Exercise all 5 additive surfaces and 3 defect fixes at 1440x900 and 390x844 with 0 console/page errors and 0px overflow."""
    OUT.mkdir(parents=True, exist_ok=True)
    _seed_board(tmp_path)

    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = _launch_browser(pw)
        errors: list[str] = []

        # --- Desktop 1440x900 ---
        context = browser.new_context(**_context_opts(url, 1440, 900))
        page = context.new_page()
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
        page.on("console", lambda msg: errors.append(f"console: {msg.text}") if msg.type == "error" else None)

        page.goto("/#T42")
        expect(page.locator("#panel-meta")).to_be_visible(timeout=20000)

        # Defect 7: welcome card uses inline editorial SVGs, zero high-codepoint emojis.
        welcome = page.locator(".screen.welcome")
        expect(welcome).to_be_visible()
        welcome_text = welcome.inner_text()
        assert "welcome to T42" in welcome_text
        assert not any(ord(ch) >= 0x1F000 or ch == "\u2705" for ch in welcome_text), welcome_text
        ico_box = welcome.locator("svg.sc-ico").first.bounding_box()
        assert ico_box and ico_box["width"] >= 12 and ico_box["height"] >= 12, ico_box

        # Defect 6: long thread title in #msg placeholder is truncated with ellipsis and never clips vertically.
        ph = page.locator("#msg").get_attribute("placeholder") or ""
        assert ph.startswith("write to T42 · ") and ph.endswith("…") and len(ph) <= 60, ph
        clip_check = page.locator("#msg").evaluate(
            "el => ({ch: el.clientHeight, sh: el.scrollHeight, h: el.getBoundingClientRect().height})"
        )
        assert clip_check["sh"] <= clip_check["ch"] + 2, clip_check

        # The session / attach and cards buttons and drawers are gone from the rail; their endpoints still answer.
        _assert_rail_decluttered(page)
        _assert_attach_and_cards_apis(page, "rc-t42-xss-check", settle=True)
        assert page.evaluate("window.__xss || 0") == 0
        page.screenshot(path=OUT / "phase-b-rail-desktop-1440.png", animations="disabled")

        # Check done screen (T43) also has no emoji tofu boxes.
        page.locator('.tab[data-f="done"]').click()
        page.locator('#rows tr[data-t="T43"]').click()
        done_card = page.locator(".screen.done")
        expect(done_card).to_be_visible()
        done_text = done_card.inner_text()
        assert not any(ord(ch) >= 0x1F000 or ch == "\u2705" for ch in done_text), done_text

        # Surface 4a & 4b: Orchestrator header Super mode pill + Scoped Orchestrators + Retire.
        spawn_json = page.evaluate(
            """async () => {
                const r = await fetch('/api/orchestrators/spawn', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({scope_thread_ids: ['T42'], summary: 'Phase B batch'}),
                });
                return {ok: r.ok, status: r.status, body: await r.json()};
            }"""
        )
        assert spawn_json["ok"], spawn_json
        spawned_id = spawn_json["body"]["orchestrator"]["orch_id"]

        page.locator('.tab[data-f="all"]').click()
        page.locator('#rows tr[data-t="ORCH"]').click()
        super_pill = page.locator("#supermode-pill")
        expect(super_pill).to_be_visible()
        _assert_rail_decluttered(page)
        expect(super_pill).to_have_text("super: shadow")
        # Dismissing confirmation before shadow -> active keeps Super in shadow mode.
        dismissed_dialogs: list[str] = []
        page.once("dialog", lambda d: (dismissed_dialogs.append(d.message), d.dismiss()))
        super_pill.click()
        assert dismissed_dialogs and "active mode" in dismissed_dialogs[0]
        expect(super_pill).to_have_text("super: shadow")
        assert page.request.get("/api/super/feed").json()["mode"] == "shadow"
        # Accepting confirmation switches shadow -> active.
        page.once("dialog", lambda d: d.accept())
        with page.expect_response(lambda r: r.url.endswith("/api/super/mode") and r.ok):
            super_pill.click()
        expect(super_pill).to_have_text("super: active")
        expect(super_pill).to_have_attribute("aria-pressed", "true")
        # Switching active -> shadow requires no confirmation dialog.
        with page.expect_response(lambda r: r.url.endswith("/api/super/mode") and r.ok):
            super_pill.click()
        expect(super_pill).to_have_text("super: shadow")

        # Force a Super digest tick so the feed is deterministically populated before opening the drawer.
        tick_json = page.evaluate(
            """async () => {
                const r = await fetch('/api/super/tick', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({force_digest: true}),
                });
                return {ok: r.ok, status: r.status, body: await r.json()};
            }"""
        )
        assert tick_json["ok"], tick_json

        orch_btn = page.locator("#orchdrawer-key")
        with page.expect_response(lambda r: "/api/orchestrators" in r.url and r.ok):
            orch_btn.click()
        orch_drawer = page.locator("#panel-orch-drawer")
        expect(orch_drawer).to_be_visible()
        # Unconditionally verify the first Super feed item's title and message appear in the drawer.
        feed_data = page.request.get("/api/super/feed?limit=4").json()
        assert feed_data.get("feed"), feed_data
        first_item = feed_data["feed"][0]
        assert first_item.get("title") and first_item.get("message"), first_item
        expect(orch_drawer).to_contain_text(first_item["title"])
        expect(orch_drawer).to_contain_text(first_item["message"])
        expect(orch_drawer.locator(f'[data-orch-row="{spawned_id}"]')).to_be_visible()
        retire_btn = orch_drawer.locator(f'[data-retire-orch="{spawned_id}"]')
        expect(retire_btn).to_be_visible()
        page.screenshot(path=OUT / "phase-b-orch-desktop-1440.png", animations="disabled")
        with page.expect_response(lambda r: f"/api/orchestrators/{spawned_id}/retire" in r.url and r.ok):
            retire_btn.click()
        expect(orch_drawer.locator(f'[data-orch-row="{spawned_id}"]')).to_contain_text("retired")
        expect(orch_drawer.locator(f'[data-retire-orch="{spawned_id}"]')).to_have_count(0)

        # Surface 1: Settings -> Plugins tab (list, toggle, reload).
        page.locator("#menu-btn").click()
        page.get_by_role("menuitem", name="Settings", exact=True).click()
        expect(page.locator("#who")).to_be_visible()
        # Surface 2a: Limits & Safety has Compaction telemetry + Supervisor Handover card.
        page.locator('#who [data-settings-tab="Limits & Safety"]').click()
        expect(page.locator("#settings-limits [data-compaction-telemetry]")).to_be_visible()
        expect(page.locator("#settings-limits [data-supervisor-handover]")).to_be_visible()

        with page.expect_response(lambda r: r.url.endswith("/api/plugins") and r.ok):
            page.locator('#who [data-settings-tab="Plugins"]').click()
        plugins_panel = page.locator("#settings-plugins")
        expect(plugins_panel).to_be_visible()
        expect(plugins_panel.locator('[data-plugin-id="storage-manager"]')).to_be_visible()
        toggle = plugins_panel.locator('[data-plugin-toggle="storage-manager"]')
        was_checked = toggle.is_checked()
        with page.expect_response(lambda r: r.url.endswith("/api/plugins/toggle") and r.ok):
            toggle.click()
        expect(plugins_panel.locator('[data-plugin-toggle="storage-manager"]')).to_be_checked(checked=not was_checked)
        with page.expect_response(lambda r: r.url.endswith("/api/plugins/reload") and r.ok):
            plugins_panel.locator("#plugins-reload").click()
        expect(plugins_panel.locator("#plugins-status")).to_contain_text("Reloaded plugins")
        # rendered like every other board button (lowercase), not like the handover card it borrows its header from
        expect(plugins_panel.locator("#plugins-reload")).to_have_css("text-transform", "lowercase")
        page.screenshot(path=OUT / "phase-b-plugins-desktop-1440.png", animations="disabled")
        page.locator("#who-x").click()

        # Surface 2b: Stats view compaction telemetry + Supervisor Handover card + desktop 0px overflow.
        with page.expect_response(lambda r: r.url.split("?", 1)[0].endswith("/api/quota") and r.ok):
            page.locator("#dash-open").click()
        expect(page.locator('[data-cy="compaction"]')).to_be_visible(timeout=20000)
        expect(page.locator("#dash-handover [data-supervisor-handover]")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
            page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
        )
        page.screenshot(path=OUT / "phase-b-stats-desktop-1440.png", full_page=True, animations="disabled")
        context.close()

        # --- Mobile 390x844 ---
        m_context = browser.new_context(**_context_opts(url, 390, 844))
        mpage = m_context.new_page()
        mpage.add_init_script("localStorage.setItem('board.view', 'chat')")
        mpage.on("pageerror", lambda exc: errors.append(f"mobile pageerror: {exc}"))
        mpage.on("console", lambda msg: errors.append(f"mobile console: {msg.text}") if msg.type == "error" else None)

        mpage.goto("/#T42")
        expect(mpage.locator("#panel-meta")).to_be_visible(timeout=20000)
        assert mpage.evaluate("document.documentElement.scrollWidth <= 390")

        # Mobile composer placeholder truncation + welcome card screenshot.
        mpage.screenshot(path=OUT / "phase-b-mobile-welcome-390.png", animations="disabled")

        # Mobile rail has no session / attach, cards or engine buttons; the cards endpoint still answers.
        _assert_rail_decluttered(mpage)
        _assert_attach_and_cards_apis(mpage, "rc-t42-mobile-check", settle=False)
        assert mpage.evaluate("document.documentElement.scrollWidth <= 390")
        mpage.screenshot(path=OUT / "phase-b-rail-mobile-390.png", animations="disabled")

        # Mobile Orchestrator drawer feed screenshot.
        mpage.goto("/#ORCH")
        expect(mpage.locator("#orchdrawer-key")).to_be_visible(timeout=20000)
        _assert_rail_decluttered(mpage)
        with mpage.expect_response(lambda r: "/api/orchestrators" in r.url and r.ok):
            mpage.locator("#orchdrawer-key").click()
        m_orch = mpage.locator("#panel-orch-drawer")
        expect(m_orch).to_be_visible()
        expect(m_orch).to_contain_text(first_item["title"])
        expect(m_orch).to_contain_text(first_item["message"])
        assert mpage.evaluate("document.documentElement.scrollWidth <= 390")
        mpage.screenshot(path=OUT / "phase-b-orch-mobile-390.png", animations="disabled")
        mpage.goto("/#T42")
        expect(mpage.locator("#panel-meta")).to_be_visible(timeout=20000)

        # Mobile Settings tabs: all 5 tabs fit within 390px viewport width.
        mpage.locator("#menu-btn").click()
        mpage.get_by_role("menuitem", name="Settings", exact=True).click()
        expect(mpage.locator("#who")).to_be_visible()
        for tab_btn in mpage.locator("#who .settings-tabs button").all():
            rect = tab_btn.bounding_box()
            assert rect and rect["x"] >= 0 and rect["x"] + rect["width"] <= 390, rect
        mpage.locator('#who [data-settings-tab="Plugins"]').click()
        expect(mpage.locator('#settings-plugins [data-plugin-id="storage-manager"]')).to_be_visible()
        mpage.screenshot(path=OUT / "phase-b-mobile-plugins-390.png", animations="disabled")
        mpage.locator("#who-x").click()

        # Defect 5: Mobile 390x844 Quota table readability inside .sc-scroll with 0px page overflow.
        with mpage.expect_response(lambda r: r.url.split("?", 1)[0].endswith("/api/quota") and r.ok):
            mpage.locator("#dash-open").click()
        quota_sec = mpage.locator('[data-cy="quota"]')
        expect(quota_sec.locator(".cy-quota")).to_be_visible(timeout=20000)
        quota_sec.scroll_into_view_if_needed()
        assert mpage.evaluate("document.documentElement.scrollWidth <= 390"), (
            mpage.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
        )
        scroll_box = quota_sec.locator(".sc-scroll").bounding_box()
        assert scroll_box and scroll_box["x"] >= 0 and scroll_box["x"] + scroll_box["width"] <= 390, scroll_box
        # Ensure Used and Next expected reset cells are visible/reachable inside .sc-scroll without clipping.
        claude_row = quota_sec.locator('[data-cy-account="claude"] td')
        expect(claude_row.nth(2)).to_contain_text("97%")
        expect(claude_row.nth(3)).to_contain_text("UTC")
        quota_metrics = quota_sec.locator(".sc-scroll").evaluate(
            """el => {
                const t = el.querySelector('.cy-quota');
                const td3 = t.querySelector('[data-cy-account="claude"] td:nth-child(3)').getBoundingClientRect();
                const td4 = t.querySelector('[data-cy-account="claude"] td:nth-child(4)').getBoundingClientRect();
                const r = el.getBoundingClientRect();
                return {
                    scrollWidth: el.scrollWidth,
                    clientWidth: el.clientWidth,
                    td3Width: td3.width,
                    td4Width: td4.width,
                    td4RightVsScroll: td4.right - r.left,
                };
            }"""
        )
        assert quota_metrics["td3Width"] >= 60, quota_metrics
        assert quota_metrics["td4Width"] >= 90, quota_metrics
        assert quota_metrics["td4RightVsScroll"] <= quota_metrics["clientWidth"] + 1, quota_metrics
        quota_sec.screenshot(path=OUT / "phase-b-mobile-quota-390.png", animations="disabled")

        m_context.close()
        browser.close()
        assert not errors, f"Unexpected console/page errors: {errors}"


def test_rolling_endpoints_and_xss_scheme_rejection(tmp_path):
    """Verify rolling endpoints (compaction telemetry, supervisor handover, plugin install 404/200) and unsafe URI rejection."""
    _seed_board(tmp_path)

    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        pageerrors: list[str] = []
        page.on("pageerror", lambda exc: pageerrors.append(str(exc)))

        # Intercept /api/usage to inject data.compaction payload (rolling schema from board/compaction.py).
        def handle_usage(route):
            resp = route.fetch()
            body = resp.json()
            body["compaction"] = {
                "totals": {
                    "compactions": 3,
                    "ok": 2,
                    "failed": 1,
                    "warm": 2,
                    "cold": 1,
                    "overhead_tokens": {"total": 47000},
                    "overhead_usd": 0.42,
                    "compaction_token_share": 0.235,
                    "compaction_output_share": 0.142,
                },
                "by_arm": [
                    {
                        "arm": "E-004:boundary",
                        "compactions": 3,
                        "ok": 2,
                        "warm": 2,
                        "cold": 1,
                        "overhead_tokens": {"total": 47000},
                        "overhead_usd": 0.42,
                        "compaction_token_share": 0.235,
                    }
                ],
            }
            route.fulfill(response=resp, body=json.dumps(body), content_type="application/json")

        page.route("**/api/usage", handle_usage)

        # Intercept /api/supervisor/handover and /check to verify 200 rendering + XSS safety.
        page.route(
            "**/api/supervisor/handover",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "active_engine": "claude",
                    "threshold_pct": 5.0,
                    "order": ["claude", "codex"],
                    "decision": {
                        "trigger": False,
                        "from_engine": "claude",
                        "to_engine": None,
                        "reason": "42% remaining is above the 5% threshold",
                        "remaining_pct": 42.0,
                        "next_allowed_at": None,
                    },
                }),
            ),
        )
        page.route(
            "**/api/supervisor/handover/check",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "active_engine": "claude",
                    "threshold_pct": 5.0,
                    "order": ["claude", "codex"],
                    "decision": {
                        "trigger": True,
                        "from_engine": "claude",
                        "to_engine": "codex",
                        "reason": "claude at 3% remaining: hand over to codex",
                        "remaining_pct": 3.0,
                        "next_allowed_at": None,
                    },
                    "brief": "# Supervisor handover: Board 2\n<script>window.__xss=9</script>",
                }),
            ),
        )

        page.goto("/#T42")
        expect(page.locator("#panel-meta")).to_be_visible(timeout=20000)

        # The attach drawer is gone from both the work thread and the orchestrator; the endpoint still answers.
        _assert_rail_decluttered(page)
        attach = _api(page, "GET", "/api/session-attach?thread=T42")
        assert attach["status"] == 200 and attach["body"]["session_id"] == CLAUDE_SID, attach
        page.goto("/#ORCH")
        expect(page.locator("#orchdrawer-key")).to_be_visible(timeout=20000)
        _assert_rail_decluttered(page)
        page.goto("/#T42")
        expect(page.locator("#panel-meta")).to_be_visible(timeout=20000)

        # Open Settings -> Limits & Safety: verify compaction telemetry & handover status/check.
        page.locator("#menu-btn").click()
        page.get_by_role("menuitem", name="Settings", exact=True).click()
        page.locator('#who [data-settings-tab="Limits & Safety"]').click()
        comp = page.locator("#settings-limits [data-compaction-telemetry]")
        expect(comp).to_contain_text("3 compactions (2 ok, 1 failed)")
        expect(comp).to_contain_text("23.5%")
        expect(comp).to_contain_text("E-004:boundary")

        ho = page.locator("#settings-limits [data-supervisor-handover]")
        ho.locator("[data-handover-refresh]").click()
        expect(ho).to_contain_text("standing by")
        expect(ho).to_contain_text("42% remaining")
        ho.locator("[data-handover-check]").click()
        expect(ho).to_contain_text("handover ready")
        expect(ho).to_contain_text("next: codex")

        # Open Plugins tab & submit install form against live POST /api/plugins/install (missing source -> 400).
        page.locator('#who [data-settings-tab="Plugins"]').click()
        expect(page.locator("#plugin-install-form")).to_be_visible()
        page.locator("#plugin-install-spec").fill("example-plugin")
        page.locator("#plugin-install-btn").click()
        expect(page.locator("#plugin-install-status")).to_contain_text("plugin source not found")

        # Also verify graceful 404 handling on older servers without /api/plugins/install.
        page.route(
            "**/api/plugins/install",
            lambda route: route.fulfill(
                status=404,
                content_type="application/json",
                body=json.dumps({"error": "not found"}),
            ),
        )
        page.locator("#plugin-install-btn").click()
        expect(page.locator("#plugin-install-status")).to_contain_text("not enabled on this server yet")

        assert page.evaluate("window.__xss || 0") == 0
        assert not pageerrors, pageerrors
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_plugin_install_draft_survives_reload_and_clears_on_install(tmp_path, width):
    """Install from disk through the real page, then check persistence after restart."""
    # Import the plugin host only after collection, when board data is isolated.
    from board.plugins.builtin.manifests import BUILTIN_SPECS

    _seed_board(tmp_path)
    # Importing manifests opens the plugin host's store. Keep it out of the test process and the live board.
    builtin_ids = json.loads(subprocess.check_output(
        [sys.executable, "-c", "import json; from board.plugins.builtin.manifests import BUILTIN_SPECS; "
         "print(json.dumps(sorted(BUILTIN_SPECS)))"],
        cwd=ROOT, env=dict(os.environ, BOARD_DATA=str(tmp_path / "manifest-data")), timeout=30,
    ))
    source = tmp_path / "sample"
    source.mkdir()
    manifest = {"id": "sample", "name": "Sample", "version": "1.0.0",
                "description": "Browser integration", "entry": "plugin.py:create_plugin"}
    (source / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (source / "plugin.py").write_text(
        "from board.plugins import BasePlugin\ndef create_plugin(): return BasePlugin()\n", encoding="utf-8")
    screenshots = []
    with sync_playwright() as pw:
        start = time.monotonic()
        with server(tmp_path) as (url, _):
            print(f"Board ready at {url} within {time.monotonic() - start:.3f}s")
            browser = _launch_browser(pw)
            context = browser.new_context(**_context_opts(url, width, 900 if width == 1440 else 844))
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.goto("/#T42")
            page.locator("#menu-btn").click()
            page.get_by_role("menuitem", name="Settings", exact=True).click()
            with page.expect_response(lambda r: r.url.endswith("/api/plugins")) as response:
                page.locator('#who [data-settings-tab="Plugins"]').click()
            assert response.value.ok
            rows = response.value.json()["plugins"]
            assert set(builtin_ids) <= {row["id"] for row in rows}
            panel = page.locator("#settings-plugins")
            expect(panel.locator("[data-plugin-id]")).to_have_count(len(rows))
            for row in rows:
                card = panel.locator(f'[data-plugin-id="{row["id"]}"]')
                expect(card.locator("strong")).to_have_text(row["name"])
                expect(card.get_by_role("checkbox")).to_be_checked(checked=row["enabled"])
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            capture(page, screenshots, f"plugins-{width}.png", "plugins")

            spec = page.locator("#plugin-install-spec")
            spec.fill(str(source))
            with page.expect_response(lambda r: r.url.endswith("/api/plugins/reload") and r.ok):
                page.locator("#plugins-reload").click()
            expect(page.locator("#plugins-status")).to_contain_text("Reloaded plugins")
            expect(spec).to_have_value(str(source))
            with page.expect_response(lambda r: r.url.endswith("/api/plugins/install")) as install:
                page.locator("#plugin-install-btn").click()
            assert install.value.ok, install.value.text()
            expect(page.locator("#plugin-install-status")).to_contain_text("Installed Sample")
            expect(spec).to_have_value("")
            toggle = panel.locator('[data-plugin-toggle="sample"]')
            expect(toggle).not_to_be_checked()
            with page.expect_response(lambda r: r.url.endswith("/api/plugins") and r.ok):
                toggle.click()
            expect(toggle).to_be_checked()
            expect(toggle).to_be_enabled()
            toggle.scroll_into_view_if_needed()
            capture(page, screenshots, f"installed-{width}.png", "installed")
            assert json.loads((tmp_path / "settings.json").read_text())["plugins"]["sample"]["enabled"]
            assert (tmp_path / "plugins/sample/plugin.json").is_file()
            assert not errors, errors
            context.close()
            browser.close()

    with server(tmp_path, reset=False) as (url, _), sync_playwright() as pw:
        api = pw.request.new_context(base_url=url)
        api.get("/")
        result = api.get("/api/plugins?id=sample")
        assert result.ok, result.text()
        assert result.json()["plugin"]["id"] == "sample"
        assert result.json()["plugin"]["enabled"]
        api.dispose()
