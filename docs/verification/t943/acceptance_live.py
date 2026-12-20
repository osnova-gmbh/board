# ruff: noqa
"""T943 additional live checks on an isolated real server:
(1) newly appended chat messages arriving over SSE from a second real browser client, and keyboard (Enter) thread switching;
(2) GENUINE backend-rejected row/card actions: the page's SSE stream is withheld (stale view), the thread is deleted server-side through the real API,
    so the real backend answers the page's action with an error. Nothing about the /api/status response is faked.
Usage: python acceptance_live.py <width> <theme>  ->  artifacts-live/<w>-<theme>/"""
import json, os, re, shutil, sys, tempfile, time, traceback
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from common import ROOT, exe, server, seed

width, theme = int(sys.argv[1]), sys.argv[2]
tag = f"{width}-{theme}"; od = Path(os.environ.get("T943_LIVE_OUT") or Path(__file__).parent / "artifacts-live") / tag
shutil.rmtree(od, ignore_errors=True); od.mkdir(parents=True)
R = []; H = 844 if width < 800 else 900
def step(name):
    def deco(fn):
        t0 = time.time()
        try: out = fn(); R.append(dict(name=name, result="pass", secs=round(time.time()-t0, 1), **({"detail": out} if out else {})))
        except Exception as e: R.append(dict(name=name, result="FAIL", error=str(e)[:700], tb=traceback.format_exc()[-800:]))
        print(R[-1]["result"], name, R[-1].get("error", ""), flush=True); return fn
    return deco
def shot(p, n): p.screenshot(path=str(od / f"{n}.png"), animations="disabled")
def mkctx(pw, url, phase):
    b = pw.chromium.launch(executable_path=exe(), args=["--no-sandbox"])
    ctx = b.new_context(base_url=url, viewport={"width": width, "height": H}, record_video_dir=str(od / f"vid-{phase}"), record_video_size={"width": width, "height": H})
    ctx.add_init_script(f"if(!sessionStorage.getItem('t943')){{sessionStorage.setItem('t943','1');localStorage.setItem('theme','{theme}')}}")
    return b, ctx
def finish(phase, ctx, b):
    ctx.close(); b.close()
    for i, v in enumerate(sorted((od / f"vid-{phase}").glob("*.webm"))): v.rename(od / f"video-{phase}-{i}.webm")
    shutil.rmtree(od / f"vid-{phase}", ignore_errors=True)

PROVIDER = """#!/usr/bin/env python3
import json, os, pathlib, sys
if '--input-format' in sys.argv:
    message = json.loads(sys.stdin.readline()); text = message['message']['content'][0]['text']
    print(json.dumps({'type': 'user', 'isReplay': True, 'uuid': message['uuid'], 'message': message['message']}), flush=True)
else:
    message = {}; text = sys.stdin.read()
with pathlib.Path(__file__).with_suffix('.calls').open('a') as calls: calls.write(json.dumps({'pid': os.getpid(), 'text': text}) + '\\n')
print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-live'}), flush=True)
answer = 'Agent reply to the live message.\\nDONE: ok\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes'
print(json.dumps({'type': 'result', 'subtype': 'success', 'result': answer, 'session_id': 'sess-live', 'user_message_uuids': [message['uuid']] if message else []}), flush=True)
"""
def phase_chat():
    data = Path(tempfile.mkdtemp(prefix=f"t943l-{tag}-")); ids = seed(data)
    prov = data / "fake_claude.py"; prov.write_text(PROVIDER); prov.chmod(0o755)
    st = json.loads((data / "state.json").read_text())
    for t in st["threads"].values(): t["cwd"] = str(data); t["engine"] = "claude"
    (data / "state.json").write_text(json.dumps(st))
    with server(data, overrides={"BOARD_CLAUDE": str(prov)}) as (url, log, proc), sync_playwright() as pw:
        b, ctx = mkctx(pw, url, "chat"); A = ctx.new_page(); B = ctx.new_page()
        conv = A.locator("#conv"); toggle = A.locator("#panel-view")
        A.goto("/#T1"); B.goto("/#T1")
        for p in (A, B):
            if p.locator("#panel-view").get_attribute("aria-pressed") == "true": p.locator("#panel-view").click()
        A.bring_to_front()
        def at_bottom(): A.wait_for_function("()=>{const c=document.querySelector('#conv');return c.scrollTop>0&&Math.abs(c.scrollHeight-c.clientHeight-c.scrollTop)<=2}", timeout=8000)
        @step("A (chat, T1, 65 msgs) opens at bottom")
        def _(): expect(conv).to_contain_text("Question 64"); at_bottom(); shot(A, "chat-A-bottom-before-append")
        def send_from_B(text):
            B.bring_to_front(); B.locator("#msg").fill(text); B.locator("#msg").press("Enter"); B.wait_for_timeout(300); A.bring_to_front()
        @step("message typed and sent in client B (real UI send) is appended on the server")
        def _():
            send_from_B("LIVE-SSE-ONE")
            A.wait_for_function("()=>1"); end = time.time() + 10
            while time.time() < end:
                ms = [m for m in A.request.get("/api/state").json()["messages"] if "LIVE-SSE-ONE" in (m.get("text") or "")]
                if ms: return f"server message state={ms[0]['state']} thread={ms[0]['thread']}"
                time.sleep(0.3)
            raise AssertionError("message never reached the server state")
        @step("client A shows the newly appended user message AND the real agent reply over SSE (no reload) and stays at bottom")
        def _():
            expect(conv).to_contain_text("LIVE-SSE-ONE", timeout=10000); expect(conv).to_contain_text("Agent reply to the live message", timeout=40000); at_bottom(); shot(A, "chat-A-after-sse-append")
            return json.dumps([(m["state"], (m.get("text") or "")[:20]) for m in A.request.get("/api/state").json()["messages"] if m["thread"] == "T1"][-2:])
        @step("A deliberately scrolled up keeps reading position while a second message arrives over SSE")
        def _():
            conv.evaluate("c=>c.scrollTop=Math.floor((c.scrollHeight-c.clientHeight)/2)"); A.wait_for_timeout(400)
            reading = conv.evaluate("c=>c.scrollTop"); send_from_B("LIVE-SSE-TWO"); A.wait_for_timeout(2500)
            now = conv.evaluate("c=>c.scrollTop"); assert abs(now - reading) <= 2, (reading, now)
            A.wait_for_timeout(3000); assert "LIVE-SSE-TWO" in conv.evaluate("c=>c.innerText"), "second message not rendered in A's DOM"; now = conv.evaluate("c=>c.scrollTop"); assert abs(now - reading) <= 2, (reading, now, "after reply")
            shot(A, "chat-A-reading-preserved-during-append"); return f"scrollTop {reading}->{now}"
        @step("after scrolling back to bottom the newest appended message is visible; reload lands at bottom")
        def _():
            conv.evaluate("c=>c.scrollTop=c.scrollHeight"); expect(conv).to_contain_text("LIVE-SSE-TWO"); A.reload(); expect(conv).to_contain_text("LIVE-SSE-TWO"); at_bottom(); shot(A, "chat-A-after-reload")
        for screens in (True, False):
            mode = "screens" if screens else "chat"
            @step(f"keyboard Enter on focused row switches thread and keeps {mode} mode across 6 thread types")
            def _():
                if (toggle.get_attribute("aria-pressed") == "true") != screens: toggle.click()
                A.locator('[data-f="all"]').click()
                for tid in ids:
                    row = A.locator(f'#rows tr[data-t="{tid}"]'); row.focus(); row.press("Enter")
                    expect(toggle).to_have_attribute("aria-pressed", str(screens).lower())
                    assert A.evaluate("localStorage.getItem('board.view') || 'screens'") == mode, tid
                    if screens: expect(A.locator("#scr-actions")).to_have_attribute("data-key", re.compile(rf"^{tid}\|"))
                    else: expect(A.locator("#msg")).to_have_attribute("placeholder", re.compile("orchestrator" if tid == "ORCH" else tid))
                shot(A, f"keyboard-switch-{mode}")
        finish("chat", ctx, b)
    return data

def seed_screens(data):
    """ORCH, T1-T3 need (complete), T4 and T5 DONE with a working folder and the claude engine (so a user message really starts the fake provider)."""
    cwd = str(data); threads = {"ORCH": dict(id="ORCH", title="Orchestrator", kind="orch", status="need", driver="board", run="idle", cwd=cwd, engine="claude")}; messages = []
    for i in range(1, 6):
        tid = f"T{i}"; done = i >= 4
        threads[tid] = dict(id=tid, title=f"Review export {i}", complete=not done, status="done" if done else "need", driver="board", run="idle", cwd=cwd, engine="claude",
                            updated=f"2026-01-02T10:0{i}:00Z")
        messages.append(dict(id=f"m{i}", thread=tid, state="answered", at=f"2026-01-01T10:0{6-i}:00Z", answeredAt=f"2026-01-01T10:0{6-i}:30Z", title=f"Export {i} ready", summary="Totals verified",
                             answer="All rows matched.\nDONE: Verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"))
    (data / "state.json").write_text(json.dumps(dict(threads=threads, messages=messages, permissions=[], orchRounds={"on": False})))

def phase_reject():
    data = Path(tempfile.mkdtemp(prefix=f"t943r-{tag}-")); seed_screens(data)
    prov = data / "fake_claude.py"; prov.write_text(PROVIDER.replace("answer = ", "import time\nif 'KEEP_RUNNING' in text: time.sleep(60)\nanswer = ", 1)); prov.chmod(0o755)
    with server(data, overrides={"BOARD_CLAUDE": str(prov)}) as (url, log, proc), sync_playwright() as pw:
        b, ctx = mkctx(pw, url, "reject"); A = ctx.new_page(); B = ctx.new_page()
        rows = A.locator("#rows tr[data-t]"); dock = A.locator("#scr-actions"); psub = A.locator("#p-sub")
        A.add_init_script("window.EventSource = class extends EventSource { constructor(...a){ super(...a); window.boardStream = this; } }")
        A.goto("/#T5"); A.locator('[data-f="done"]').click(); expect(A.locator('#rows [data-t="T5"]')).to_be_visible(); expect(A.locator('#rows [data-t="T4"]')).to_be_visible()
        if A.locator("#panel-view").get_attribute("aria-pressed") != "true": A.locator("#panel-view").click()
        A.evaluate("location.hash='T4'"); expect(dock).to_have_attribute("data-key", re.compile(r"^T4\|")); shot(A, "reject-before-stale")
        A.evaluate("window.boardStream.close()")   # the page closes its own SSE stream: its view goes stale; every action still hits the real backend
        @step("server-side: a second real client starts a genuinely RUNNING agent process on both done threads T5 and T4 (page A does not see it)")
        def _():
            for tid in ("T5", "T4"):
                B.goto(f"/#{tid}"); B.reload()
                if B.locator("#panel-view").get_attribute("aria-pressed") == "true": B.locator("#panel-view").click()
                B.locator("#msg").fill("KEEP_RUNNING please"); B.locator("#msg").press("Enter")
                end = time.time() + 40
                while time.time() < end:
                    st = A.request.get("/api/state").json()["threads"]
                    if st[tid].get("run") == "running": break
                    time.sleep(0.5)
                assert st[tid].get("run") == "running", (tid, st[tid].get("status"), st[tid].get("run"))
            A.bring_to_front(); A.wait_for_timeout(500)
            expect(A.locator('[data-t="T5"] .done-ico.is-done')).to_have_count(1)   # page A still shows both as done (stale)
            return {t: (st[t].get("status"), st[t].get("run")) for t in ("T5", "T4")}
        @step("ROW action (reopen) on stale T5: REAL backend answers 409 'still running'; error visible, in viewport, button re-enabled")
        def _():
            btn = A.locator('[data-t="T5"] .done-ico[data-act-status="need"]')
            with A.expect_response("**/api/status") as r: btn.click()
            resp = r.value; body = resp.text(); assert resp.status == 409, (resp.status, body)
            A.wait_for_timeout(500); txt = psub.inner_text(); assert "running" in txt.lower(), txt
            expect(psub).to_be_in_viewport(); expect(btn).to_be_enabled(); shot(A, "reject-row-real-backend-409")
            return f"HTTP {resp.status} {body[:100]} | p-sub: {txt[:100]}"
        @step("CARD action (reopen) on stale active card T4: REAL backend answers 409 'still running'; error visible, card stays active, button enabled")
        def _():
            expect(dock).to_have_attribute("data-key", re.compile(r"^T4\|")); psub.evaluate("e=>{e.dataset.base='';e.textContent='';}")
            card_btn = dock.get_by_role("button", name="reopen"); expect(card_btn).to_have_count(1)
            with A.expect_response("**/api/status") as r: card_btn.click()
            resp = r.value; body = resp.text(); assert resp.status == 409, (resp.status, body)
            A.wait_for_timeout(500); txt = psub.inner_text(); assert "running" in txt.lower(), txt
            expect(psub).to_be_in_viewport(); expect(card_btn).to_be_enabled(); expect(dock).to_have_attribute("data-key", re.compile(r"^T4\|")); shot(A, "reject-card-real-backend-409")
            return f"HTTP {resp.status} {body[:100]} | p-sub: {txt[:100]}"
        @step("backend state unchanged by the rejected actions (T4, T5 still running on the server, not reopened)")
        def _():
            st = A.request.get("/api/state").json()["threads"]; assert all(st[t]["run"] == "running" for t in ("T5", "T4")), {t: st[t].get("run") for t in ("T5", "T4")}
            A.reload(); A.wait_for_timeout(800); shot(A, "reject-after-reload")
        finish("reject", ctx, b)
        subprocess = __import__("subprocess"); subprocess.run(["pkill", "-f", str(prov)], check=False)
    return data

for name, fn in (("chat/SSE-append", phase_chat), ("genuine-reject", phase_reject)):
    try:
        d = fn(); txt = (d / "stderr.log").read_text(errors="replace")
        R.append(dict(name=f"{name}: server stderr free of Traceback", result="pass" if "Traceback" not in txt else "FAIL"))
    except Exception as e: R.append(dict(name=f"{name}: phase crashed", result="FAIL", error=str(e)[:500], tb=traceback.format_exc()[-800:]))
rev = __import__("subprocess").check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
(od / "results.json").write_text(json.dumps(dict(width=width, theme=theme, revision=rev, results=R), indent=1))
f = [r for r in R if r["result"] != "pass"]; print(f"{tag}: {len(R)-len(f)}/{len(R)} pass"); sys.exit(1 if f else 0)
