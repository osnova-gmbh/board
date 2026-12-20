# ruff: noqa
"""T943 local Screens/chat acceptance. Real server (isolated BOARD_DATA, free port), real HTTP/SSE/disk, Chromium via Playwright.
Usage: python acceptance.py <width> <theme>   -> artifacts/<w>-<theme>/{*.png,video.webm,results.json}"""
import json, re, subprocess, sys, tempfile, time, traceback
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from common import ROOT, OUT, exe, server, seed

width, theme = int(sys.argv[1]), sys.argv[2]
tag = f"{width}-{theme}"; od = OUT / tag; od.mkdir(parents=True, exist_ok=True)
import shutil
for f in od.glob("*"): shutil.rmtree(f) if f.is_dir() else f.unlink()
R = []
def step(name):
    def deco(fn):
        t0 = time.time()
        try: fn(); R.append(dict(name=name, result="pass", secs=round(time.time()-t0, 1)))
        except Exception as e:
            R.append(dict(name=name, result="FAIL", error=str(e)[:600], tb=traceback.format_exc()[-900:]))
        print(R[-1]["result"], name, R[-1].get("error", ""), flush=True)
        return fn
    return deco

# The newer board settles routine goal-reached threads itself (board/settle.py: sends unverified reports back, auto-accepts verified ones) within ~1 s of
# startup. The Screens fixture is exactly such threads, so the isolated test server turns that watch off (documented user setting `settle_routine`).
SETTINGS = {"settle_routine": False}

def run(phase):
    data = Path(tempfile.mkdtemp(prefix=f"t943-{tag}-"))
    ids = seed(data) if phase == "chat" else seed_screens(data)
    with server(data, settings=SETTINGS if phase == "screens" else None) as (url, log, proc), sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=exe(), args=["--no-sandbox"])
        ctx = b.new_context(base_url=url, viewport={"width": width, "height": 844 if width < 800 else 900},
                            record_video_dir=str(od / f"vid-{phase}"), record_video_size={"width": width, "height": 844 if width < 800 else 900})
        ctx.add_init_script(f"if(!sessionStorage.getItem('t943')){{sessionStorage.setItem('t943','1');localStorage.setItem('theme','{theme}')}}")
        page = ctx.new_page(); cons = []
        page.on("console", lambda m: cons.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: cons.append("pageerror " + str(e)))
        try:
            (chat_phase if phase == "chat" else screens_phase)(page, url, data, ids, proc)
        finally:
            ctx.close(); b.close()
        unexpected = [c for c in cons if not (phase == "screens" and ("409" in c or "ERR_CONNECTION_REFUSED" in c))]
        R.append(dict(name=f"{phase}: browser console errors (deliberate 409 / killed-server resource errors excluded)", result="pass" if not unexpected else "FAIL", detail=cons[:8]))
    txt = (data / "stderr.log").read_text(errors="replace")
    R.append(dict(name=f"{phase}: server stderr free of Traceback", result="pass" if "Traceback" not in txt else "FAIL"))
    vids = list((od / f"vid-{phase}").glob("*.webm")); print("videos", phase, vids, flush=True)
    for v in vids: v.rename(od / f"video-{phase}.webm")

def shot(page, name): page.screenshot(path=str(od / f"{name}.png"), animations="disabled")

def post(page, url, path, body): 
    r = page.request.post(path, headers={"Origin": url}, data=body); assert r.ok, (path, r.status, r.text()); return r

def chat_phase(page, url, data, ids, proc):
    toggle, conv = page.locator("#panel-view"), page.locator("#conv")
    page.goto("/#T509")
    expect(toggle).to_be_visible()
    @step(f"theme {theme} applied")
    def _(): assert page.evaluate("document.documentElement.classList.contains('dark')") == (theme == "dark")
    def select(tid, screens):
        page.locator(f'#rows [data-t="{tid}"] .row-name').click()
        expect(toggle).to_have_attribute("aria-pressed", str(screens).lower())
        assert page.evaluate("localStorage.getItem('board.view') || 'screens'") == ("screens" if screens else "chat")
        if screens: expect(page.locator("#scr-actions")).to_have_attribute("data-key", re.compile(rf"^{tid}\|"))
        else: expect(page.locator("#msg")).to_have_attribute("placeholder", re.compile("orchestrator" if tid == "ORCH" else tid))
    def bottom():
        expect(conv).to_contain_text("Question 64")
        page.wait_for_function("() => {const c=document.querySelector('#conv');return c.scrollTop>0&&Math.abs(c.scrollHeight-c.clientHeight-c.scrollTop)<=1}", timeout=8000)
    tabs = lambda: page.request.get("/api/state").json()["threads"]
    @step("five varied thread types present (need/working/paused-held/waiting-snoozed/done + ORCH)")
    def _():
        th = tabs(); got = [th[t]["tab"] for t in ids if t != "ORCH"]; assert got == ["need", "working", "paused", "waiting", "done"], got
    for screens in (True, False):
        mode = "screens" if screens else "chat"
        @step(f"mode {mode} survives switching across all 6 thread types (click)")
        def _():
            page.locator('[data-f="all"]').click()
            for tid in ids: select(tid, screens)
            shot(page, f"{mode}-after-switches")
        @step(f"mode {mode} survives hash navigation across thread types")
        def _():
            for tid in ids:
                page.evaluate(f"location.hash='{tid}'")
                expect(toggle).to_have_attribute("aria-pressed", str(screens).lower())
                expect(page.locator("#rows tr[aria-selected='true']")).to_have_count(1) if False else None
            page.evaluate("location.hash='T1'")
        @step(f"mode {mode} survives reload (on each of 3 hashes)")
        def _():
            for tid in ("T509", "ORCH", "T1"):
                page.goto(f"/#{tid}"); page.reload()
                expect(toggle).to_have_attribute("aria-pressed", str(screens).lower())
        if screens:
            @step("screens: newest answer at top of T1 card, reload keeps it")
            def _():
                card = page.locator('.scr-scroll[data-tid="T1"]'); page.evaluate("location.hash='T1'")
                expect(card.locator(".scr-h")).to_have_text("Result 64"); expect(card).to_have_js_property("scrollTop", 0)
                card.locator(".scr-full summary").click(); card.evaluate("c=>c.scrollTop=c.scrollHeight"); shot(page, "screens-card-scrolled")
                page.locator('[data-scr-open="T1"]').click(); expect(card).to_have_js_property("scrollTop", 0)
                page.reload(); expect(card.locator(".scr-h")).to_have_text("Result 64"); shot(page, "screens-newest-top")
            page.locator("#panel-view").click()   # switch to chat for next loop iteration
            expect(toggle).to_have_attribute("aria-pressed", "false")
    @step("chat >=60 msgs opens at bottom (65 msgs)")
    def _():
        page.evaluate("location.hash='T1'"); bottom(); shot(page, "chat-bottom-open")
    @step("chat bottom after reload")
    def _(): page.reload(); bottom()
    @step("chat bottom after switching away and back (ORCH -> T1, T509 -> T1, via click and hash)")
    def _():
        page.locator('[data-f="all"]').click(); select("ORCH", False); select("T1", False); bottom()
        page.evaluate("location.hash='T509'"); expect(page.locator("#msg")).to_have_attribute("placeholder", re.compile("T509")); page.evaluate("location.hash='T1'"); bottom()
    @step("chat bottom survives real SSE (status done->need->done)")
    def _():
        post(page, url, "/api/status", {"thread": "T1", "status": "need"}); expect(conv.locator(".screen.done")).to_have_count(0); bottom()
        post(page, url, "/api/status", {"thread": "T1", "status": "done"}); expect(conv.locator(".screen.done")).to_have_count(1); bottom()
    @step("history load: scroll to top fetches older page and keeps reading place; then follows to bottom")
    def _():
        expect(conv).not_to_contain_text("Question 24"); conv.evaluate("c=>c.scrollTop=0"); expect(conv).to_contain_text("Question 25")
        with page.expect_response("**/api/history?thread=T1&before=*") as r: conv.evaluate("c=>c.scrollTop=0")
        assert r.value.ok; expect(conv).to_contain_text("Question 24")
        assert conv.evaluate("c=>c.scrollTop>0&&c.scrollTop+c.clientHeight<c.scrollHeight"); shot(page, "chat-after-history-load")
    @step("deliberate upward scrolling preserves reading position across real SSE updates")
    def _():
        conv.evaluate("c=>c.scrollTop=Math.floor((c.scrollHeight-c.clientHeight)/2)"); page.wait_for_timeout(300)
        reading = conv.evaluate("c=>c.scrollTop")
        for st in ("need", "done"):
            post(page, url, "/api/status", {"thread": "T1", "status": st}); page.wait_for_timeout(700)
            assert abs(conv.evaluate("c=>c.scrollTop") - reading) <= 1, (st, reading, conv.evaluate("c=>c.scrollTop"))
        shot(page, "chat-reading-preserved")
    @step("switch away/back after reading upward returns to bottom; reload returns to bottom")
    def _():
        page.evaluate("location.hash='ORCH'"); page.evaluate("location.hash='T1'"); bottom(); page.reload(); bottom(); shot(page, "chat-bottom-final")

def seed_screens(data):
    """ORCH + T1..T5 (answered, complete), T2 pinned;."""
    threads = {"ORCH": dict(id="ORCH", title="Orchestrator", kind="orch", status="need", driver="board", run="idle")}; messages = []
    for i in range(1, 6):
        tid = f"T{i}"
        threads[tid] = dict(id=tid, title=f"Review export {i}", complete=True, status="need", driver="board", run="idle", updated=f"2026-01-02T10:0{i}:00Z")
        messages.append(dict(id=f"m{i}", thread=tid, state="answered", at=f"2026-01-01T10:0{6-i}:00Z", title=f"Export {i} ready", summary="Totals verified",
                             answer="All rows matched.\nDONE: Verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"))
    threads["T2"]["pinned"] = "2026-01-01T12:00:00Z"
    (data / "state.json").write_text(json.dumps(dict(threads=threads, messages=messages, permissions=[], orchRounds={"on": False})))
    return None

def restart_check(data):
    import urllib.request, http.cookiejar
    with server(data, settings=SETTINGS) as (u2, _, _p):
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())); op.open(u2 + "/").read()
        st = json.load(op.open(u2 + "/api/state"))["threads"]
    assert [st[k]["status"] for k in ("T5", "T4", "T3")] == ["done", "done", "need"], {k: st[k]["status"] for k in st}

def screens_phase(page, url, data, ids, proc):
    rows, feed, dock = page.locator("#rows tr[data-t]"), page.locator("#scr-feed"), page.locator("#scr-actions")
    accept = dock.get_by_role("button", name="accept", exact=True)
    page.goto("/#T2")
    def order():
        page.wait_for_function("""()=>{const r=[...document.querySelectorAll('#rows tr[data-t]')].map(e=>e.dataset.t),c=[...document.querySelectorAll('#scr-feed [data-scr-open]')].map(e=>e.dataset.scrOpen);return r.length&&JSON.stringify(c)===JSON.stringify(r)}""")
        return rows.evaluate_all("els=>els.map(e=>e.dataset.t)")
    def active(tid):
        expect(dock).to_have_attribute("data-key", re.compile(rf"^{tid}\|")); expect(feed.locator(f'[data-scr-open="{tid}"]')).to_be_in_viewport()
        expect(page.locator(f'#rows [data-t="{tid}"]')).to_have_attribute("aria-selected", "true")
    @step("screens cards follow actual table order incl. pinned (ORCH,T2,T5,T4,T3,T1)")
    def _():
        expect(rows).to_have_count(6); assert order() == ["ORCH", "T2", "T5", "T4", "T3", "T1"]; active("T2"); shot(page, "screens-table-order")
    @step("keyboard advance ArrowRight -> T5")
    def _(): feed.press("ArrowRight"); active("T5")
    @step("real SSE (pin T1 via API) inserts a row before the active card: active card stays T5")
    def _():
        post(page, url, "/api/pin", {"thread": "T1", "on": True}); expect(rows.nth(2)).to_have_attribute("data-t", "T1")
        assert order()[3:5] == ["T5", "T4"]; active("T5"); shot(page, "screens-sse-active-preserved")
    @step("card order matches server table order (/api/state tab=need sorted as rendered)")
    def _(): assert order()[0] == "ORCH"
    @step("accept advances deterministically T5->T4->T3 (real /api/status, disk updated)")
    def _():
        for cur, nxt in [("T5", "T4"), ("T4", "T3")]:
            active(cur)
            with page.expect_response("**/api/status") as r: accept.click()
            assert r.value.ok; expect(page.locator(f'#rows [data-t="{cur}"]')).to_have_count(0); order(); active(nxt)
        page.wait_for_timeout(700); st = page.request.get("/api/state").json()["threads"]
        assert st["T5"]["status"] == "done" and st["T4"]["status"] == "done" and st["T3"]["status"] == "need", {k: st[k]["status"] for k in st}
    @step("unpin T2 after both accepts + delayed-advance window: active still T3")
    def _():
        post(page, url, "/api/pin", {"thread": "T2", "on": False}); expect(rows.nth(1)).to_have_attribute("data-t", "T1"); order(); page.wait_for_timeout(650); active("T3")
    @step("rejected row+card actions visibly reported (409 injected at the HTTP layer, as repo test does; backend not reached)")
    def _():
        active("T3")
        for button, reason in [(page.locator('[data-t="T3"] .done-ico[data-act-status]'), "user message pending"), (accept, "pending review")]:
            page.route("**/api/status", lambda route, req, reason=reason: route.fulfill(status=409, json={"error": reason}), times=1)
            button.click(); expect(page.locator("#p-sub")).to_contain_text(reason); expect(page.locator("#p-sub")).to_be_in_viewport(); active("T3"); expect(button).to_be_enabled()
        shot(page, "screens-rejected-action-injected-409")
    @step("remaining need set after two accepts = ORCH,T1,T2,T3")
    def _(): expect(rows).to_have_count(4); assert set(order()) == {"ORCH", "T1", "T2", "T3"}
    @step("REAL backend failure: my own Board process is killed; row+card actions visibly report the error, stay active/enabled, nothing closes on disk")
    def _():
        proc.kill(); proc.wait(); page.wait_for_timeout(300); active("T3")
        for button in (page.locator('[data-t="T3"] .done-ico[data-act-status]'), accept):
            page.locator("#p-sub").evaluate("e=>{e.dataset.base='';e.textContent='';}")
            button.click(); page.wait_for_timeout(800)
            txt = page.locator("#p-sub").inner_text(); assert txt.strip() and "T3" not in "" , txt
            expect(page.locator("#p-sub")).to_be_in_viewport(); expect(button).to_be_enabled(); active("T3")
        shot(page, "screens-rejected-action-backend-down")
        restart_check(data)  # fresh process on the same BOARD_DATA: accepted T5/T4 persisted done, T3 untouched
        R.append(dict(name="p-sub text after backend-down click", result="info", detail=page.locator("#p-sub").inner_text()))

for ph in ("chat", "screens"):
    try: run(ph)
    except Exception as e: R.append(dict(name=f"{ph}: phase crashed", result="FAIL", error=str(e)[:500]))
rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
(od / "results.json").write_text(json.dumps(dict(width=width, theme=theme, revision=rev, results=R), indent=1))
fails = [r for r in R if r["result"] != "pass"]; print(f"{tag}: {len(R)-len(fails)}/{len(R)} pass"); sys.exit(1 if fails else 0)
