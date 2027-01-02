"""Board page logic: tabs while a thread works, the short "why", bare links, and no "none" buttons.

The helpers are taken from static/board.js as they are and run in node, so the tests follow the page's real code.
Before the split lands (index.html still inlines its <style> and <script>) the same checks read the inline blocks.
BOARD_PAGE=index.next.html points the markup checks at another page file.
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any, ClassVar

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / os.environ.get("BOARD_PAGE", "static/index.html")).read_text(encoding="utf-8")
LINKS_STATIC = '<script src="/static/board.js"></script>' in HTML


def _part(static_name, inline_re):
    f = ROOT / "static" / static_name
    if LINKS_STATIC or f.is_file():
        return f.read_text(encoding="utf-8")
    m = re.search(inline_re, HTML, re.S)
    return m.group(1) if m else ""


PAGE = _part("board.js", r"<script>\n(.*?)</script>")    # the page's code
CSS = _part("board.css", r"<style>\n(.*?)</style>")
NODE = shutil.which("node")


def const(name):
    """The one-line `const name=...` from the page (helpers continue on the next indented lines until a blank or `const`)."""
    m = re.search(r"^  const " + re.escape(name) + r"=.*?(?=^  (?:const|function|//)|^\s*$)", PAGE, re.S | re.M)
    if not m:
        raise AssertionError(f"board.js has no const {name}")
    return m.group(0)


def func(name):
    m = re.search(r"^  function " + re.escape(name) + r"\(.*?(?=^  (?:const|let|function|//|\{))", PAGE, re.S | re.M)
    if not m:
        raise AssertionError(f"board.js has no function {name}")
    return m.group(0)


def afunc(name):
    """An `async function name(...)` from the page, up to the next top-level line or a blank one."""
    m = re.search(r"^  async function " + re.escape(name) + r"\(.*?(?=^  (?:const|let|function|async function|//)|^\s*$)",
                  PAGE, re.S | re.M)
    if not m:
        raise AssertionError(f"board.js has no async function {name}")
    return m.group(0)


PRELUDE = "\n".join([
    "const location={origin:'http://127.0.0.1:8765'};",
    "let S={threads:{},messages:[],permissions:[]};",
    "const isOrch=t=>!!t&&t.id==='ORCH';",
    const("TAB_NOTE"), const("snoozed"), const("onHold"), const("waitFixed"), const("heldByYou"), const("holdWho"), const("nothing"), const("DECIDING_NOTE"), const("deciding"), const("parked"), const("parkOwn"), const("parkNote"), func("untilText"),
    const("parkLine"), const("esc"), const("trimTail"), const("linkBare"), const("md"), const("hm"), const("dt"), const("whenSuffix"), const("clip"),
    const("FILE_RE"), const("BARE_RE"), const("fspan"), func("fileMark"),
    const("inl"), const("junkOpt"), const("closeOpt"), const("cloudAsks"), const("recoverOpt"), const("dropOpt"), const("liveParts"), const("sumWait"), const("summarizing"), const("cloudBlocked"), const("busy"), const("waitStart"), const("waitsQuietly"), const("tabOf"),
    const("againBtn"), const("redecidable"),
    const("openWhy"), const("decKey"), const("decWords"), const("shortWhy"), func("decLine"),
    func("waitingPerms"), const("permWhy"), const("checking"),
    const("fileName"), func("describe"), const("permBy"), const("boardSent"), const("newsFrom"), const("answerBy"), const("permOwner"), const("byLines"),
    # the "who decides" panel
    const("WHO"), const("WHO_ABOUT"), const("OLD_SERVER"), const("whoAll"), const("whoCount"), const("whoSummary"),
    const("whoChoices"), const("whoLimits"), const("whoSwitch"), const("whoAgain"), const("whoMark"), const("whoRow"),
    const("whoLimit"), const("whoNames"), const("whoRuleBy"), const("whoRepoRules"), const("whoAskHtml"), func("whoHtml"), const("whoErr"), const("whoState"),
])


def run(body):
    """Run `body` after the page's helpers; it must end by printing JSON. The script goes to node on its standard
    input: a whole policy in it is longer than a Windows command line may be."""
    r = subprocess.run([NODE, "-"], input=PRELUDE + "\n" + body, capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


def page_run(body):
    """Run the board closure with a minimal DOM, inert timers and no network."""
    if not NODE:
        raise unittest.SkipTest("node is not installed")
    dom = """
    const noop=()=>{}, nodes={}, innerWidth=900, innerHeight=600;
    function element(){
      const children={};
      return {style:{setProperty:noop}, dataset:{}, children:[], value:"", innerHTML:"",
        classList:{toggle:noop,add:noop,remove:noop,contains:()=>false},
        listeners:{}, addEventListener(name,fn){this.listeners[name]=fn},
        setAttribute:noop, removeAttribute:noop, appendChild:noop, append:noop, prepend:noop,
        closest:()=>element(), remove:noop, focus:noop, getBoundingClientRect:()=>({width:100,height:30}),
        querySelectorAll:()=>[], querySelector:id=>children[id]??=element()};
    }
    const document={...element(), body:element(), documentElement:element(), createElement:element,
      getElementById:id=>nodes[id]??=element()};
    const window={...element(),getSelection:()=>null}, location={origin:"http://localhost",hash:""};
    const ResizeObserver=class{observe(){}}, MutationObserver=ResizeObserver;
    let setTimeout=noop;
    const EventSource=class{addEventListener(){}}, setInterval=noop, requestAnimationFrame=noop, cancelAnimationFrame=noop;
    const localStorage={getItem:key=>key==="board.view"?"chat":null,setItem:noop}, sessionStorage=localStorage;
    const fetch=()=>new Promise(()=>{}), matchMedia=()=>({matches:false,addEventListener:noop});
    """
    script, end, _ = PAGE.rpartition("})();")
    assert end
    setup = """
    const t={id:"T1",title:"Build",status:"need",driver:"board",run:"idle",options:[]};
    S.threads.T1=t; threads=[t]; filter="all"; sel=t.id; connected=true;
    const clickMenu=menu=>$("board-menu").listeners.click({
      target:{closest:()=>({dataset:{menu}})},stopPropagation:noop
    });
    """
    result = subprocess.run([NODE, "-"], input=dom+script+"(async()=>{"+setup+body+"})();})();",
                            capture_output=True, encoding="utf-8", timeout=10)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class CleanTopBar(unittest.TestCase):
    def test_one_accept_done_next_to_settings(self):
        self.assertEqual(HTML.count(">accept</button>"), 1)
        self.assertEqual(HTML.count('id="accept-done"'), 1)
        self.assertIn('data-f="paused"', HTML)
        # the search and tags filter sit inline where the stats button was; stats and settings moved to the hairline bridge
        self.assertRegex(HTML, r'(?s)id="toolbar-actions">.*id="accept-done".*id="finder".*id="thread-search".*id="filter-open".*id="new-thread".*</div>')
        toolbar = HTML.split('<div class="toolbar">', 1)[1].split('<p class="tab-note"', 1)[0]
        self.assertNotIn('id="dash-open"', toolbar)
        self.assertNotIn('id="menu-btn"', toolbar)
        # dark mode moved into the settings app: no moon or sun button is left in the top toolbar
        self.assertNotIn('id="theme-toggle"', toolbar)
        self.assertNotIn("theme-moon", toolbar)
        self.assertRegex(HTML, r'(?s)id="settings-appearance".*?id="theme-toggle"')
        self.assertIn('post("/api/accept-done"', PAGE)
        self.assertIn('post("/api/resume-held"', PAGE)
        self.assertIn('post("/api/stop-all"', PAGE)
        self.assertIn('post("/api/start-waiting"', PAGE)

    def test_no_canvas_switcher_or_rail_header_clutter(self):
        for term in ("canvas-switch", "data-canvas=", 'id="attachkey"', 'id="cardskey"', 'id="enginekey"'):
            self.assertNotIn(term, HTML)
        for term in ('id="panel-thread"', 'id="supermode-pill"', 'id="orchdrawer-key"', 'id="panel-orch-drawer"'):
            self.assertIn(term, HTML)

    def test_no_recovery_chrome(self):
        for path in (ROOT / "static").rglob("*"):
            if path.is_file():
                data = path.read_bytes().lower()
                for term in ("send log", "undo-bar", "out-ind", "upd-line", "upd-now", "upd-hold",
                             "restart now", "bulk-bar", "scr-bulk", "detach"):
                    self.assertFalse(term.encode() in data, f"{term} in {path.name}")


class WorkingTab(unittest.TestCase):
    def tab(self, thread, messages=()):
        return run(f"S.messages={json.dumps(list(messages))}; console.log(JSON.stringify(tabOf({json.dumps(thread)})));")

    def test_running_or_deciding_is_working_whatever_the_status(self):
        self.assertEqual(self.tab({"id": "T14", "status": "need", "run": "running"}), "working")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "deciding": True}), "working")
        self.assertEqual(self.tab({"id": "T14", "status": "done", "run": "running"}), "working")

    def test_waiting_to_start_is_waiting_until_blocked(self):
        # scheduled/slot waits stay in waiting; blocked startWhen surfaces in needs you; holds live in paused unless snoozed
        self.assertEqual(self.tab({"id": "T14", "status": "need", "startWhen": {"text": "T13 is done"}}), "waiting")
        self.assertEqual(self.tab({"id": "T14", "status": "working", "slotWait": {"text": "waits for a free cloud slot"}},
                                  [{"id": "m1", "thread": "T14", "state": "queued"}]), "waiting")
        self.assertEqual(self.tab({"id": "T14", "status": "need",
                                   "startWhen": {"text": "T13 is done", "blocked": "T13 was discarded"}}), "need")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "startWhen": {"text": "T13 is done"},
                                   "hold": {"by": "user", "why": "later"}}), "paused")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "startWhen": {"text": "T13 is done"},
                                   "hold": {"by": "user", "why": "later"}, "snoozeUntil": "2099-01-01T00:00:00Z"}), "waiting")

    def test_a_row_that_says_deciding_is_working(self):
        # 11 Dec: rows reading "the orchestrator is deciding this…" sat in "needs you"; they are working, whatever
        # their status says, and they ask the user nothing
        note = "the orchestrator is deciding this…"
        self.assertEqual(self.tab({"id": "T14", "status": "need", "needs": note}), "working")
        self.assertTrue(run(f"console.log(JSON.stringify(deciding({json.dumps({'id': 'T14', 'needs': note})})));"))
        # the page's half only, on threads as the server sends them: "decide again" goes by the server's mark, and a
        # thread being decided comes unmarked. That the server leaves it unmarked (T29) while it marks a row that
        # only says so (T8) is checked in tests/test_decide_again_marks.py
        waits = {"id": "T14", "status": "need", "needs": "", "parked": {"note": "waits for the supplier"}}
        self.assertEqual(run(f"const w={json.dumps(waits)}; console.log(JSON.stringify([redecidable({{...w, redecidable:true}}),"
                             " redecidable({...w, deciding:true}), redecidable({...w, redecidable:true, id:'ORCH'})]));"),
                         [True, False, False])

    def test_an_item_handed_to_the_orchestrator_is_waiting(self):
        ho = {"item": "check for Docker containers labelled for this work", "why": "no Docker in this session"}
        self.assertEqual(self.tab({"id": "T14", "status": "need", "handoff": ho, "parked": {"note": "x", "on": "orchestrator"}}),
                         "waiting")

    def test_a_wait_on_something_outside_the_board_surfaces_in_needs_you_unless_waitfor_or_snoozed(self):
        outside = {"note": "Azure quota outage", "on": "outside", "why": "it waits for something outside the thread"}
        self.assertEqual(self.tab({"id": "T14", "status": "need", "parked": outside}), "need")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "parked": outside,
                                   "waitFor": {"text": "PR #1 merged"}}), "waiting")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "parked": outside,
                                   "snoozeUntil": "2099-01-01T00:00:00Z"}), "waiting")
        put_off = dict(outside, on="you")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "parked": put_off, "needs": "Not finished: x"}), "need")

    def test_a_resting_thread_is_waiting_except_an_ended_continue_brake_and_quota_outage(self):
        # rests whose end is ahead stay waiting (the board goes on by itself); a 10-continue brake past its end, with
        # the thread still stopped, surfaces in needs you
        rest = {"until": "2099-01-01T00:00:00Z", "what": "decision", "rest": "brake", "why": "brake: 40 decisions"}
        self.assertEqual(self.tab({"id": "T14", "status": "need", "limit": rest, "parked": {"note": "x", "on": "board"}}),
                         "waiting")
        cont_brake = {"until": "2099-01-01T00:00:00Z", "what": "decision", "rest": "brake",
                      "why": "brake: 10 automatic continues in a row (limit 10)"}
        self.assertEqual(self.tab({"id": "T14", "status": "need", "limit": cont_brake, "parked": {"note": "x", "on": "board"}}),
                         "waiting")
        ended = dict(cont_brake, until="2001-01-01T00:00:00Z")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "limit": ended, "parked": {"note": "x", "on": "board"}}),
                         "need")

    def test_answer_without_summary_is_working(self):
        msgs = [{"thread": "T14", "state": "answered", "answer": "long raw report"}]
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, msgs), "working")

    def test_summary_done_or_failed_moves_to_needs_you(self):
        done = [{"thread": "T14", "state": "answered", "answer": "x", "summary": "short"}]
        failed = [{"thread": "T14", "state": "answered", "answer": "x", "summaryError": "TimeoutExpired"}]
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, done), "need")
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, failed), "need")

    def test_stopped_or_failed_run_is_not_summarizing(self):
        for st in ("stopped", "failed"):
            msgs = [{"thread": "T14", "state": st, "answer": "x"}]
            self.assertEqual(self.tab({"id": "T14", "status": "need"}, msgs), "need")

    def test_only_the_latest_answer_counts(self):
        msgs = [{"thread": "T14", "state": "answered", "answer": "old"},
                {"thread": "T9", "state": "answered", "answer": "other thread"},
                {"thread": "T14", "state": "answered", "answer": "new", "summary": "s"}]
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, msgs), "need")

    def test_old_answer_without_summary_stops_waiting(self):
        tab = ("S.messages=[{thread:'T14',state:'answered',answer:'x',answeredAt:new Date(Date.now()-%d).toISOString()}];"
               "console.log(JSON.stringify(tabOf({id:'T14',status:'need'})));")
        self.assertEqual(run(tab % (5 * 60000)), "need")       # summary timed out long ago: needs you
        self.assertEqual(run(tab % 60000), "working")          # still within the summary's time

    def test_summarizing_label_follows_the_same_wait(self):
        result = page_run("""
          const m={id:"M1",thread:t.id,state:"answered",answer:"raw report"};
          S.messages=[m]; t.options=[{label:"Proceed",text:"go"}];
          function snapshot(){ renderPanel(); return [summarizing(t),busy(t),tabOf(t),rowActs(t).acts,$("conv").innerHTML]; }
          const waiting=snapshot(); m.summary="ready";
          console.log(JSON.stringify([waiting,snapshot()]));
        """)
        waiting, ready = result
        self.assertEqual(waiting[:3], [True, True, "working"])
        for html in waiting[3:]:
            self.assertIn("summarizing…", html)
            self.assertNotIn("Proceed", html)
        self.assertIn("raw report", waiting[4])
        self.assertEqual(ready[:3], [False, False, "need"])
        self.assertIn("Proceed", ready[3])

    def test_summarizing_keeps_the_words_not_the_steps_or_summary_lines(self):
        live = "Reading the gateway config.\n· running: cat examples/gateway.json\nAll three files read.\nDONE: read\nNEEDS YOU: nothing"
        strip = const("stripSummary")                        # liveParts uses it; some classes bring their own copy
        out = run(strip + f"console.log(JSON.stringify(liveParts({json.dumps(live)})));")
        self.assertEqual(out, {"words": "Reading the gateway config.\nAll three files read.",
                               "doing": "· running: cat examples/gateway.json"})
        self.assertEqual(run(strip + "console.log(JSON.stringify(liveParts(undefined)));"), {"words": "", "doing": ""})

    def test_counts_and_pill_use_the_same_rule(self):
        count, need, row = page_run("""
          t.run="running"; renderTable0();
          console.log(JSON.stringify([$("n-working").textContent,$("n-need").textContent,$("rows").innerHTML]));
        """)
        self.assertEqual((count, need), (1, 0))
        self.assertIn('class="pill working">working', row)

    def test_done_row_ignores_stale_fields(self):
        closed, reopened = page_run("""
          t.complete=true; t.needs="stale"; t.status="done"; renderTable0();
          const closed=$("rows").innerHTML; t.status="need"; renderTable0();
          console.log(JSON.stringify([closed,$("rows").innerHTML]));
        """)
        self.assertIn('class="pill done">done', closed)
        self.assertIn(">reopen<", closed)
        for label in ("complete · accept", "stale"):
            self.assertNotIn(label, closed)
            self.assertIn(label, reopened)

    def test_review_title_includes_parent(self):
        self.assertEqual(page_run("""
          console.log(JSON.stringify(displayTitle({id:"T2",title:"Quality review of T1"})));
        """), "Quality review of T1 — Build")


@unittest.skipUnless(NODE, "node is not installed")
class ParkedTab(unittest.TestCase):
    """Parked: not finished, and nothing is needed from the user now. It is its own tab, never "needs you".
    There is no "waiting" tab any more (the user, 5 Dec): a parked thread is in "needs you"."""

    def tab(self, thread):
        return run(f"console.log(JSON.stringify(tabOf({json.dumps(thread)})));")

    def note(self, thread):
        return run(f"console.log(JSON.stringify(parkNote({json.dumps(thread)})));")

    def line(self, thread):
        """The waiting row's line, and the page's own short time for the moment the thread was parked."""
        return run(f"const t={json.dumps(thread)}, at=(t.parked||{{}}).at;"
                   "console.log(JSON.stringify([parkLine(t), at?esc(untilText(at)):'']));")

    def test_a_parked_thread_surfaces_in_needs_you_unless_snoozed(self):
        # Unwaited parked threads surface in needs you unless snoozed.
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": {"note": "waits for the supplier"}}), "need")
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": {"note": "x"},
                                   "needs": "Not finished: x. Start it with a button, or move it to done if that is enough."}), "need")
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": {"note": "waits for the supplier"},
                                   "snoozeUntil": "2099-01-01T00:00:00Z"}), "waiting")

    def test_running_complete_closed_and_limit_threads(self):
        mark = {"note": "waits for the supplier"}
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": mark, "run": "running"}), "working")
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": mark, "complete": True}), "need")
        self.assertEqual(self.tab({"id": "T2", "status": "done", "parked": mark}), "done")
        self.assertEqual(self.tab({"id": "T2", "status": "need"}), "need")
        # quota/usage limit (no rest) surfaces in needs you; internal board retry/engine rest stays waiting
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": mark, "limit": {"until": "x"}}), "need")
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": mark, "limit": {"until": "x", "rest": "engine"}}), "waiting")
        self.assertEqual(self.tab({"id": "T2", "status": "done", "limit": {"until": "x"}}), "done")

    def test_the_row_says_what_it_waits_for_once(self):
        plain = "not finished · nothing is needed from you now"
        self.assertEqual(self.note({"parked": {"note": "waits for the supplier"}, "left": "the paid run"}), "waits for the supplier")
        self.assertEqual(self.note({"parked": {"note": "the paid run"}, "left": "the paid run"}), plain)   # LEFT is on the row already
        self.assertEqual(self.note({"parked": {"note": ""}}), plain)

    def test_waiting_tab_reuses_existing_tab_controls(self):
        self.assertNotIn('data-f="parked"', HTML)
        self.assertNotIn('id="n-parked"', HTML)
        self.assertIn('data-f="waiting"', HTML)
        self.assertIn('id="n-waiting"', HTML)
        self.assertNotIn('TAB_NOTE={parked', PAGE)
        self.assertEqual(run("console.log(JSON.stringify(Object.keys(TAB_NOTE)));"), [])

    def test_the_row_says_what_it_waits_for_and_since_when(self):
        html, when = self.line({"parked": {"note": "the supplier's answer", "at": "2026-12-04T09:30:00Z"}, "left": "the paid run"})
        self.assertTrue(when)
        self.assertEqual(html, '<div class="row-park clamp"><b>waits for:</b> the supplier&#39;s answer</div>'
                               f'<div class="row-since clamp">since {when}</div>')
        # a note that says "waits for" itself says it once
        for note in ("waits for the supplier", "Waiting on the supplier", "it is waiting for the supplier"):
            self.assertEqual(self.line({"parked": {"note": note}})[0],
                             '<div class="row-park clamp"><b>waits for:</b> the supplier</div>', note)
        # no time, or one that is none: no "since"
        self.assertNotIn("row-since", self.line({"parked": {"note": "x", "at": "not a time"}})[0])
        self.assertIn("&lt;img src=x&gt;", self.line({"parked": {"note": "<img src=x>"}})[0])

    def test_a_row_without_a_note_of_its_own_keeps_the_plain_words(self):
        plain = '<div class="row-park clamp"><b>waiting</b> not finished · nothing is needed from you now</div>'
        self.assertEqual(self.line({"parked": {"note": ""}})[0], plain)
        self.assertEqual(self.line({"parked": {"note": "the paid run"}, "left": "the paid run"})[0], plain)   # LEFT is on the row already
        html, when = self.line({"parked": {"at": "2026-12-04T09:30:00Z"}})
        self.assertEqual(html, plain + f'<div class="row-since clamp">since {when}</div>')

    def test_the_row_says_why_it_waits_and_when_only_its_report_keeps_it_open(self):
        # the server's own sentence (parked.why) goes into the small line, after "since": escaped, cut after three
        # lines like the row's other lines, and whole in the line's hover text
        at = "2026-12-04T09:30:00Z"
        html, when = self.line({"parked": {"note": "the PyPI release", "at": at, "on": "you",
                                           "why": 'you wrote: "Leave the <PyPI> release for later"'}})
        said = "you wrote: &quot;Leave the &lt;PyPI&gt; release for later&quot;"
        self.assertEqual(html, '<div class="row-park clamp"><b>waits for:</b> the PyPI release</div>'
                               f'<div class="row-since clamp" title="{said}">since {when} · {said}</div>')
        # no time: the sentence alone. a sentence that only repeats the note is left out
        self.assertEqual(self.line({"parked": {"note": "the nightly build", "on": "outside",
                                               "why": " it waits for something outside the thread "}})[0],
                         '<div class="row-park clamp"><b>waits for:</b> the nightly build</div>'
                         '<div class="row-since clamp" title="it waits for something outside the thread">'
                         'it waits for something outside the thread</div>')
        self.assertNotIn("row-since", self.line({"parked": {"note": "the nightly build", "why": "the nightly build"}})[0])
        # only its agent's report keeps it open: it waits for nobody, and the label says so
        why = "only its agent's report still lists this as open; the orchestrator found nobody it waits for"
        html, when = self.line({"parked": {"note": "the paid run", "at": at, "on": "report", "why": why}, "left": "the paid run"})
        said = "only its agent&#39;s report still lists this as open; the orchestrator found nobody it waits for"
        self.assertEqual(html, '<div class="row-park clamp"><b>kept open by its report</b></div>'
                               f'<div class="row-since clamp" title="{said}">since {when} · {said}</div>')
        # a note of its own stays after the label
        self.assertEqual(self.line({"parked": {"note": "publishing is put off", "on": "report"}})[0],
                         '<div class="row-park clamp"><b>kept open by its report:</b> publishing is put off</div>')
        # an older server sends neither field: the row is as it was
        self.assertEqual(self.line({"parked": {"note": "the supplier"}})[0],
                         '<div class="row-park clamp"><b>waits for:</b> the supplier</div>')
        self.assertRegex(CSS, r"\.row-since\{")

    def test_a_park_the_board_gave_back_has_its_own_words(self):
        # the orchestrator wanted to put the thread aside without a ground and the board gave it back (kind "park-returned")
        dec = "console.log(JSON.stringify(decLine({id:'T2',lastDecision:%s})));"
        self.assertIn("orchestrator: not put aside: no ground · nobody is waited for",
                      run(dec % "{kind:'park-returned',short:'nobody is waited for',at:'a'}"))
        self.assertIn("orchestrator: not put aside: no ground", run(dec % "{kind:'park-returned',words:'park-returned',at:'a'}"))
        # the board sent the agent on instead (unparked): that decision keeps the words it has
        self.assertIn("orchestrator: sent the next step",
                      run(dec % "{kind:'continue',words:'sent the next step',unparked:true,at:'a'}"))

    def test_the_page_says_asks_you_where_the_server_says_parked(self):
        # the orchestrator's decision on the row
        dec = "console.log(JSON.stringify(decLine({id:'T2',lastDecision:%s})));"
        html = run(dec % "{kind:'park',words:'parked',short:'waits for the supplier',at:'a'}")
        self.assertIn("orchestrator: asks you · waits for the supplier", html)
        self.assertNotIn("parked", html)
        self.assertIn("orchestrator: sent the next step", run(dec % "{kind:'continue',words:'sent the next step',at:'a'}"))
        # the orchestrator's overview under its own answers
        body = (func("lastActivity") + func("sinceLine")
                + "S.threads={T12:{id:'T12',status:'need',parked:{note:'x'},updated:'2026-12-04T12:00:00Z'}};"
                  "console.log(JSON.stringify(sinceLine({answer:'T12 can wait',answeredAt:'2026-12-04T10:00:00Z'})));")
        self.assertIn("</a> needs you", run(body))
        self.assertNotIn("waiting, asks nothing", PAGE)

    def test_since_line_names_only_threads_that_ask_you(self):
        # 11 Dec: "since this answer: T112 working now, asks nothing" said nothing; done and working threads are left out
        def since(ths, perms=()):
            return run(func("lastActivity") + func("sinceLine")
                       + f"S.threads={json.dumps(ths)}; S.permissions={json.dumps(list(perms))};"
                         "console.log(JSON.stringify(sinceLine({answer:'T12 T13 T14 T15',answeredAt:'2026-12-04T10:00:00Z'})));")
        later = "2026-12-04T12:00:00Z"
        quiet = {"T12": {"id": "T12", "status": "working", "run": "running", "updated": later},
                 "T13": {"id": "T13", "status": "done", "updated": later}}
        self.assertEqual(since(quiet), "")                          # nothing useful left: no line at all
        html = since({**quiet, "T14": {"id": "T14", "status": "need", "needs": "pick a name", "updated": later},
                      "T15": {"id": "T15", "status": "working", "run": "running", "updated": later}},
                     [{"thread": "T15", "state": "waiting"}])
        self.assertIn("T14</a> asks: pick a name", html)
        self.assertIn("T15</a> waits for your answer on a step", html)
        self.assertNotIn("T12", html)
        self.assertNotIn("T13", html)
        self.assertNotIn('"working now, asks nothing"', PAGE)

    def test_a_parked_row_recommends_nothing_and_never_offers_accept(self):
        # "accept as done" is drawn only for a complete thread, and a parked one is never complete
        self.assertIn('t.complete ? doneBtn+optBtns : optBtns', PAGE)
        self.assertIn('class="act${parked(t)?"":" primary"}" data-act-cont=', PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class RawAnswerButtons(unittest.TestCase):
    def test_buttons_under_an_unsummarized_answer_are_not_sticky(self):
        self.assertRegex(CSS, r"\.quick\.flat\{position:static")
        self.assertIn("ansRaw?qHtml.replace('class=\"quick\"','class=\"quick flat\"')", PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class ShortWhy(unittest.TestCase):
    LONG = ("the thread's goal (0.1.5 wheel, four operations, local fixture, 190 tests) is met. the last answer was "
            "read-only. nothing is left to do here and the owner only needs to confirm. "
            "· the board kept this for you: a release question.")

    def line(self, setup):
        return run("const t={id:'T15',lastDecision:{kind:'complete',words:'done',short:'goal met',reason:"
                   + json.dumps(self.LONG) + ",at:'2026-12-04T10:00:00Z'}};" + setup
                   + "console.log(JSON.stringify(decLine(t)));")

    def test_closed_by_default(self):
        self.assertNotIn("row-dec-why", self.line(""))

    def test_open_shows_at_most_about_120_chars_and_more(self):
        html = self.line("openWhy.set('T15',decKey(t.lastDecision));")
        why = re.search(r'<div class="row-dec-why">(.*?) <button', html).group(1)
        self.assertLessEqual(len(why), 121)
        self.assertTrue(why.endswith("…"))
        self.assertIn('data-why-more="T15"', html)
        self.assertIn(">more<", html)

    def test_more_shows_all(self):
        html = self.line("openWhy.set('T15',decKey(t.lastDecision)); moreWhy.add('T15');")
        self.assertIn("release question", html)
        self.assertIn(">less<", html)

    def test_short_reason_has_no_more(self):
        html = run("const t={id:'T1',lastDecision:{kind:'continue',reason:'next step is clear.',at:'a'}};"
                   "openWhy.set('T1',decKey(t.lastDecision)); console.log(JSON.stringify(decLine(t)));")
        self.assertIn("next step is clear.", html)
        self.assertNotIn("data-why-more", html)

    def test_closes_when_the_decision_changes(self):
        html = self.line("openWhy.set('T15',decKey(t.lastDecision)); t.lastDecision={...t.lastDecision,at:'later'};")
        self.assertNotIn("row-dec-why", html)
        # and it stays closed: the same decision again doesn't reopen it
        again = self.line("openWhy.set('T15','old'); decLine(t);")
        self.assertNotIn("row-dec-why", again)


@unittest.skipUnless(NODE, "node is not installed")
class BareLinks(unittest.TestCase):
    def md(self, s):
        return run(f"console.log(JSON.stringify(md({json.dumps(s)})));")

    def test_bare_url_in_parentheses(self):
        html = self.md("PR #208 (https://github.com/example-org/app/pull/208) is still open.")
        self.assertIn('<a href="https://github.com/example-org/app/pull/208" target="_blank" '
                      'rel="noopener noreferrer">https://github.com/example-org/app/pull/208</a>) is', html)

    def test_trailing_dot_and_comma_stay_outside(self):
        html = self.md("see https://example.com/a. and https://example.com/b, too")
        self.assertIn('href="https://example.com/a"', html)
        self.assertIn('href="https://example.com/b"', html)
        self.assertIn("</a>. and", html)
        self.assertIn("</a>, too", html)

    def test_balanced_parentheses_stay_inside(self):
        html = self.md("https://en.wikipedia.org/wiki/Foo_(bar)")
        self.assertIn('href="https://en.wikipedia.org/wiki/Foo_(bar)"', html)

    def test_query_string_and_no_attribute_break_out(self):
        html = self.md('x https://a.example/?q=1&r=2" onmouseover="alert(1)')
        self.assertIn('href="https://a.example/?q=1&amp;r=2"', html)
        self.assertNotIn('onmouseover="', html)

    def test_markdown_links_are_not_linked_twice(self):
        html = self.md("[the PR](https://example.com/pr/1) and http://127.0.0.1:8765/#T14")
        self.assertEqual(html.count("<a "), 2)
        self.assertIn('data-go="T14"', html)
        self.assertIn(">the PR</a>", html)

    def test_bare_windows_path_uses_the_open_action(self):
        html = self.md(r"written to C:\Users\person\board\index.html.")
        self.assertIn(r'<a href="#" class="loc" data-open="C:\Users\person\board\index.html"', html)
        self.assertIn("</a>.", html)

    def inl(self, s):
        return run(f"console.log(JSON.stringify(inl({json.dumps(s)})));")

    def test_path_in_backticks(self):
        self.assertEqual(self.inl(r"see `C:\x\y.txt` now"),
                         r'see <code class="ic"><span class="fpath" data-fpath="C:\x\y.txt">C:\x\y.txt</span></code> now')

    def test_url_in_backticks(self):
        self.assertEqual(self.inl("at `https://a.example/c` ok"),
                         'at <code class="ic"><a href="https://a.example/c" target="_blank" '
                         'rel="noopener noreferrer">https://a.example/c</a></code> ok')

    def test_path_with_spaces_is_not_half_linked(self):
        for s in (r"C:\Program Files\x", r"in C:\Program Files (x86)\app\run.exe."):
            self.assertNotIn("<a ", self.md(s), s)

    def test_two_paths_in_one_line_are_both_linked(self):
        self.assertEqual(self.md(r"C:\a.txt and D:\b.txt").count('class="loc"'), 2)

    def test_markdown_path_link_still_works(self):
        html = self.md(r"[the file](C:\x\y.txt)")
        self.assertEqual(html.count("<a "), 1)
        self.assertIn(">the file</a>", html)


@unittest.skipUnless(NODE, "node is not installed")
class NoNoneButtons(unittest.TestCase):
    def junk(self, o):
        return run(f"console.log(JSON.stringify(junkOpt({json.dumps(o)})));")

    def test_none_like_options_are_dropped(self):
        for o in ({"label": "none", "text": "none"}, {"label": "Nothing."}, {"label": "N/A", "text": "x"},
                  {"label": "go", "text": "none"}, {"label": "", "text": ""}, {"label": "empty"}, {"label": "(none)"}):
            self.assertTrue(self.junk(o), o)

    def test_real_options_stay(self):
        for o in ({"label": "close thread", "text": "Close T16."}, {"label": "none of these: ask me", "text": "x"},
                  {"label": "continue"}):
            self.assertFalse(self.junk(o), o)

    def test_row_and_panel_buttons_skip_them(self):
        for html in page_run("""
          t.options=[{label:"none",text:"none"},{label:"Proceed",text:"go"}]; renderPanel();
          console.log(JSON.stringify([rowActs(t).acts,$("conv").innerHTML]));
        """):
            self.assertNotIn(">none<", html)
            self.assertIn(">Proceed<", html)


@unittest.skipUnless(NODE, "node is not installed")
class OneAcceptButton(unittest.TestCase):
    """11 Dec: a complete thread showed the board's own "accept as done" and the agent's own "Accept as done" option
    side by side. When the thread is complete, an option that only closes it is not drawn anywhere."""

    def drop(self, o, complete=True):
        return run(f"console.log(JSON.stringify(dropOpt({{complete:{json.dumps(complete)}}},{json.dumps(o)})));")

    def test_close_labels_dropped_on_complete_thread(self):
        for lb in ("Accept as done", "accept as done.", "Close thread", "close this thread", "Move to done",
                   "Mark as done", "Done", "ACCEPT IT AS DONE", "Close it"):
            self.assertTrue(self.drop({"label": lb, "text": "The work is done: close this thread."}), lb)

    def test_other_options_and_open_threads_keep_them(self):
        for lb in ("check quality", "Push the fix", "Accept as done and deploy", "Close the old PR", "done with review?"):
            self.assertFalse(self.drop({"label": lb, "text": "x"}), lb)
        self.assertFalse(self.drop({"label": "Accept as done", "text": "close it"}, complete=False))

    def test_row_and_panel_offer_one_accept(self):
        for html in page_run("""
          t.complete=true; t.options=[{label:"Accept as done",text:"close it"},{label:"Verify",text:"verify"}];
          renderPanel(); console.log(JSON.stringify([rowActs(t).acts,$("conv").innerHTML]));
        """):
            self.assertEqual(html.lower().count(">accept<"), 1)
            self.assertIn(">Verify<", html)


@unittest.skipUnless(NODE, "node is not installed")
class PermissionCards(unittest.TestCase):
    """A step that comes to the user says why, in the policy's own words. A step the orchestrator is still deciding
    is no card: the thread only says that a step is being checked."""

    PERMS: ClassVar[list[dict[str, Any]]] = [{"id": "p1", "thread": "T3", "state": "waiting", "tool": "Bash",
                                              "policy": {"classes": ["production"], "why": " only you decide this: changing production "}},
                                             {"id": "p2", "thread": "T3", "state": "deciding", "tool": "Bash"},
                                             {"id": "p3", "thread": "T4", "state": "deciding", "tool": "Bash"},
                                             {"id": "p4", "thread": "T5", "state": "allowed", "tool": "Bash", "by": "orchestrator"},
                                             {"id": "p5", "thread": "T6", "state": "waiting", "tool": "Bash"}]

    def ask(self, expr):
        return run(f"S.permissions={json.dumps(self.PERMS)}; console.log(JSON.stringify({expr}));")

    def test_only_a_step_that_waits_for_the_user_is_a_card(self):
        self.assertEqual(self.ask("['T3','T4','T5','T6'].map(id=>waitingPerms(id).map(p=>p.id))"), [["p1"], [], [], ["p5"]])

    def test_the_card_says_why_above_its_buttons(self):
        self.assertEqual(self.ask("S.permissions.map(permWhy)"), ["only you decide this: changing production", "", "", "", ""])
        self.assertEqual(run("console.log(JSON.stringify([permWhy(null),permWhy({}),permWhy({policy:null})]));"), ["", "", ""])
        # escaped, right above the buttons every card has
        self.assertIn('${why?`<div class="perm-why">${esc(why)}</div>`:""}<div class="row">'
                      '<button class="button primary" data-perm="${esc(p.id)}" data-allow="1">allow</button>', PAGE)
        self.assertIn('${youWhy?`<div class="row-why clamp">${esc(youWhy)}</div>`:""}', PAGE)     # and on the thread's row
        self.assertRegex(CSS, r"\.perm-why\{")

    def test_a_step_the_orchestrator_checks_is_only_a_hint(self):
        self.assertEqual(self.ask("['T3','T4','T5','T6'].map(checking)"), [True, True, False, False])
        self.assertIn('running&&checking(t.id) ? "the orchestrator is checking a step."', PAGE)
        self.assertIn('(!perms.length&&checking(t.id) ? "the orchestrator is checking a step…" : "working now…")', PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class StandingNo(unittest.TestCase):
    """A step the user refused on a permission card stays refused until they write to the thread again: the board
    refuses it by itself and nobody asks. 11 Dec: the page no longer draws a note for it ("your no stands: <command>…"
    read as nonsense); a step nobody answered in time is still named under the message it was tried in."""

    def ask(self, expr):
        return run(f"console.log(JSON.stringify({expr}));")

    def test_the_open_thread_draws_no_note_for_a_standing_no(self):
        self.assertNotIn("Your no stands", PAGE)
        self.assertNotIn("Write to this thread to lift it", PAGE)
        self.assertNotIn("noLines", PAGE)
        self.assertNotRegex(CSS, r"\.no-stands\{")
        # nor a history line: a "your no" try is left out where the tries are gathered under their messages
        self.assertIn('permBy(p)&&p.by!=="your no"', PAGE)

    def test_the_history_names_a_step_the_board_refused_for_the_user(self):
        msgs = [{"id": "m1", "thread": "T7", "at": "2026-12-04T02:20:00Z", "startedAt": "2026-12-04T02:20:01Z", "state": "answered"},
                {"id": "m2", "thread": "T7", "at": "2026-12-04T02:30:00Z", "startedAt": "2026-12-04T02:40:00Z", "state": "answered"},
                {"id": "m3", "thread": "T7", "at": "2026-12-04T02:41:00Z", "state": "queued"}]

        def tried(at, command="az containerapp update --name shop"):
            return {"id": "p" + at[14:19], "thread": "T7", "tool": "Bash", "input": {"command": command}, "state": "denied",
                    "auto": True, "by": "your no", "at": at}

        def owner(at):
            return self.ask(f"permOwner({json.dumps(tried(at))},{json.dumps(msgs)})")

        # who answered a request, in the page's words: this is the one the history names
        self.assertEqual(self.ask("[{by:'your no'},{by:'policy'},{by:'rule'},{by:'orchestrator'},{},null].map(permBy)"),
                         ["refused by your earlier no", "", "", "", "", ""])
        # a try belongs to the message it was made in: the latest one sent or started before it
        self.assertEqual(owner("2026-12-04T02:25:00Z"), "m1")
        self.assertEqual(owner("2026-12-04T02:35:00Z"), "m1")      # m2 was typed by then, but had not started
        self.assertEqual(owner("2026-12-04T02:42:00Z"), "m2")      # m3 still waits for the run to finish
        self.assertEqual(owner("2026-12-04T02:00:00Z"), "")        # before the thread's first message: nowhere
        # one quiet line per step, with how often it was tried and when last; escaped
        tries = [tried("2026-12-04T02:41:00Z"), tried("2026-12-04T02:43:00Z"), tried("2026-12-04T02:42:00Z", "rm -rf <build>")]
        html, last, once = self.ask(f"[byLines({json.dumps(tries)}), esc(hm('2026-12-04T02:43:00Z')), esc(hm('2026-12-04T02:42:00Z'))]")
        self.assertEqual(html, '<span class="perm-by">refused by your earlier no 2× · last ' + last
                               + ': <code>az containerapp update --name shop</code></span>'
                               + '<span class="perm-by">refused by your earlier no · ' + once
                               + ': <code>rm -rf &lt;build&gt;</code></span>')
        self.assertEqual(self.ask("[byLines([]), byLines(null)]"), ["", ""])
        # drawn in the message's own box, under its status line; such a step is no use of an "always allow"
        self.assertIn('const no=tried[m.id]?byLines(tried[m.id]):"";', PAGE)
        self.assertIn('<span class="st">${esc(st)}</span>${no}</div>`);', PAGE)
        self.assertIn("p.auto && !permBy(p)", PAGE)
        self.assertRegex(CSS, r"\.perm-by\{")


@unittest.skipUnless(NODE, "node is not installed")
class BoardSentMessages(unittest.TestCase):
    """11 Dec: a review request showed as "you · Independent architecture review (19:06)" and a review's must-fix
    items as a big "orchestrator decided" block. A message the board sent is one muted "board" line, never "you"."""

    def test_review_requests_and_review_fixes_read_as_the_board(self):
        said = run("console.log(JSON.stringify(["
                   "{text:'Independent architecture review (19:06)',review:'architecture'},"
                   "{text:'Independent quality review (19:06)',review:'quality',by_orch:true,orch_kind:'review'},"
                   "{text:'Orchestrator (from T131, independent quality review): must-fix items: x',by_orch:true,"
                   "orch_kind:'review-fix',orch_reason:'must-fix items from T131'},"
                   "{text:'hello'},{text:'Orchestrator: go on',by_orch:true,orch_kind:'continue'},null].map(boardSent)));")
        self.assertEqual(said, ["asked for an independent architecture review", "asked for an independent quality review",
                                "passed on the must-fix items from T131", "", "", ""])

    def test_the_threads_news_names_its_threads_and_so_does_the_answer(self):
        said = run("const m={text:'Events (board, 19:29): [soon] T127 paused: x \u00b7 [soon] T126 asks you: y \u00b7 "
                   "[soon] T126 asks you: z \u00b7 [soon] T123 asks you: w',by_orch:true,orch_kind:'events'};"
                   "console.log(JSON.stringify([boardSent(m), answerBy({id:'ORCH'},m), answerBy({id:'ORCH'},{text:'hi'}),"
                   " answerBy({id:'T5'},m)]));")
        self.assertEqual(said, ["news from T127, T126, T123", "orchestrator · on news from T127, T126, T123",
                                "orchestrator", "agent"])

    def test_the_conversation_draws_them_as_one_muted_line(self):
        self.assertIn("const fromBoard=boardSent(m);", PAGE)
        self.assertIn('<div class="message board"><details data-full="${esc(m.id)}:board"', PAGE)
        self.assertIn('<summary><span class="who">${esc(sender(m))}${esc(whenSuffix(m.at))}</span> ${esc(fromBoard)}', PAGE)
        # checked before the orchestrator's and the user's own boxes, so neither label reaches it
        self.assertLess(PAGE.index("if(fromBoard){"), PAGE.index("} else if(m.by_orch){"))
        self.assertRegex(CSS, r"\.message\.board\{")

    def test_work_threads_hide_internal_kitchen_prompts_while_keeping_orch(self):
        self.assertIn("const internalPrompt=!orchT&&(!!fromBoard||!!m.by_orch||(!!m.from_agent&&(m.decider===\"orchestrator\"||m.decider===\"intake\")));", PAGE)
        self.assertIn("if(!internalPrompt){", PAGE)
        self.assertLess(PAGE.index("if(fromBoard){"), PAGE.index("} else if(m.by_orch){"))
        self.assertRegex(CSS, r"\.message\.board\{")


@unittest.skipUnless(NODE, "node is not installed")
class DecideAgain(unittest.TestCase):
    """ "decide again" is offered exactly where the server decides a thread again (decisions.waiting_threads): the
    page data marks such a thread (redecidable), and the row and the open chat follow that mark alone, nothing
    narrower and nothing wider. Which threads the server marks (a question the orchestrator put to the user stays
    theirs until they answer it, so it is never marked, snoozed or not), drawn by this page's own row and chat code,
    is in tests/test_decide_again_marks.py."""

    WAITS: ClassVar[dict[str, Any]] = {"id": "T12", "status": "need", "parked": {"note": "waits for the supplier"}}
    ASKED: ClassVar[dict[str, Any]] = {"id": "T12", "status": "need", "needs": "Which design?",
                                       "lastDecision": {"kind": "ask-user", "at": "2026-12-04T10:00:00Z"}}

    def can(self, thread, messages=()):
        return run(f"S.messages={json.dumps(list(messages))}; console.log(JSON.stringify(redecidable({json.dumps(thread)})));")

    def msg(self, at, **more):
        return dict({"thread": "T12", "state": "answered", "at": at, "answer": "x", "summary": "s"}, **more)

    def test_a_thread_the_server_marks_can_be_decided_again(self):
        self.assertTrue(self.can(dict(self.WAITS, redecidable=True)))
        self.assertFalse(self.can(self.WAITS))

    def test_the_page_keeps_no_rule_of_its_own(self):
        # the server's mark decides, whatever else the thread shows: one the server takes is offered where a reading
        # of the page's own would hide it (a question of its own, a row that is not parked, a note that it is being
        # decided while nothing decides it), and one it leaves unmarked is not offered, parked or not
        ran = [self.msg("2026-12-04T09:00:00Z")]
        for thread in (self.WAITS, self.ASKED, dict(self.ASKED, snoozeUntil="2099-01-01T00:00:00Z"),
                       dict(self.WAITS, needs="Which design?"), {"id": "T12", "status": "need", "needs": ""},
                       dict(self.WAITS, needs="the orchestrator is deciding this…")):
            self.assertTrue(self.can(dict(thread, redecidable=True), ran), thread)
            self.assertFalse(self.can(thread, ran), thread)

    def test_never_for_the_orchestrator(self):
        self.assertFalse(self.can(dict(self.WAITS, id="ORCH", redecidable=True)))
        self.assertFalse(self.can(None))

    def test_the_button_is_quiet_and_says_what_it_does(self):
        self.assertEqual(run("console.log(JSON.stringify(againBtn('T12')));"),
                         '<button class="again" data-redecide="T12" title="ask the orchestrator to decide this thread again '
                         'under your current rules">decide again</button>')
        self.assertIn('data-redecide="T&quot;1"', run("""console.log(JSON.stringify(againBtn('T"1')));"""))
        self.assertRegex(CSS, r"\.again\{")

    def test_not_on_a_row_whose_wait_the_board_never_skips(self):
        # parked in the merge queue, on its review or on Windows verification, as the server sends such a thread:
        # unmarked (that the server refuses it and leaves it unmarked, T31, T32 and T34, is checked in
        # tests/test_decide_again_marks.py). Its row offers nothing but the wait's words, so this page test can fail
        # for the row's own drawing, not for the server's mark
        for wait, says in (({"trunkQueue": {"state": "queued"}}, "in the merge queue"),
                           ({"waitingReview": "T9"}, "waiting for its review"),
                           ({"waitingWinVerify": {"branch": "f"}}, "waiting for Windows verification")):
            t = dict(self.WAITS, id="T1", driver="board", run="idle", tab="waiting", **wait)
            # the whole page's own functions, on the thread as the server sends it
            got = page_run(f"Object.assign(t,{json.dumps(t)}); S.messages=[]; S.permissions=[]; const r=rowActs(t);"
                           "console.log(JSON.stringify([redecidable(t), r.acts, r.again]));")
            self.assertEqual(got, [False, f'<span class="number">{says}</span>', ""], wait)

    def test_nor_in_the_open_thread_while_the_board_holds_it(self):
        # the open chat follows the row, on the thread as the server sends it: on its review, Windows verification, a
        # probe or the merge queue it comes unmarked (that the server leaves it so, T31 to T34, is checked in
        # tests/test_decide_again_marks.py), and the chat offers neither the thread's buttons, which it hides for
        # the wait itself, nor "decide again"; the same parked thread without such a wait, marked as the server marks
        # it, keeps both
        parked = {"needs": "", "parked": {"note": "waits for the supplier"},
                  "options": [{"label": "Ship it", "text": "Ship it now"}]}
        answer = {"id": "m1", "thread": "T1", "state": "answered", "at": "2026-12-27T09:00:00Z",
                  "answer": "Built it.", "summary": "Built it."}
        for wait in ({}, {"trunkQueue": {"state": "queued"}}, {"waitingReview": "T9"},
                     {"waitingWinVerify": {"branch": "f"}}, {"waitingProbe": "T8"}):
            t = dict(parked, id="T1", status="need", driver="board", run="idle", **wait,
                     **({} if wait else {"redecidable": True}))
            got = page_run(f"Object.assign(t,{json.dumps(t)}); S.messages=[{json.dumps(answer)}]; S.permissions=[];"
                           "renderPanel(); const tab=tabOf(t), r=rowActs(t,[],tab), chat=$('conv').innerHTML;"
                           "console.log(JSON.stringify([tab, redecidable(t), r.acts.includes('data-act-opt'), r.again!=='',"
                           " chat.includes('data-i=\"0\"'), chat.includes('data-redecide')]));")
            want = ["waiting", False, False, False, False, False] if wait else ["need", True, True, True, True, True]
            self.assertEqual(got, want, wait)

    def test_the_row_and_the_open_thread_follow_the_servers_mark(self):
        # one rule for both: marked, the row and the open chat offer "decide again" after the thread's own buttons;
        # unmarked, neither does, whatever the thread shows: parked (snoozed or not), a question the orchestrator put
        # to the user (snoozed or not), a question of its own, a lost decision, on hold (snoozed), its review's
        # verdict last. Every one keeps its own buttons, on the row and in the chat. Which of them the server marks,
        # with every case this test once held, is in tests/test_decide_again_marks.py
        opts = {"options": [{"label": "Ship it", "text": "Ship it now"}]}
        parked = dict(opts, needs="", parked={"note": "waits for the supplier"})
        asked = dict(opts, needs="Ship it?", lastDecision={"kind": "ask-user", "at": "2026-12-27T10:00:00Z"})
        later, hold = {"snoozeUntil": "2099-01-01T00:00:00Z"}, {"hold": {"by": "user", "why": "later"}}
        answer = {"id": "m1", "thread": "T1", "state": "answered", "at": "2026-12-27T09:00:00Z",
                  "answer": "Built it.", "summary": "Built it."}
        verdict = dict(answer, id="m2", at="2026-12-27T09:30:00Z", answer="quality: nothing to fix.",
                       summary="quality: nothing to fix.", review="quality", reviewThread="T9")
        cases = (("parked", parked, [answer]), ("parked, snoozed", dict(parked, **later), [answer]),
                 ("asked", asked, [answer]), ("asked, snoozed", dict(asked, **later), [answer]),
                 ("a question of its own", dict(opts, needs="Which colour?"), [answer]),
                 ("its decision lost", dict(opts, needs=""), [answer]),
                 ("on hold, snoozed", dict(parked, **hold, **later), [answer]),
                 ("a review's verdict last", parked, [answer, verdict]))
        for name, fields, messages in cases:
            for marked in (True, False):
                t = dict({"id": "T1", "status": "need", "driver": "board", "run": "idle"}, **fields,
                         **({"redecidable": True} if marked else {}))
                got = page_run(f"Object.assign(t,{json.dumps(t)}); S.messages={json.dumps(messages)}; S.permissions=[];"
                               "renderPanel(); const r=rowActs(t,waitingPerms(t.id),tabOf(t)), chat=$('conv').innerHTML;"
                               "console.log(JSON.stringify([r.again.includes('data-redecide'), chat.includes('data-redecide'),"
                               " r.acts.includes('data-act-opt'), chat.includes('data-i=\"0\"')]));")
                self.assertEqual(got, [marked, marked, True, True], (name, marked))

    def test_a_message_the_board_accepts_takes_it_away_at_once(self):
        # the server never decides a thread again whose latest message is not answered yet: once the board accepts a
        # message (its reply carries only part of the thread), the row and the open chat drop "decide again" at once,
        # before the thread's next update arrives. A reply for a message the page already had changes nothing
        t = {"id": "T1", "status": "need", "driver": "board", "run": "idle", "needs": "", "redecidable": True,
             "parked": {"note": "waits for the supplier"}, "options": [{"label": "Ship it", "text": "Ship it now"}]}
        answer = {"id": "m1", "thread": "T1", "state": "answered", "at": "2026-12-27T09:00:00Z",
                  "answer": "Built it.", "summary": "Built it."}
        sent = {"id": "m2", "thread": "T1", "state": "queued", "text": "Ship it now", "at": "2026-12-27T10:00:00Z"}
        shown = ("renderPanel(); out.push([rowActs(t,[],tabOf(t)).again.includes('data-redecide'),"
                 " $('conv').innerHTML.includes('data-redecide'), 'redecidable' in t]);")
        got = page_run(f"Object.assign(t,{json.dumps(t)}); S.messages=[{json.dumps(answer)}]; S.permissions=[]; const out=[];"
                       + shown
                       + f"applySent('T1',{{message:{json.dumps(answer)},thread:{{id:'T1',status:'need'}}}});" + shown
                       + f"applySent('T1',{{message:{json.dumps(sent)},thread:{{id:'T1',status:'need',needs:''}}}});"
                       + shown + "console.log(JSON.stringify(out));")
        self.assertEqual(got, [[True, True, True], [True, True, True], [False, False, False]])

    def test_it_is_on_the_waiting_row_and_in_the_open_thread(self):
        self.assertIn('return {acts,again:redecidable(t)?againBtn(t.id):""}; }', PAGE)
        self.assertIn('<td>${acts||again?`<div class="acts">${acts}${again}</div>`:"—"}</td>', PAGE)
        self.assertIn('+(redecidable(t)?againBtn(t.id):"");', PAGE)

    def test_it_asks_for_this_thread_only_and_names_an_older_server(self):
        self.assertIn('post("/api/redecide",{threads:[id]})', PAGE)
        self.assertIn("status(err.status===404?OLD_SERVER:err.message,true)", PAGE)

    def test_a_refused_request_carries_its_status(self):
        # a 404 is a route this server doesn't have yet; a 409 is the server's own "no", with its reason
        body = ("const BOARD_TOKEN='', SIGNED_OUT='signed out';" + const("POST_WAIT") + const("NO_ANSWER") + afunc("post")
                + "const answers={'/a':[404,{error:'not found'}],'/b':[409,{error:'nothing can be decided again'}],'/c':[401,{}],"
                  "'/d':[500,null],'/e':[200,{ok:true,redeciding:['T12']}]};"
                  "globalThis.fetch=async p=>({ok:answers[p][0]===200,status:answers[p][0],"
                  "json:async()=>{ if(answers[p][1]===null) throw new Error('no json'); return answers[p][1]; }});"
                  "(async()=>{ const out=[]; for(const p of Object.keys(answers)){"
                  " try{ out.push(await post(p,{})); }catch(e){ out.push([e.message,e.status??null]); } }"
                  " console.log(JSON.stringify(out)); })();")
        self.assertEqual(run(body), [["not found", 404], ["nothing can be decided again", 409], ["signed out", None],
                                     ["failed", 500], {"ok": True, "redeciding": ["T12"]}])

POLICY = {     # GET /api/policy, cut down to five kinds of steps: one moved by the user, one that can't be moved
    "preset": "balanced",
    "presets": [
        {"id": "hands-off", "about": "You are asked only about production.",
         "tiers": {"local-work": "thread", "push-feature": "thread", "merge-pr": "orchestrator", "production": "user", "only-you": "user"}},
        {"id": "balanced", "about": "Also yours: merging.",
         "tiers": {"local-work": "thread", "push-feature": "orchestrator", "merge-pr": "user", "production": "user", "only-you": "user"}},
        {"id": "strict", "about": "Everything that leaves this PC is yours.",
         "tiers": {"local-work": "thread", "push-feature": "user", "merge-pr": "user", "production": "user", "only-you": "user"}},
    ],
    "groups": [
        {"name": "the work itself", "classes": [
            {"id": "local-work", "title": "work in its own folder", "what": "changing and testing in the thread's own folder",
             "tier": "thread", "preset_tier": "thread", "fixed": False}]},
        {"name": "code hosting", "classes": [
            {"id": "push-feature", "title": "pushing its own branch", "what": "pushing commits to the thread's own branch",
             "tier": "thread", "preset_tier": "orchestrator", "fixed": False},
            {"id": "merge-pr", "title": "merging a pull request", "what": "merging into the main branch",
             "tier": "user", "preset_tier": "user", "fixed": False},
            {"id": "production", "title": "changing production", "what": "anything that changes a live system",
             "tier": "user", "preset_tier": "user", "fixed": False},
            {"id": "only-you", "title": "things only you have", "what": "a fact only you know",
             "tier": "user", "preset_tier": "user", "fixed": True}]},
    ],
    "limits": {"spend_per_step": 25, "continues_without_you": 20},
    "preset_limits": {"spend_per_step": 25, "continues_without_you": 12},
    "limit_about": {"spend_per_step": "money one step may cost", "continues_without_you": "steps in a row before it checks with you"},
    "tiers": ["thread", "orchestrator", "user"],
    "production_names": ["shop-live", "billing <db>"],
    "problems": [],
    "signature": "abc",
}
OLD_SERVER = "this board's server is older than its page: restart the board"


def who(expr, pol=None):
    """An expression over p, the policy as GET /api/policy describes it."""
    return run(f"const p={json.dumps(pol or POLICY)}; console.log(JSON.stringify({expr}));")


@unittest.skipUnless(NODE, "node is not installed")
class WhoDecides(unittest.TestCase):
    """The "who decides" panel (settings menu): the user's policy in plain words, each change saved at once."""

    def test_one_line_says_how_many_kinds_of_steps_each_decides(self):
        self.assertEqual(who("whoSummary(p)"), "You decide 3 kinds of steps, the orchestrator 0, the agents 2.")
        one = dict(POLICY, groups=[{"name": "code hosting", "classes": [POLICY["groups"][1]["classes"][2]]}])
        self.assertEqual(who("whoSummary(p)", one), "You decide 1 kind of step, the orchestrator 0, the agents 0.")

    def test_a_change_sends_every_choice_and_never_a_fixed_one(self):
        # POST /api/policy builds the moved kinds of steps from "classes" and the changed limits from "limits": a
        # body with one entry would put every other change back, so all of them go along
        self.assertEqual(who("whoChoices(p,'merge-pr','orchestrator')"),
                         {"local-work": "thread", "push-feature": "thread", "merge-pr": "orchestrator", "production": "user"})
        self.assertEqual(who("whoChoices(p,'push-feature','orchestrator')")["push-feature"], "orchestrator")     # reset
        self.assertEqual(who("whoLimits(p,'spend_per_step',40)"), {"spend_per_step": 40, "continues_without_you": 20})
        self.assertEqual(who("whoLimits(p,'continues_without_you',12)"), {"spend_per_step": 25, "continues_without_you": 12})

    def test_a_row_shows_who_decides_and_marks_a_change(self):
        same, moved, _, _, fixed = who("whoAll(p).map(c=>whoRow(c,p.tiers))")
        self.assertIn('<div class="who-title">work in its own folder</div>'
                      '<div class="who-about">changing and testing in the thread&#39;s own folder</div>', same)
        self.assertEqual(re.findall(r"<span>(.*?)</span>", same), ["agent", "orchestrator", "you"])
        self.assertEqual(re.findall(r'value="(\w+)"[^>]* checked', same), ["thread"])
        self.assertNotIn("changed", same)
        self.assertNotIn("disabled", same)
        # moved away from the starting point: marked, with the way back
        self.assertTrue(moved.startswith('<div class="who-row is-changed">'))
        self.assertIn('<span class="who-mark"><b>changed</b><button class="who-reset" data-who-reset="push-feature" '
                      'data-k="r:push-feature" title="back to the starting point: orchestrator">reset</button></span>', moved)
        self.assertEqual(re.findall(r'value="(\w+)"[^>]* checked', moved), ["thread"])
        # one that can't be moved shows its answer and takes no click
        self.assertEqual(fixed.count(" disabled>"), 3)
        self.assertIn("can't be changed", fixed)
        self.assertNotIn("data-who-reset", fixed)
        self.assertEqual(re.findall(r'value="(\w+)"[^>]* checked', fixed), ["user"])

    def test_limits_and_production_names(self):
        same, moved = who("Object.keys(p.limits).map(k=>whoLimit(p,k))")
        self.assertIn('<label class="who-about" for="who-l-spend_per_step">money one step may cost</label>', same)
        self.assertIn('id="who-l-spend_per_step" data-who-limit="spend_per_step" data-k="l:spend_per_step" value="25">', same)
        self.assertNotIn("changed", same)
        self.assertIn('<div class="who-row who-limit is-changed">', moved)
        self.assertIn('<b>changed</b><button class="who-reset" data-who-limit-reset="continues_without_you" '
                      'data-k="lr:continues_without_you" title="back to the starting point: 12">reset</button>', moved)
        names = who("whoNames(p)")
        self.assertIn('<span class="who-name">shop-live<button class="qb" data-who-name-x="shop-live"', names)
        self.assertIn('billing &lt;db&gt;<button class="qb" data-who-name-x="billing &lt;db&gt;"', names)
        self.assertNotIn("<db>", names)
        self.assertNotIn("none yet", names)
        self.assertIn('<span class="who-none">none yet</span>', who("whoNames(p)", dict(POLICY, production_names=[])))

    def test_repository_rules(self):
        pol = dict(POLICY, repo_steps=[{"id": "admin-merge", "title": "merging green pull requests with the admin bypass",
                                        "what": "merging a green pull request with the admin bypass"}],
                   repo_rules=[{"id": "r1", "repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "<merge> commits",
                                "added_by": "the user, via the orchestrator", "added_at": "2026-12-11T10:00:00+0100"}])
        html = who("whoRepoRules(p)", pol)
        self.assertIn('osnova-gmbh/board<button class="qb" data-who-rule-x="r1"', html)
        self.assertIn('<input type="checkbox" data-who-rule-step="r1" value="admin-merge" data-k="rs:r1:admin-merge" checked>', html)
        self.assertIn('data-who-rule-note="r1" data-k="rn:r1" maxlength="300" placeholder="a note (optional)" value="&lt;merge&gt; commits"', html)
        self.assertIn("added by the user, via the orchestrator · 2026-12-11", html)
        self.assertIn('id="who-rule-repo"', html)
        self.assertIn("data-who-rule-add", html)
        self.assertNotIn("<merge>", html)
        self.assertIn('<p class="who-none">none yet</p>', who("whoRepoRules(p)", dict(pol, repo_rules=[])))
        self.assertIn('<h3 class="who-h">repository rules</h3>', who("whoHtml(p,null,null)", pol))
        self.assertNotIn("repository rules", who("whoHtml(p,null,null)"))          # an older server: no section

    def test_the_panel_in_plain_words(self):
        html = who("whoHtml(p,null,null)")
        text = re.sub(r"<[^>]+>", " ", html)
        for words in ("look again at everything that waits",
                      "The orchestrator decides every waiting thread again under these rules. Threads that really need you stay with you.",
                      "starting point", "the work itself", "code hosting", "limits", "names of your production systems",
                      "A step that names one of these counts as production."):
            self.assertIn(words, text)
        self.assertNotRegex(text, r"(?i)\b(tiers?|class(es)?|presets?)\b")
        self.assertNotIn("who-problems", html)
        self.assertNotIn("who-ask", html)
        # the three starting points are buttons that say what they mean; the one in use is marked
        self.assertEqual(html.count('class="who-preset"'), 3)
        self.assertIn('data-who-preset="balanced" data-k="p:balanced" aria-pressed="true"><b>balanced</b><i>in use</i>'
                      '<span>Also yours: merging.</span></button>', html)
        self.assertIn('data-who-preset="strict" data-k="p:strict" aria-pressed="false"><b>strict</b>'
                      '<span>Everything that leaves this PC is yours.</span></button>', html)
        # top to bottom: look again, the starting point, the kinds of steps, the limits, the production names
        order = [html.index(x) for x in ("data-who-look", "data-who-preset", 'name="who-local-work"', "data-who-limit=", 'id="who-name"')]
        self.assertEqual(order, sorted(order))

    def test_problems_with_the_file_come_first(self):
        html = who("whoHtml(p,null,null)", dict(POLICY, problems=["unknown preset 'x': balanced applies", "limits: <b> must be a number"]))
        self.assertTrue(html.startswith('<div class="who-problems"><b>policy.json has problems:</b><ul>'
                                        '<li>unknown preset &#39;x&#39;: balanced applies</li>'
                                        '<li>limits: &lt;b&gt; must be a number</li></ul></div>'), html[:300])

    def test_another_starting_point_says_what_it_changes_before_it_applies(self):
        self.assertEqual(who("whoSwitch(p,'strict')"), [{"title": "pushing its own branch", "from": "thread", "to": "user"}])
        self.assertEqual(who("whoSwitch(p,'hands-off')"), [{"title": "merging a pull request", "from": "user", "to": "orchestrator"}])
        html = who("whoHtml(p,'strict',null)")
        self.assertIn('<div class="who-ask"><b>switch to strict?</b> then someone else decides 1 kind of step:'
                      '<ul><li>pushing its own branch: agent → you</li></ul>', html)
        self.assertIn("your own changes to single lines are dropped.", html)
        self.assertIn('<button class="button primary" data-who-go="strict" data-k="go">switch to strict</button>'
                      '<button class="button" data-who-stay data-k="stay">keep balanced</button>', html)
        self.assertLess(html.index('class="who-presets"'), html.index('class="who-ask"'))
        self.assertLess(html.index('class="who-ask"'), html.index('name="who-local-work"'))
        self.assertNotIn("who-ask", who("whoHtml(p,'balanced',null)"))            # the one in use asks nothing
        # nothing of the user's own to drop, and nothing that would change hands
        plain = json.loads(json.dumps(POLICY))
        plain["groups"][1]["classes"][0]["tier"] = "orchestrator"
        html = who("whoAskHtml(p,'balanced')", plain)
        self.assertIn("who decides each kind of step stays as it is now.", html)
        self.assertNotIn("dropped", html)

    def test_looking_again_names_the_threads(self):
        self.assertEqual(run("console.log(JSON.stringify([whoAgain(['T12','T31']),whoAgain([]),whoAgain(undefined)]));"),
                         ["The orchestrator is looking again at: T12, T31", "", ""])
        self.assertIn('<p class="who-looked">nothing is waiting</p>', who("whoHtml(p,null,{text:'nothing is waiting'})"))
        self.assertIn(f'<p class="who-looked err">{OLD_SERVER.replace(chr(39), "&#39;")}</p>',
                      who("whoHtml(p,null,{err:true,text:OLD_SERVER})"))
        self.assertNotIn("who-looked", who("whoHtml(p,null,null)"))

    def test_the_line_at_the_bottom_says_whether_it_is_saved(self):
        out = run("const at=Date.parse('2026-12-04T10:00:00Z');"
                  "console.log(JSON.stringify([whoState(0,{again:[]},false),whoState(1,{again:[],err:'x',at},true),"
                  "whoState(0,{again:[],err:'limit x must be a number, zero or more',at},true),whoState(0,{again:[],at},true),"
                  "whoState(0,{again:[],at},false),hm(at)]));")
        self.assertEqual(out[:4], [["", "saved · every change here saves at once"], ["", "saving…"],
                                   ["err", "not saved: limit x must be a number, zero or more"],
                                   ["err", "not saved yet: press enter"]])
        self.assertEqual(out[4], ["ok", "saved ✓ " + out[5]])

    FLOW = ("let whoPol=p, whoAsk=null, whoLooked=null, whoNote={again:[]}, whoSaving=0, whoJobs=0, whoChain=Promise.resolve();"
            "const drawn=[], sent=[], whoDraw=k=>drawn.push(k===undefined?null:k), whoFoot=()=>{};")

    def flow(self, body):
        """Run the panel's save queue (whoRun, whoSave, whoLook) with a post() of the test's own; body prints when the queue is empty."""
        return run(f"const p={json.dumps(POLICY)};" + self.FLOW + func("whoRun") + func("whoSave") + func("whoLook") + body)

    def test_two_quick_changes_go_one_after_the_other_each_on_the_servers_last_answer(self):
        out = self.flow(
            "const post=async(path,body)=>{ sent.push([path,body]); const next=JSON.parse(JSON.stringify(whoPol));"
            " whoAll(next).forEach(c=>{ if(body.classes[c.id]) c.tier=body.classes[c.id]; });"
            " return {ok:true,policy:next,redeciding:sent.length===1?['T12']:['T12','T31']}; };"
            "whoSave(q=>({classes:whoChoices(q,'merge-pr','orchestrator')}),'a');"
            "whoSave(q=>({classes:whoChoices(q,'production','orchestrator')}),'b');"
            "const during=whoState(whoSaving,whoNote,false)[1];"
            "whoChain.then(()=>console.log(JSON.stringify({sent,during,now:whoChoices(whoPol),again:whoAgain(whoNote.again),"
            "left:whoSaving,drawn,state:whoState(whoSaving,whoNote,false)[0]})));")
        first = {"local-work": "thread", "push-feature": "thread", "merge-pr": "orchestrator", "production": "user"}
        second = dict(first, production="orchestrator")              # the first change is in it: it is not put back
        self.assertEqual(out["sent"], [["/api/policy", {"classes": first}], ["/api/policy", {"classes": second}]])
        self.assertEqual(out["during"], "saving…")
        self.assertEqual(out["now"], second)
        self.assertEqual(out["again"], "The orchestrator is looking again at: T12, T31")      # each thread once
        self.assertEqual([out["left"], out["drawn"], out["state"]], [0, ["b"], "ok"])          # drawn once, when all are in

    def test_a_change_the_server_refuses_is_not_shown_as_saved(self):
        out = self.flow(
            "const post=async()=>{ throw Object.assign(new Error('things only you have can\\'t be moved'),{status:409}); };"
            "whoSave(q=>({classes:{'only-you':'thread'}}),'a');"
            "whoChain.then(()=>console.log(JSON.stringify([whoState(whoSaving,whoNote,false),whoPol===p,drawn])));")
        self.assertEqual(out, [["err", "not saved: things only you have can't be moved"], True, ["a"]])
        out = self.flow(
            "const post=async()=>{ throw new TypeError('fetch failed'); };"
            "whoSave(q=>({limits:whoLimits(q,'spend_per_step',40)}));"
            "whoChain.then(()=>console.log(JSON.stringify(whoState(whoSaving,whoNote,false))));")
        self.assertEqual(out, ["err", "not saved: no board connection"])

    def test_look_again_at_everything_that_waits(self):
        look = ("whoLook({}); whoChain.then(()=>console.log(JSON.stringify([sent,whoLooked,drawn])));")
        self.assertEqual(self.flow("const post=async(path,body)=>{ sent.push([path,body]); return {ok:true,redeciding:['T12','T31']}; };" + look),
                         [[["/api/redecide", {}]], {"text": "The orchestrator is looking again at: T12, T31"}, ["look"]])
        self.assertEqual(self.flow("const post=async()=>({ok:true,redeciding:[]});" + look)[1], {"text": "nothing is waiting"})
        # a server that has no such route yet (404), and the server's own "no" (409)
        refused = "const post=async()=>{ throw Object.assign(new Error('%s'),{status:%d}); };"
        self.assertEqual(self.flow(refused % ("not found", 404) + look)[1], {"err": True, "text": OLD_SERVER})
        self.assertEqual(self.flow(refused % ("nothing can be decided again", 409) + look)[1],
                         {"err": True, "text": "nothing can be decided again"})

    def test_an_older_server_gets_a_note_in_the_menu_and_no_panel(self):
        self.assertEqual(run("console.log(JSON.stringify(OLD_SERVER));"), OLD_SERVER)
        body = ("const SIGNED_OUT='signed out';" + afunc("whoLoad")
                + "const pol={groups:[],limits:{}}, answers=[[404,{error:'not found'}],[500,null],[200,{ok:true}],[200,null],[401,{}],[200,pol],'down'];"
                  "(async()=>{ const out=[]; for(const a of answers){"
                  " globalThis.fetch=async()=>{ if(a==='down') throw new TypeError('fetch failed');"
                  " return {ok:a[0]===200,status:a[0],json:async()=>{ if(a[1]===null) throw new Error('no json'); return a[1]; }}; };"
                  " try{ out.push(await whoLoad()); }catch(e){ out.push(e.message); } }"
                  " console.log(JSON.stringify(out)); })();")
        self.assertEqual(run(body), [OLD_SERVER, OLD_SERVER, OLD_SERVER, OLD_SERVER, "signed out", {"groups": [], "limits": {}},
                                     "no board connection."])
        timeout_body = ("const SIGNED_OUT='signed out';" + afunc("whoLoad")
                        + "const origSetTimeout=globalThis.setTimeout;"
                        + "globalThis.setTimeout=(fn,_ms)=>origSetTimeout(fn,10);"
                        + "globalThis.fetch=(_url,opts)=>new Promise((_res,rej)=>{ opts.signal.addEventListener('abort',()=>rej(new DOMException('aborted','AbortError'))); });"
                        + "(async()=>{ try{ await whoLoad(); console.log(JSON.stringify('unexpected')); }catch(e){ console.log(JSON.stringify([e.message, !!e.timeout])); } })();")
        self.assertEqual(run(timeout_body), ["no answer in time", True])
        # entering the settings view loads the policy; a failure is a line in the settings status, never a hang
        self.assertIn("try{ await whoOpen(); }", PAGE)
        self.assertIn('st.textContent=err.message||String(err); st.classList.add("err");', PAGE)
        self.assertIn("whoPol=await settingsOpen();", PAGE)

    def test_usage_component_distinguishes_unknown_measurements(self):
        component = func("usageHtml")
        data = {"note": "Estimates", "engines": [{"engine": "codex", "runs": 2, "measured_runs": 1,
                "tokens": 120, "spend_runs": 0, "estimated_spend": 0, "tracking": "subscription"}]}
        rendered = run(component + "\nconsole.log(JSON.stringify(usageHtml(" + json.dumps(data) + "))); ")
        self.assertIn("120 tokens", rendered)
        self.assertIn("Spend unknown", rendered)
        self.assertIn("1/2 runs measured", rendered)

    def test_usage_component_rounds_large_tokens_and_spend(self):
        component = func("usageHtml")
        data = {"note": "Estimates", "engines": [
            {"engine": "codex", "runs": 10, "measured_runs": 10, "tokens": 1000000028,
             "spend_runs": 10, "estimated_spend": 183.42, "tracking": "subscription"},
            {"engine": "claude", "runs": 5, "measured_runs": 5, "tokens": 183400000,
             "spend_runs": 5, "estimated_spend": 1240.0, "tracking": "subscription"},
            {"engine": "pi", "runs": 2, "measured_runs": 2, "tokens": 18200000,
             "spend_runs": 2, "estimated_spend": 2.45, "tracking": "paid"},
        ]}
        rendered = run(component + "\nconsole.log(JSON.stringify(usageHtml(" + json.dumps(data) + "))); ")
        self.assertIn("1.0B tokens", rendered)
        self.assertIn("$183 estimated", rendered)
        self.assertIn("183M tokens", rendered)
        self.assertIn("$1.2K estimated", rendered)
        self.assertIn("18M tokens", rendered)
        self.assertIn("$2.45 estimated", rendered)


@unittest.skipUnless(NODE, "node is not installed")
class PanelAndServerAgree(unittest.TestCase):
    """The panel's requests against the server's own policy code: board/policy.py, loaded on its own (as the tool-call
    hook loads it) with a policy file of its own, so neither the user's policy.json nor another test's board is touched.
    What the page sends is taken, and the description that comes back reads the way the panel shows it."""

    def setUp(self):
        import importlib.util
        import tempfile
        spec = importlib.util.spec_from_file_location("board_policy_for_the_page", ROOT / "board" / "policy.py")
        self.policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.policy)
        self.dir = tempfile.mkdtemp(prefix="board-who-test-")
        self.file = Path(self.dir) / "policy.json"
        self._env = os.environ.get("BOARD_POLICY")
        os.environ["BOARD_POLICY"] = str(self.file)

    def tearDown(self):
        if self._env is None:
            os.environ.pop("BOARD_POLICY", None)
        else:
            os.environ["BOARD_POLICY"] = self._env
        shutil.rmtree(self.dir, ignore_errors=True)

    def save(self, expr, pol):
        """Send what the page would send for `expr` (over p, the description it holds); returns the new description."""
        self.assertEqual(self.policy.save(who(expr, pol)), "")
        return self.policy.describe()

    def kinds(self, pol):
        return {c["id"]: c for g in pol["groups"] for c in g["classes"]}

    def test_the_servers_description_is_what_the_panel_reads(self):
        pol = self.policy.describe()
        self.assertEqual(pol["problems"], [])
        self.assertEqual([x["id"] for x in pol["presets"]], ["hands-off", "balanced", "strict"])
        self.assertEqual(pol["tiers"], ["thread", "orchestrator", "user"])
        n = who("whoCount(p)", pol)
        self.assertEqual(sum(n.values()), len(self.kinds(pol)))
        self.assertEqual(who("whoSummary(p)", pol),
                         f"You decide {n['user']} kinds of steps, the orchestrator {n['orchestrator']}, the agents {n['thread']}.")
        html = who("whoHtml(p,null,null)", pol)
        self.assertEqual(html.count('class="who-preset"'), 3)
        self.assertEqual(html.count('role="radiogroup"'), len(self.kinds(pol)))
        self.assertEqual(html.count("data-who-limit="), len(pol["limits"]))
        self.assertNotIn("<b>changed</b>", html)
        # the server's own words for the kinds of steps, the starting points and the limits carry no jargon either
        self.assertNotRegex(re.sub(r"<[^>]+>", " ", html), r"(?i)\b(tiers?|class(es)?|presets?)\b")

    def test_moving_one_kind_of_step_keeps_the_others_and_reset_puts_it_back(self):
        start = self.policy.describe()
        a, b = [c["id"] for c in self.kinds(start).values() if not c["fixed"] and c["tier"] == "orchestrator"][:2]
        one = self.save(f"{{classes:whoChoices(p,'{a}','user')}}", start)
        two = self.save(f"{{classes:whoChoices(p,'{b}','thread')}}", one)
        moved = {k: c["tier"] for k, c in self.kinds(two).items() if c["tier"] != c["preset_tier"]}
        self.assertEqual(moved, {a: "user", b: "thread"})                       # the second change kept the first
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["classes"], moved)
        self.assertEqual(who("whoAll(p).filter(c=>whoRow(c,p.tiers).includes('<b>changed</b>')).map(c=>c.id)", two), [a, b])
        back = self.save(f"{{classes:whoChoices(p,'{a}',whoAll(p).find(c=>c.id==='{a}').preset_tier)}}", two)
        self.assertEqual({k: c["tier"] for k, c in self.kinds(back).items() if c["tier"] != c["preset_tier"]}, {b: "thread"})

    def test_a_fixed_kind_of_step_is_refused_and_never_sent(self):
        pol = self.policy.describe()
        fixed = next(c for c in self.kinds(pol).values() if c["fixed"])
        self.assertNotIn(fixed["id"], who("whoChoices(p)", pol))
        other = next(t for t in pol["tiers"] if t != fixed["tier"])
        self.assertTrue(self.policy.save({"classes": {fixed["id"]: other}}))        # the server says why not
        self.assertFalse(self.file.exists())                                         # and writes nothing

    def test_limits_and_production_names(self):
        start = self.policy.describe()
        k1, k2 = list(start["limits"])[:2]
        one = self.save(f"{{limits:whoLimits(p,'{k1}',{start['limits'][k1] + 7})}}", start)
        two = self.save(f"{{limits:whoLimits(p,'{k2}',0.5)}}", one)
        self.assertEqual({k: v for k, v in two["limits"].items() if v != two["preset_limits"][k]},
                         {k1: start["limits"][k1] + 7, k2: 0.5})               # the second change kept the first
        k3 = list(start["limits"])[2]
        self.assertEqual(who(f"['{k1}','{k2}','{k3}'].map(k=>whoLimit(p,k).includes('<b>changed</b>'))", two), [True, True, False])
        back = self.save(f"{{limits:whoLimits(p,'{k1}',p.preset_limits['{k1}'])}}", two)
        self.assertEqual(back["limits"][k1], start["limits"][k1])
        self.assertEqual(back["limits"][k2], 0.5)
        named = self.save("{production_names:[...p.production_names,'shop-live','billing db']}", back)
        self.assertEqual(named["production_names"], ["shop-live", "billing db"])
        self.assertIn('data-who-name-x="billing db"', who("whoNames(p)", named))
        self.assertEqual(self.save("{production_names:p.production_names.filter(x=>x!=='shop-live')}", named)["production_names"], ["billing db"])

    def test_another_starting_point_changes_what_the_panel_said_it_would(self):
        start = self.policy.describe()
        a = next(c["id"] for c in self.kinds(start).values() if not c["fixed"] and c["tier"] == "orchestrator")
        mine = self.save(f"{{classes:whoChoices(p,'{a}','thread')}}", start)
        said = who("whoSwitch(p,'strict')", mine)
        self.assertTrue(said)
        strict = self.save("{preset:'strict',classes:{}}", mine)
        self.assertEqual(strict["preset"], "strict")
        self.assertEqual([c for c in self.kinds(strict).values() if c["tier"] != c["preset_tier"]], [])     # own changes dropped
        before, after = self.kinds(mine), self.kinds(strict)
        self.assertEqual(sorted((before[k]["title"], before[k]["tier"], after[k]["tier"]) for k in after if before[k]["tier"] != after[k]["tier"]),
                         sorted((x["title"], x["from"], x["to"]) for x in said))
        self.assertEqual(who("whoSwitch(p,'strict')", strict), [])


@unittest.skipUnless(NODE, "node is not installed")
class StillList(unittest.TestCase):
    """The list doesn't move under the mouse (the user, 4 Dec): order holds while hovering, catches up after."""

    def order(self, hover):
        body = (func("lastActivity") + const("orderKey") + func("render") +
                "let threads=[],listOrder=[],listHover=false,sel=null;"
                "const renderTable=()=>{},renderPanel=()=>{},renderTray=()=>{},tick=()=>{},scrRender=()=>{},renderTo=()=>{};"
                "S.threads={ORCH:{id:'ORCH',updated:'2026-12-04T10:00:00Z'},T1:{id:'T1',updated:'2026-12-04T11:00:00Z'},"
                "T2:{id:'T2',updated:'2026-12-04T12:00:00Z'}};render();"
                f"listHover={str(hover).lower()};"
                "S.threads.T1.updated='2026-12-04T13:00:00Z';S.threads.T3={id:'T3',updated:'2026-12-04T14:00:00Z'};render();"
                "console.log(JSON.stringify(threads.map(t=>t.id)));")
        return run(body)

    def test_hover_holds_the_order_and_new_threads_go_last(self):
        self.assertEqual(self.order(True), ["ORCH", "T2", "T1", "T3"])

    def test_without_hover_newest_activity_first(self):
        self.assertEqual(self.order(False), ["ORCH", "T3", "T1", "T2"])

    def test_running_rows_keep_their_order_between_redraws(self):
        # 9 Dec: the clock read once per thread put the running rows in a new order at every redraw. Now running rows
        # sort like every other row, by their latest change (the agent's latest output counts), never by the clock
        body = (func("lastActivity") + const("orderKey") + func("render") +
                "let threads=[],listOrder=[],listHover=false,sel=null;"
                "const renderTable=()=>{},renderPanel=()=>{},renderTray=()=>{},tick=()=>{},scrRender=()=>{},renderTo=()=>{};"
                "S.threads={};S.messages=[];"
                "for(let i=1;i<=8;i++){ S.threads['T'+i]={id:'T'+i,run:'running',updated:'2026-12-09T01:00:00Z',lastOutputAt:'2026-12-09T02:0'+i+':00Z'};"
                "  S.messages.push({thread:'T'+i,state:'running',at:'2026-12-09T00:0'+i+':00Z',startedAt:'2026-12-09T00:0'+i+':00Z'}); }"
                "S.threads.T9={id:'T9',run:'idle',updated:'2026-12-09T01:30:00Z'};"
                "const seen=new Set(); for(let n=0;n<40;n++){ render(); seen.add(threads.map(t=>t.id).join(' ')); }"
                "console.log(JSON.stringify([...seen]));")
        self.assertEqual(run(body), ["T8 T7 T6 T5 T4 T3 T2 T1 T9"])

    def test_sorted_by_last_change_running_or_not(self):
        # 11 Dec, the user: the list sorted by last updated. A running thread whose last change is older sits below an
        # idle thread that changed later; the orchestrator stays on top; the "updated" column says how long ago, and
        # a running thread shows no extra "running" chip: its "working" chip already says so
        body = (func("lastActivity") + const("orderKey") + func("render") +
                "let threads=[],listOrder=[],listHover=false,sel=null;"
                "const renderTable=()=>{},renderPanel=()=>{},renderTray=()=>{},tick=()=>{},scrRender=()=>{},renderTo=()=>{};"
                "S.threads={ORCH:{id:'ORCH',updated:'2026-12-11T08:00:00Z'},"
                "R:{id:'R',run:'running',updated:'2026-12-11T09:00:00Z',lastOutputAt:'2026-12-11T09:30:00Z'},"
                "I:{id:'I',run:'idle',updated:'2026-12-11T10:00:00Z'},"
                "M:{id:'M',run:'idle',updated:'2026-12-11T07:00:00Z'}};"
                "S.messages=[{thread:'M',state:'answered',at:'2026-12-11T09:40:00Z',answeredAt:'2026-12-11T09:45:00Z'}];"
                "render(); console.log(JSON.stringify(threads.map(t=>t.id)));")
        self.assertEqual(run(body), ["ORCH", "I", "M", "R"])
        self.assertNotIn('t.run==="running"?"now"', PAGE)
        self.assertNotIn('run-mark', PAGE)
        self.assertEqual(run(func("since") + "console.log(JSON.stringify([since(Date.now()-10000),since(Date.now()-45000),"
                             "since(Date.now()-120000)]));"), ["just now", "45 s ago", "2 min ago"])


class Layout(unittest.TestCase):
    """The page links application style and code; a head bootstrap applies the theme before paint."""

    def test_page_links_style_and_app_code(self):
        if not LINKS_STATIC:
            self.skipTest("this page still inlines its style and code (index.next.html not swapped in yet)")
        self.assertIn('<link rel="stylesheet" href="/static/board.css">', HTML)
        self.assertNotIn("<style>", HTML)
        # The synchronous head theme bootstrap is covered before app load in the browser gate.
        self.assertTrue((ROOT / "static" / "board.css").is_file())
        self.assertIn(":root{", CSS)

    def test_save_and_cancel_of_a_queued_edit_are_row_buttons_on_one_line(self):
        # 8 Dec: as 20px icon buttons (.qb) "save" and "cancel" broke into a column of single letters
        self.assertIn('<div class="q-acts"><button class="button primary" data-qsave="${esc(m.id)}">save</button>'
                      '<button class="button" data-qcancel>cancel</button></div>', PAGE)
        self.assertNotIn('class="qb" data-qsave', PAGE)
        self.assertIn(".q-acts{display:flex;", CSS)
        self.assertIn(".q-acts .button{white-space:nowrap;", CSS)

    def test_the_text_box_stays_at_the_bottom_of_a_small_window(self):
        # 8 Dec: four windows on one screen, the text box sat below the window's edge
        foot = HTML.index('<div class="panel-foot" id="panel-foot">')
        self.assertLess(foot, HTML.index('id="dock"'))
        # the thread chat's text box lives in the right canvas (the cards take it into the panel); Super's stays left
        self.assertLess(HTML.index('<div class="composer super-composer"'), HTML.index("</aside>"))
        self.assertLess(HTML.index('<section class="rchat"'), HTML.index('<div class="composer" id="composer"'))
        narrow = CSS[CSS.index("@media (max-width:820px)"):]
        self.assertIn(".panel-foot{position:fixed;left:0;right:0;bottom:0;", narrow)
        self.assertIn(".frame{padding-bottom:calc(var(--foot-h,150px) + 12px)}", narrow)
        self.assertNotIn("min-height:420px", CSS)
        self.assertIn('setProperty("--foot-h",foot.offsetHeight+"px")', PAGE)

    def test_reload_watches_the_page_and_both_static_files(self):
        if not (ROOT / "static" / "board.js").is_file():
            self.skipTest("no static/board.js yet")
        self.assertIn('const PAGE_FILES=["/","/static/board.js","/static/board.css"];', PAGE)
        self.assertIn("checkPage(); setInterval(checkPage,4000);", PAGE)
        self.assertIn("""document.querySelector('meta[name="board-token"]')""", PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class Screens(unittest.TestCase):
    """The screens: the panel as small cards, one at a time. The orchestrator's card first, then the visible table rows in order. A card has a short title, at most
    three sentences, two to five buttons with exactly one preselected, and the full answer one tap away. A choice grays
    the card's buttons out and the view moves on to the next card that still needs the user."""
    HELP = "\n".join(["const fetched={}, olderAutoTried=new Set(); let view=\"chat\",scrPin=null,sel=null;", func("threadMsgs"), const("stripSummary"), func("mdb"), const("scrLastMsg"), const("scrLast"), const("scrBody"), const("FIXED_NEED"), const("DESTRUCTIVE"),
                      const("scrSnoozedAway"), const("scrHidden"), const("scrNeeds"), const("scrLine"), "const sameAsk=()=>false, optTargets=()=>[];", func("dupOpts"),
                      const("ACTIVE_ST"), const("sinceAnswer"), const("optSent"), const("optKey"), const("optOnWay"), const("optMark"),
                      func("scrOf"), func("scrFeed"), const("scrNext"), const("scrMineSt"), const("scrMine"), const("scrMineHtml"), func("scrHtml"), func("scrButtons"), const("scrStart")])

    def ask(self, body):
        return run(self.HELP + "\n" + body)

    @staticmethod
    def state():
        th = {
            "T1": {"id": "T1", "title": "old question", "status": "need", "driver": "board", "updated": "2026-01-01T10:00:00Z",
                   "done": "Built the importer. It reads both files.", "left": "nothing", "needs": "pick one",
                   "options": [{"label": "a", "text": "do a", "rec": True}, {"label": "b", "text": "do b"}]},
            "T2": {"id": "T2", "title": "new question", "status": "need", "driver": "board", "updated": "2026-01-01T12:00:00Z",
                   "left": "the tests on the server", "options": [{"label": "go", "text": "go on"}, {"label": "none", "text": "none"}]},
            "T3": {"id": "T3", "title": "asks a step", "status": "need", "run": "running", "driver": "board", "updated": "2026-01-01T09:00:00Z"},
            "T4": {"id": "T4", "title": "busy", "status": "need", "run": "running", "driver": "board", "updated": "2026-01-01T13:00:00Z",
                   "done": "Halfway."},
            "T5": {"id": "T5", "title": "closed", "status": "done", "driver": "board", "updated": "2026-01-01T14:00:00Z"},
            "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "updated": "2026-01-01T15:00:00Z",
                     "done": "Checked the threads.", "left": "two answers", "needs": "Choose the cost brake.",
                     "options": [{"label": "raise it", "text": "raise the limit"}, {"label": "keep it", "text": "keep the limit", "rec": True}]},
        }
        msgs = [
            {"id": "m1", "thread": "T1", "state": "answered", "at": "2026-01-01T09:50:00Z", "answeredAt": "2026-01-01T10:00:00Z",
             "answer": "long raw text\nDONE: built\nOPTION: a", "summary": "short body", "title": "two ways", "subtitle": "both work"},
            {"id": "m2", "thread": "T2", "state": "answered", "at": "2026-01-01T11:50:00Z", "answeredAt": "2026-01-01T12:00:00Z",
             "answer": "first line\nthe end of it\nLEFT: nothing", "summaryError": "TimeoutExpired"},
        ]
        perms = [{"id": "p1", "thread": "T3", "tool": "Bash", "input": {"command": "make test"}, "at": "2026-01-01T11:00:00Z",
                  "state": "waiting", "policy": {"why": "a command is yours"}}]
        th = {"ORCH": th["ORCH"], **th}
        return f"S={{threads:{json.dumps(th)},messages:{json.dumps(msgs)},permissions:{json.dumps(perms)}}};"

    def feed(self, pin="null"):
        return f"scrFeed(Object.values(S.threads),new Map(),{pin})"

    def test_needs_you_cards_follow_input_order_even_with_newer_requests(self):
        got = self.ask(self.state() + f"console.log(JSON.stringify({self.feed()}.map(s=>[s.tid,s.kind,s.state,!!s.head])));")
        # running and done threads have no card of their own; a waiting permission does, even while its thread runs
        self.assertEqual(got, [["ORCH", "ask", "open", True], ["T1", "ask", "open", False], ["T2", "ask", "open", False],
                               ["T3", "perm", "open", False]])

    def test_the_orchestrators_deck_has_a_screen_for_every_thread_that_waits_with_its_own_buttons(self):
        # a thread the board's done check finished (accept as done on its row), a thread a brake stopped, an open
        # question and a permission card: each one screen in the orchestrator's deck, with that thread's own buttons
        got = self.ask(self.state() +
            "S.threads.T6={id:'T6',title:'checked done',status:'need',run:'idle',complete:true,driver:'board',updated:'2026-01-01T16:00:00Z',"
            "needs:'the goal looks reached: accept as done',options:[{label:'Accept as done',text:'close it'},{label:'check quality',text:'review it'}]};"
            "S.threads.T7={id:'T7',title:'braked',status:'need',run:'idle',driver:'board',updated:'2026-01-01T17:00:00Z',"
            "needs:'paused: budget: $45.01 spent in the last hour, over the $40.00 cap',options:[{label:'continue anyway',text:'go on',rec:true}]};"
            f"console.log(JSON.stringify({self.feed()}.map(s=>[s.tid,s.tag,s.sub,s.acts.map(a=>[a.label,a.primary])])));")
        deck = {tid: (title, sub, acts) for tid, title, sub, acts in got}
        self.assertEqual(got[0][0], "ORCH")
        self.assertEqual(set(deck), {"ORCH", "T1", "T2", "T3", "T6", "T7"})   # running (T4) and closed (T5) threads wait for nobody
        # the board's fixed "the goal looks reached" line is no news (the tag says it), and "open the chat" only comes
        # when a card has no other button
        self.assertEqual(deck["T6"], ("goal reached", "", [["accept", True], ["check quality", False]]))
        self.assertEqual(deck["T7"][1], "paused: budget: $45.01 spent in the last hour, over the $40.00 cap")
        self.assertEqual(deck["T7"][2], [["continue anyway", True]])
        self.assertEqual([a for a, _ in deck["T3"][2]][:3], ["allow", "always allow commands", "don't allow"])

    def test_a_card_shows_the_answers_summary_not_the_done_line_nor_a_review_placeholder(self):
        # 13 Dec: a review stub after the answer made the card show the thread's title and the agent's DONE line ("Review
        # closed; three findings with T138 for PR #79; worktree removed."), under the board's fixed red line
        got = self.ask(self.state() +
            "S.threads.T6={id:'T6',title:'review of T138',status:'need',run:'idle',complete:true,driver:'board',updated:'2026-01-01T16:00:00Z',"
            "done:'Review closed; three findings with T138 for PR #79; worktree removed.',left:'nothing',"
            "needs:'the goal looks reached: accept as done',options:[{label:'Re-review PR #79',text:'review it again when fixed'}]};"
            "S.messages.push({id:'a6',thread:'T6',state:'answered',at:'2026-01-01T15:00:00Z',answer:'The review is closed.\\nDONE: x',"
            "title:'Security hole open: agents can lift holds',subtitle:'Not fixed yet: T138 fixes it in PR #79.',"
            "summary:'Any agent can release a held thread.\\nTwo waiting threads can block each other.\\nStill open: the fixes.'},"
            "{id:'r6',thread:'T6',state:'answered',review:'quality',at:'2026-01-01T15:30:00Z',answer:'the quality review runs independently in T9; its verdict comes back here.'});"
            "S.threads.T8={id:'T8',title:'no buttons',status:'need',run:'idle',driver:'terminal',updated:'2026-01-01T18:00:00Z',needs:'Which one?'};"
            "console.log(JSON.stringify(['T6','T8'].map(k=>{ const s=scrOf(S.threads[k]); return [s.title,s.sub,s.lines,s.acts.map(a=>[a.label,a.primary])]; })));")
        t6, t8 = got
        self.assertEqual(t6[0], "Security hole open: agents can lift holds")
        self.assertEqual(t6[1], "Not fixed yet: T138 fixes it in PR #79.")
        self.assertEqual(t6[2], ["Any agent can release a held thread.", "Two waiting threads can block each other.",
                                 "Still open: the fixes."])
        self.assertEqual(t6[3], [["accept", True], ["Re-review PR #79", False]])
        self.assertEqual(t8[3], [["open the chat", True]], "a card with no other button keeps the chat, preselected")

    def test_an_agents_button_that_deletes_shows_its_whole_message_and_is_never_preselected(self):
        got = self.ask(self.state() +
            "S.threads.T1.options=[{label:'Open the report',text:'Open the report, then remove the old feature branch and its tags.',rec:true},"
            "{label:'Clean up',text:'Delete the old worktree folders of other threads.'},{label:'Show it',text:'Show the summary.'}];"
            "const s=scrOf(S.threads.T1); console.log(JSON.stringify([s.warn, s.acts.map(a=>[a.label,a.primary]), scrHtml(s,0).includes('scr-warn')]));")
        warn, acts, shown = got
        self.assertEqual(warn, ["“Open the report” sends: Open the report, then remove the old feature branch and its tags.",
                                "“Clean up” sends: Delete the old worktree folders of other threads."])
        self.assertEqual(acts, [["Open the report", False], ["Clean up", False], ["Show it", False]])
        self.assertTrue(shown)

    def test_a_generated_button_always_shows_its_whole_message_and_is_never_preselected(self):
        got = self.ask(self.state() +
            "S.threads.T1.options=[{label:'Open the summary',text:'Show me the Judge summary section on main.',rec:true,gen:true},"
            "{label:'Show it',text:'Show the summary.'}];"
            "const s=scrOf(S.threads.T1); console.log(JSON.stringify([s.warn, s.acts.map(a=>[a.label,a.primary])]));")
        warn, acts = got
        self.assertEqual(warn, ["“Open the summary” sends: Show me the Judge summary section on main."])
        self.assertEqual(acts, [["Open the summary", False], ["Show it", False]])

    def test_a_held_thread_gets_no_screen_snoozed_or_not(self):
        # on hold (board/holds.py): status need, the hold's reason, one button "continue here" that releases it. a hold
        # waits for what its reason says, not for the user's answer (12 Dec: 13 experiment threads the orchestrator
        # parked for a blind judge filled the deck as "kept for you")
        got = self.ask(self.state() +
            "S.threads.T6={id:'T6',title:'held',status:'need',run:'idle',driver:'board',updated:'2026-01-01T16:00:00Z',"
            "hold:{why:'the brake stopped it twice',by:'board',at:'2026-01-01T16:00:00Z',stop:true},"
            "options:[{label:'continue here',text:'Continue where you stopped.',rec:false}]};"
            "S.messages.push({id:'m6',thread:'T6',state:'stopped',at:'2026-01-01T15:50:00Z'});"
            "S.threads.T7={id:'T7',title:'braked',status:'need',run:'idle',driver:'board',updated:'2026-01-01T17:00:00Z',"
            "needs:'paused: budget over the cap',options:[{label:'continue anyway',text:'go on',rec:true}]};"
            "S.threads.T8={id:'T8',title:'reached',status:'need',run:'idle',complete:true,driver:'board',updated:'2026-01-01T18:00:00Z',"
            "needs:'the goal looks reached: accept as done'};"
            "S.threads.T9={id:'T9',title:'held and snoozed',status:'need',run:'idle',driver:'board',updated:'2026-01-01T19:00:00Z',"
            "snoozeUntil:'2999-01-01T00:00:00Z',hold:{why:'x',by:'board',at:'2026-01-01T19:00:00Z'},options:[{label:'continue here',text:'go'}]};"
            f"console.log(JSON.stringify({self.feed()}.map(s=>[s.tid,s.tag,s.sub,s.acts.map(a=>a.label)])));")
        deck = {tid: (title, sub, acts) for tid, title, sub, acts in got}
        self.assertNotIn("T6", deck)                                     # held threads live in Paused, not Needs You deck
        self.assertIn("T7", deck)
        self.assertIn("T8", deck)
        self.assertNotIn("T9", deck)                                     # held and snoozed: stays hidden until snooze expires

    def test_snoozed_idle_waits_do_not_enter_the_needs_you_deck(self):
        waits = {"handoff": {"item": "route work"}, "waitFor": {"text": "CI finishes"},
                 "startWhen": {"text": "later"}, "parked": {"on": "outside", "note": "report"}}
        th = {key: {"id": key, "status": "need", "driver": "board", "run": "idle", "needs": "",
                    "snoozeUntil": "2999-01-01T00:00:00Z", key: value} for key, value in waits.items()}
        th["question"] = {"id": "question", "status": "need", "driver": "board", "needs": "Choose a report", "run": "idle",
                          "snoozeUntil": "2999-01-01T00:00:00Z"}
        deck = self.ask(f"S.threads={json.dumps(th)}; S.messages=[]; S.permissions=[];"
                        f"console.log(JSON.stringify({self.feed()}.map(s=>s.tid)));")
        self.assertEqual(deck, [])

    def test_resume_held_targets_user_and_system_holds(self):
        th = {"user": {"hold": {"by": "user"}}, "cloud": {"cloud": True, "hold": {"by": "orchestrator"}},
              "board": {"hold": {"by": "board"}}, "proposal": {"held": True},
              "done": {"status": "done", "hold": {"by": "user"}}, "ORCH": {"hold": {"by": "user"}}}
        th = {tid: {"id": tid, "status": "need", "driver": "board", **fields} for tid, fields in th.items()}
        got = page_run(f"S.threads={json.dumps(th)}; threads=Object.values(S.threads);"
                       "console.log(JSON.stringify(resumableHeld().map(t=>t.id)));")
        self.assertEqual(got, ["user", "cloud", "board", "proposal"])

    def test_snoozed_questions_and_permissions_stay_out_of_screens(self):
        got = self.ask(self.state() +
            "S.threads.Z1={id:'Z1',title:'snoozed question',status:'need',run:'idle',driver:'board',updated:'2026-01-02T20:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z',needs:'pick one',options:[{label:'go',text:'go on',rec:true}]};"
            "S.threads.Z2={id:'Z2',title:'snoozed and working',status:'need',run:'running',driver:'board',updated:'2026-01-02T21:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z'};"
            "S.permissions.push({id:'p2',thread:'Z3',tool:'Bash',input:{command:'ls'},at:'2026-01-02T22:00:00Z',state:'waiting'});"
            "S.threads.Z3={id:'Z3',title:'snoozed card',status:'working',run:'running',driver:'board',updated:'2026-01-02T22:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z'};"
            f"const f={self.feed()};"
            "console.log(JSON.stringify(f.map(s=>s.tid)));")
        self.assertEqual(got[0], "ORCH")
        self.assertTrue(set(got).isdisjoint({"Z1", "Z2", "Z3"}))

    def test_snoozed_thread_only_returns_when_explicitly_pinned(self):
        got = self.ask(self.state() +
            "const done=new Map(); scrFeed(Object.values(S.threads),done);"
            "S.threads.T1.snoozeUntil='2999-01-01T08:00:00Z';"
            "const feed=scrFeed(Object.values(S.threads),done,S.threads.T1);"
            "console.log(JSON.stringify([scrNeeds(S.threads.T1),feed.map(s=>s.tid)]));")
        self.assertFalse(got[0])
        self.assertEqual(got[1].count("T1"), 1)

    def test_a_thread_you_just_snoozed_leaves_the_deck_at_once(self):
        # Persisted snoozes and optimistic snoozes both keep the thread out of Screens.
        got = self.ask(self.state() +
            "S.threads.Z1={id:'Z1',title:'snoozed question',status:'need',run:'idle',driver:'board',updated:'2026-01-02T20:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z',needs:'pick one',options:[{label:'go',text:'go on',rec:true}]};"
            "const before=scrNeeds(S.threads.Z1); scrSnoozedAway.add('Z1'); const away=scrNeeds(S.threads.Z1); scrFeed(Object.values(S.threads),new Map());"
            "S.threads.Z1.snoozeUntil=''; const woke=scrNeeds(S.threads.Z1); S.threads.Z1.snoozeUntil='2999-01-01T08:00:00Z';"
            "scrSnoozedAway.delete('Z1'); const again=scrNeeds(S.threads.Z1);"
            "console.log(JSON.stringify([before,away,woke,again]));")
        self.assertEqual(got, [False, False, True, False])

    def test_a_waiting_card_offers_nothing_that_skips_a_wait_the_board_never_skips(self):
        # its review, Windows verification or the merge queue: no question's button, no "continue" and no "run it
        # here" for a message from another board; only the chat
        got = self.ask(self.state() +
            "const waits=[{waitingReview:'T9'},{waitingWinVerify:{branch:'f'}},{trunkQueue:{state:'queued'}}];"
            "waits.forEach((w,i)=>{S.threads['W'+i]={id:'W'+i,title:'waits',status:'need',run:'idle',driver:'board',"
            "updated:'2026-01-02T20:00:00Z',needs:'pick one',federationHeld:true,options:[{label:'go',text:'go on',rec:true}],...w};});"
            "console.log(JSON.stringify(waits.map((w,i)=>[tabOf(S.threads['W'+i]),scrOf(S.threads['W'+i]).acts.map(a=>a.label)])));")
        self.assertEqual(got, [["waiting", ["open the chat"]]] * 3)

    def test_the_board_stopped_threads_each_get_an_open_card_in_the_orchestrators_deck(self):
        # as the board leaves them: complete, continue brake, and non-done hold each surface an open card in Needs You
        got = self.ask(self.state() +
            "Object.assign(S.threads,{"
            "D1:{id:'D1',title:'done by the check',status:'need',run:'idle',complete:true,driver:'board',updated:'2026-01-02T10:00:00Z',"
            "needs:'the goal looks reached: accept as done',options:[{label:'Accept as done',text:'close it'}]},"
            "B1:{id:'B1',title:'braked',status:'need',run:'idle',driver:'board',updated:'2026-01-02T11:00:00Z',"
            "needs:'brake: 8 automatic continues since you last wrote (limit 8)',options:[]},"
            "H1:{id:'H1',title:'kept for you',status:'need',run:'idle',driver:'board',updated:'2026-01-02T12:00:00Z',"
            "hold:{why:'stopped twice by the cost brake',by:'board',at:'2026-01-02T12:00:00Z',stop:true},"
            "options:[{label:'continue here',text:'Continue where you stopped.',rec:false}]}});"
            f"const f={self.feed()};"
            "console.log(JSON.stringify([f[0].tid, ['D1','B1','H1'].map(k=>f.filter(s=>s.tid===k).map(s=>"
            "[s.state,!!s.head,s.tag,s.acts.map(a=>[a.label,a.path||a.local,(a.body||{}).thread||''])]))]));")
        first, (d1, b1, h1) = got
        self.assertEqual(first, "ORCH")                                   # the orchestrator's deck
        self.assertEqual(d1, [["open", False, "goal reached",
                               [["accept", "/api/status", "D1"]]]])
        self.assertEqual(b1, [["open", False, "your call",
                               [["continue", "/api/continue", "B1"]]]])
        self.assertEqual(h1, [])                                          # held threads live in Paused, not Needs You deck

    def test_a_held_thread_opened_from_the_table_says_who_holds_it_and_what_it_waits_for(self):
        got = self.ask(self.state() +
            "Object.assign(S.threads,{"
            "H1:{id:'H1',title:'exp run',status:'need',run:'idle',driver:'board',updated:'2026-01-02T12:00:00Z',"
            "hold:{why:'kept for the blind judge',by:'orchestrator',at:'2026-01-02T12:00:00Z'},"
            "options:[{label:'continue here',text:'The hold is lifted.',rec:false}]},"
            "H2:{id:'H2',title:'stopped',status:'need',run:'idle',driver:'board',updated:'2026-01-02T12:00:00Z',"
            "hold:{why:'you stopped every agent',by:'user',at:'2026-01-02T12:00:00Z',stop:true},"
            "options:[{label:'continue here',text:'The hold is lifted.',rec:false}]}});"
            "console.log(JSON.stringify(['H1','H2'].map(k=>{ const f=" + self.feed("S.threads[k]") + ";"
            "return [f.filter(s=>!s.head).some(s=>s.tid===k), f.filter(s=>s.tid===k).map(s=>[s.tag,s.sub,s.lines[0],s.acts.map(a=>a.label)])[0], tabOf(S.threads[k])]; })));")
        (in1, c1, tab1), (in2, c2, tab2) = got
        self.assertEqual((in1, in2), (True, True))                       # explicitly opened held threads render their card
        self.assertEqual(c1, ["orchestrator holds it", "kept for the blind judge",
                              "Nothing is needed from you: the orchestrator lifts the hold.", ["continue here"]])
        self.assertEqual(c2, ["held by you", "you stopped every agent",
                              "Nothing starts it until you write to it or press continue here.", ["continue here"]])
        self.assertEqual((tab1, tab2), ("paused", "paused"))             # non-done holds live in the dedicated Paused tab

    def test_the_panel_defaults_to_screens_unless_chat_was_chosen(self):
        self.assertIn('let view="screens"', PAGE)
        self.assertIn('if(localStorage.getItem(VIEW_KEY)==="chat") view="chat";', PAGE)

    def test_explicit_selection_does_not_reorder_visible_cards(self):
        got = self.ask(self.state() + f"const a={self.feed('S.threads.T4')}, b={self.feed('S.threads.T1')}, c={self.feed('S.threads.ORCH')};"
                       "console.log(JSON.stringify([a,b,c].map(f=>f.map(s=>s.tid))));")
        self.assertEqual(got[0], ["ORCH", "T1", "T2", "T3", "T4"])
        self.assertEqual(got[1], ["ORCH", "T1", "T2", "T3"])          # it has its own card already: not twice
        self.assertEqual(got[2], ["ORCH", "T1", "T2", "T3"])

    def test_a_card_is_a_short_title_three_sentences_at_most_and_the_full_answer(self):
        got = self.ask(self.state() + "console.log(JSON.stringify(['T1','T2','T3','T4','T5','ORCH'].map(k=>scrOf(S.threads[k]))));")
        t1, t2, t3, t4, t5, orch = got
        for c in got:
            self.assertLessEqual(len(c["tag"].split()), 3, c["tag"])
            self.assertLessEqual(len(c["lines"]), 3)
        self.assertEqual((t1["tag"], t1["sub"], t1["lines"]), ("your call", "pick one", ["short body"]))   # the summary, not the DONE line
        self.assertEqual((t1["full"], t1["fullHead"]), ("long raw text", "two ways"))   # without its status lines
        self.assertEqual((t2["tag"], t2["sub"], t2["lines"]), ("your next step", "", ["first line", "the end of it"]))
        self.assertEqual(t2["full"], "first line\nthe end of it")
        self.assertEqual((t3["tag"], t3["sub"], t3["lines"], t3["code"]), ("permission needed", "wants to run a command", ["a command is yours"], "make test"))
        self.assertEqual((t4["tag"], t4["lines"]), ("working now", ["Halfway."]))
        self.assertEqual(t5["tag"], "thread done")
        self.assertEqual((orch["tag"], orch["sub"], orch["lines"]), ("your call", "Choose the cost brake.", ["Checked the threads.", "Left: two answers"]))

    def test_a_cards_title_is_the_chats_title_of_the_same_answer(self):
        # the headline the chat shows over an answer (its summary's title), never a status word; no title yet: the
        # thread's own title
        got = self.ask(self.state() + "console.log(JSON.stringify(['T1','T2','T3','T4','T5','ORCH'].map(k=>{ const m=scrLast(k), t=S.threads[k];"
                       " return [scrOf(t).title, (m&&m.title)||t.title||k]; })));")
        for title, chat in got:
            self.assertEqual(title, chat)
            self.assertNotIn(title, ["your call", "goal reached", "your next step", "permission needed", "working now", "thread done"])
        self.assertEqual(got[0][0], "two ways")                             # T1's answer has a generated title
        self.assertIn('<h2 class="scr-h">${esc(s.title)}</h2>', PAGE)
        self.assertEqual(self.ask(self.state() + "console.log(JSON.stringify(scrOf(S.threads.T1).author));"), "agent")   # where it stands: the small line above

    def test_one_to_five_buttons_at_most_one_preselected_and_the_chat_only_when_alone(self):
        # 13 Dec: "open the chat" on every card was noise; the thread's id at the card's top opens the chat
        got = self.ask(self.state() + "console.log(JSON.stringify(['T1','T2','T3','T4','T5','ORCH'].map(k=>scrOf(S.threads[k]).acts.map(a=>[a.label,a.primary]))));")
        for acts in got:
            self.assertTrue(1 <= len(acts) <= 5, acts)
            self.assertLessEqual(sum(1 for _, p in acts if p), 1, acts)
        t1, t2, t3, t4, t5, orch = got
        self.assertEqual(t1, [["a", True], ["b", False]])                                 # the recommended one
        self.assertEqual(t2, [["go", False]])                                             # nothing recommended: nothing preselected; "none" is no button
        self.assertEqual([x[0] for x in t3], ["allow", "always allow commands", "don't allow", "open the chat"])
        self.assertEqual(t4, [["stop", False]])                                           # never stop or reopen by default
        self.assertEqual(t5, [["reopen", False]])
        self.assertEqual(orch, [["raise it", False], ["keep it", True]])
        self.assertIn('data-scr-open="${esc(s.tid)}"', PAGE)                             # the chat stays one tap away

    def test_the_orchestrators_card_accepts_the_finished_threads_it_names_and_never_reopens_itself(self):
        # a finished orchestrator turn that says "T2 is ready, accept it on its row": the card offers that accept, by
        # the thread's title, and no "reopen" of the orchestrator itself
        got = self.ask(self.state() + "S.threads.T2.complete=true; S.threads.ORCH.status='done'; S.threads.ORCH.options=[];"
                       "S.messages.push({id:'mo',thread:'ORCH',state:'answered',at:'2026-01-01T15:00:00Z',answer:'T2 reached its goal; accept it. T4 runs.',summary:'T2 is ready.',title:'ready'});"
                       "const s=scrOf(S.threads.ORCH); console.log(JSON.stringify([s.acts.map(a=>[a.label,a.primary]), s.acts[0].body]));")
        acts, body = got
        self.assertEqual([a[0] for a in acts], ["accept “new question”"])   # T4 runs: not offered
        self.assertTrue(acts[0][1])
        self.assertEqual(body, {"thread": "T2", "status": "done", "by": "you"})
        self.assertNotIn("reopen", [a[0] for a in acts])

    def test_the_full_answer_on_a_card_is_the_quiet_gray_line_with_its_arrow(self):
        css = (ROOT / "static" / "board.css").read_text(encoding="utf-8")
        rule = css.split(".scr-full>summary{", 1)[1].split("}", 1)[0]
        self.assertIn("color:var(--muted)", rule)
        self.assertNotIn("underline", rule)
        self.assertNotIn(".scr-full>summary::-webkit-details-marker{display:none}", css)

    def test_a_complete_thread_shows_one_accept_button_and_nothing_else_is_preselected_by_guess(self):
        got = self.ask(self.state() + "S.threads.T2.complete=true; S.threads.T2.options=[{label:'Accept as done',text:'close it'},{label:'Push the fix',text:'push'}];"
                       "delete S.threads.ORCH.options[1].rec;"
                       "console.log(JSON.stringify(['T2','ORCH'].map(k=>scrOf(S.threads[k]).acts.map(a=>[a.label,a.primary]))));")
        self.assertEqual(got[0], [["accept", True], ["Push the fix", False]])
        self.assertEqual(got[1], [["raise it", False], ["keep it", False]])

    def test_a_permission_card_preselects_the_chat_never_allow(self):
        # opening the screens focuses the deck and enter clicks the preselected button: a stray enter must not
        # approve the agent's command
        got = self.ask(self.state() + "const s=scrOf(S.threads.T3); console.log(JSON.stringify([s.kind, s.acts.map(a=>[a.label,!!a.primary]), scrHtml({...s,state:'open'},0,1,'')+scrButtons({...s,state:'open'})]));")
        kind, acts, html = got
        self.assertEqual(kind, "perm")
        self.assertEqual(acts, [["allow", False], ["always allow commands", False], ["don't allow", False], ["open the chat", True]])
        self.assertNotIn('data-scr-act="0" title="allow" aria-current', html)
        self.assertIn('class="scr-b primary local" data-scr-act="3"', html)
        self.assertEqual(html.count('aria-current="true"'), 1)

    def test_a_button_sends_what_the_tables_button_sends(self):
        got = self.ask(self.state() + "console.log(JSON.stringify(scrOf(S.threads.T1).acts[0]));")
        self.assertEqual(got, {"label": "a", "title": "do a", "primary": True, "off": False, "path": "/api/send",
                               "body": {"thread": "T1", "text": "do a", "by": "you", "via": "button"}})

    def test_a_route_deep_link_button_is_live_and_carries_its_link_not_a_reply(self):
        # a scheduled route's thread (board/routes.py) is driven by the route, not an agent: its
        # deep-link button is still clickable, and it opens the app instead of sending its label as a message
        got = self.ask(self.state() + "S.threads.T8={id:'T8',title:'morning report',status:'need',run:'idle',driver:'route',"
                       "kind:'route',updated:'2026-01-01T18:00:00Z',needs:'0 decision points',options:[{label:'view report',"
                       "text:'view report',rec:true,route:'morning-report',deep_link:'#plugin/stats/morning-report'}]};"
                       "const a=scrOf(S.threads.T8).acts.find(x=>x.label==='view report');"
                       "console.log(JSON.stringify([a.off,a.primary,a.deep&&a.deep.deep_link,a.deep&&a.deep.route]));")
        self.assertEqual(got, [False, True, "#plugin/stats/morning-report", "morning-report"])

    def test_a_card_says_one_sentence_per_line_and_cuts_long_ones(self):
        got = self.ask("console.log(JSON.stringify([scrLine('One. Two.'), scrLine('no stop at all'), scrLine('x '.repeat(200)).length<=180, scrLine('')]));")
        self.assertEqual(got, ["One.", "no stop at all", True, ""])

    def test_a_choice_grays_the_card_out_and_keeps_it_in_place(self):
        got = self.ask(self.state() + "const done=new Map();"
                       "const f0=scrFeed(Object.values(S.threads),done), s=f0[2];"
                       "done.set(s.key,{...s,chosen:0});"
                       "const f1=scrFeed(Object.values(S.threads),done), h=scrHtml(f1[2],2,f1.length,'')+scrButtons(f1[2]);"
                       "console.log(JSON.stringify([f1.map(x=>[x.tid,x.state]), h]));")
        feed, html = got
        self.assertEqual(feed, [["ORCH", "open"], ["T1", "open"], ["T2", "answered"], ["T3", "open"]])
        self.assertEqual(html.count("disabled"), 1)                    # the chat button stays live
        self.assertIn('class="scr-b chosen" data-scr-act="0" title="go on" disabled>✓ go', html)
        self.assertIn("you chose: go", html)
        row = re.search(r"\.scr-acts\{([^}]*)\}", CSS).group(1)
        self.assertIn("flex-wrap:wrap", row)                           # small buttons in a wrapping row, not a column
        self.assertNotIn("column", row)
        btn = re.search(r"\.scr-b\{([^}]*)\}", CSS).group(1)
        self.assertIn("padding:4px 9px;font-size:11px", btn)           # same size as the chat answer buttons
        self.assertNotIn("min-height:44px", btn)
        self.assertIn('<p class="scr-sub">', self.ask(self.state() + "console.log(JSON.stringify(scrHtml({...scrOf(S.threads.T1),state:'open'},0,1,'')));"))

    def test_open_buttons_are_live_and_a_closed_card_leaves_the_tab(self):
        got = self.ask(self.state() + "const f0=scrFeed(Object.values(S.threads),new Map());"
                       "const open=scrHtml(f0[1],1,4,'')+scrButtons(f0[1]);"
                       "S.threads.T1.status='done';"
                       "const f1=scrFeed(Object.values(S.threads),new Map());"
                       "console.log(JSON.stringify([open, f1.map(x=>[x.tid,x.state])]));")
        open_html, feed = got
        self.assertNotIn("disabled", open_html)
        self.assertIn('class="scr-b primary" data-scr-act="0" title="do a" aria-current="true"', open_html)
        self.assertIn('<summary title="full answer: two ways">full answer: two ways</summary>', open_html)
        self.assertEqual(feed, [["ORCH", "open"], ["T2", "open"], ["T3", "open"]])

    def test_the_full_answer_stays_open_across_redraws(self):
        got = self.ask(self.state() + "const s=scrOf(S.threads.T1); console.log(JSON.stringify([scrHtml({...s,state:'open'},0,1,'','',true),scrHtml({...s,state:'open'},0,1,'','',false)]));")
        self.assertIn('data-full="scr:T1|m:m1" open>', got[0])
        self.assertIn('data-full="scr:T1|m:m1">', got[1])

    def test_the_threads_name_follows_its_number_also_when_the_headline_is_the_same(self):
        # T2 has no summary title: its headline is the thread's own title, and the top line still names it
        got = self.ask(self.state() + "const s=scrOf(S.threads.T2); console.log(JSON.stringify([s.title, scrHtml({...s,state:'open'},0,1,'')+scrButtons({...s,state:'open'})]));")
        title, html = got
        self.assertEqual(title, "new question")
        self.assertIn('>T2</button><span class="scr-name" title="new question">new question</span>', html)

    def test_a_redrawn_card_keeps_where_you_were_reading(self):
        # live updates and opening the full answer redraw a card; its text must not jump back to the top
        self.assertIn("c.innerHTML=w.html; c._h=w.html; scrKeepPlace(c); }", PAGE)
        self.assertIn('if(c) scrReadAt.set(c,sc.scrollTop); },{passive:true,capture:true});', PAGE)
        got = run(const("scrReadAt") + "\n" + func("scrKeepPlace") +
                  "const sc={scrollTop:0}, c={querySelector:()=>sc}; scrReadAt.set(c,640); scrKeepPlace(c);"
                  "const sc2={scrollTop:0}, c2={querySelector:()=>sc2}; scrKeepPlace(c2);"
                  "console.log(JSON.stringify([sc.scrollTop, sc2.scrollTop]));")
        self.assertEqual(got, [640, 0])

    def test_a_new_request_in_the_same_thread_is_a_new_open_card(self):
        got = self.ask(self.state() + "const done=new Map(); let f=scrFeed(Object.values(S.threads),done);"
                       "const s=f.find(x=>x.tid==='T1'); done.set(s.key,{...s,chosen:1});"
                       "S.messages.push({id:'m9',thread:'T1',state:'answered',at:'2026-01-01T16:00:00Z',answeredAt:'2026-01-01T16:05:00Z',answer:'x',summary:'again'});"
                       "S.threads.T1.done='';"
                       "f=scrFeed(Object.values(S.threads),done); console.log(JSON.stringify(f.map(x=>[x.tid,x.state,x.lines[0]||''])));")
        self.assertEqual(got[1], ["T1", "open", "again"])
        self.assertEqual(sum(row[0] == "T1" for row in got), 1)

    def test_successors_are_open_rows_below_the_current_card(self):
        got = self.ask("const F=s=>s.split('').map((c,tid)=>({tid,state:c==='a'?'answered':'open',head:c==='h'}));"
                       "console.log(JSON.stringify([scrNext(F('aoao'),1),scrNext(F('oaaa'),2),scrNext(F('aaaa'),1),scrNext(F('oaa'),-1),scrNext([],0),scrNext(F('hhaa'),2),scrNext(F('hoa'),2)]));")
        self.assertEqual(got, [[3], [], [], [0], [], [], []])

    def test_a_fresh_look_starts_at_the_open_threads_card(self):
        got = self.ask("const F=[{tid:'ORCH',state:'open'},{tid:'T1',state:'answered'},{tid:'T1',state:'open'},{tid:'T2',state:'gone'}];"
                       "console.log(JSON.stringify([scrStart(F,'T1'),scrStart(F,'T2'),scrStart(F,'T9'),scrStart(F,'ORCH')]));")
        self.assertEqual(got, [2, 3, 0, 0])

    def test_the_cards_live_in_the_panel_and_swipe_sideways(self):
        panel = HTML.split('<aside class="panel')[1].split("</aside>")[0]
        workspace = HTML.split('<main class="workspace">')[1].split("</main>")[0]
        self.assertIn('id="scr-feed"', panel)                          # in the panel, beside the chat
        self.assertNotIn('id="screens"', workspace)                    # not in place of the table
        self.assertIn('id="scr-actions"', HTML.split('<section class="rchat"')[1].split("</section>\n\n")[0])
        self.assertIn('home=on?document.querySelector(".panel"):$("rchat")', PAGE)   # the cards take the foot into the panel
        self.assertNotIn('id="view-switch"', workspace)                 # the top bar has no screens button
        self.assertIn('id="panel-view"', panel)
        self.assertIn("scroll-snap-type:x mandatory", CSS)
        self.assertIn("scroll-snap-align:start;scroll-snap-stop:always", CSS)
        self.assertIn("body.in-screens .conversation,body.in-screens .dock{display:none}", CSS)
        self.assertNotIn("in-screens .panel-foot", CSS)                 # the panel's own text box stays under the cards
        self.assertNotIn("scr-say", PAGE + CSS)                         # no little form per card: one composer for both views
        self.assertNotIn("or write your own", PAGE)
        self.assertIn("scrWritten(tid,text)", PAGE)                     # words from it answer the open card of that thread
        self.assertNotIn("body.in-screens .table-container", CSS)       # the table stays the table
        self.assertIn('const VIEW_KEY="board.view"', PAGE)
        self.assertIn("scrRender(); ", PAGE)                            # redrawn with every update of the board
        self.assertIn("ArrowRight:1", PAGE)
        self.assertIn("ArrowLeft:-1", PAGE)
        self.assertNotIn('setView("table")', PAGE)                    # a tab no longer leaves the cards
        self.assertIn('id="panel-view" data-view="screens"', panel)   # the switch is in the panel too (the tab bar is below it on a phone)
        # it is a key like the three beside it: no text, the panel as its icon, called "screens"
        self.assertIn('<button class="key" id="panel-view" data-view="screens" aria-pressed="false" aria-label="screens" title="screens"><svg', panel)
        self.assertIn('<rect x="6" y="3.5" width="12" height="17"', panel)
        self.assertIn('class="key-dot"', panel)
        self.assertIn("#panel-view .key-dot{fill:var(--green);stroke:none}", CSS)
        self.assertIn('.key[aria-pressed="true"]', CSS)
        self.assertNotIn("panel-switch", HTML + CSS)
        self.assertNotIn("sw.textContent", PAGE)                         # its label never turns into text
        self.assertIn('feed.addEventListener("wheel"', PAGE)            # the wheel in the panel moves one card
        self.assertIn("body.in-screens #p-sub:not(.error){display:none}", CSS)
        # the keys act on the card in view, even before a swipe settles; on the last card (no thread) they rest
        self.assertIn('if(view==="screens"&&e.target.closest("#cleankey,#compactkey,#runkey")){ const i=scrIndex(); if(!scrList[i]) return; scrFollow(i); }', PAGE)
        self.assertLess(PAGE.index('closest("#cleankey,#compactkey,#runkey")'), PAGE.index('const cb=e.target.closest("#cleankey")'))
        self.assertNotIn("in-screens .brand .key", CSS)                  # delete, compact and run stay while the cards show
        self.assertNotRegex(CSS, r"#(cleankey|compactkey|runkey|panel-view)\{[^}]*margin-right")   # the keys stand evenly apart
        self.assertLess(HTML.index('id="panel-view"'), HTML.index('id="cleankey"'))   # the switch starts the row
        self.assertNotIn("scr-scroll marked", PAGE)                    # the card is the panel itself: no inner rectangle
        self.assertNotRegex(CSS, r"\.screens\{[^}]*border")
        self.assertNotRegex(CSS, r"\.scr-scroll\{[^}]*(background|padding)")

    def test_a_dimmed_row_says_who_holds_it_and_a_parked_card_says_what_it_waits_for(self):
        got = self.ask(const("holdLine") + self.state() +
            "const o={id:'H1',status:'need',hold:{why:'kept for the judge',by:'orchestrator'}}, u={id:'H2',status:'need',hold:{why:'stopped',by:'user'}};"
            "S.threads.P1={id:'P1',title:'waits',status:'need',run:'idle',driver:'board',updated:'2026-01-02T12:00:00Z',needs:'',"
            "parked:{on:'thread',note:'waits for T174, the judge'}};"
            "const p=scrOf(S.threads.P1);"
            "console.log(JSON.stringify([holdLine(o),holdLine(u),p.tag,p.sub]));")
        self.assertEqual(got[0], '<div class="row-dim clamp"><b>held by the orchestrator</b> kept for the judge · nothing needed from you</div>')
        self.assertEqual(got[1], '<div class="row-dim clamp"><b>held by you</b> stopped · write to it to go on</div>')
        self.assertEqual(got[2:], ["not finished", "Waits for: T174, the judge"])
        self.assertIn('hold&&!busy(t)?`<span class="pill paused">${holdWho(t)}</span>`', PAGE)   # paused pill, not "needs you"
        self.assertIn(".row-dim b{", CSS)

@unittest.skipUnless(NODE, "node is not installed")
class Recipient(unittest.TestCase):
    def test_text_box_is_two_lines_for_orchestrator_and_threads(self):
        # 13 Dec: the orchestrator's box was one line tall while a thread's (longer placeholder) wrapped to two
        self.assertRegex(CSS, r"\.composer\{[^}]*flex:none;height:64px;min-height:64px")
        self.assertRegex(CSS, r"\.composer textarea\{[^}]*min-height:64px")

    """The text box says who gets the message; nothing above it says where a sent message went."""
    FAKE = ("const mk=()=>({textContent:'',title:'',hidden:true,placeholder:'',value:'',disabled:false,focused:false,"
            "classList:{on:new Set(),toggle(c,v){v?this.on.add(c):this.on.delete(c);}},focus(){this.focused=true;},addEventListener(){}});"
            "const els={composer:mk(),msg:mk()}, $=id=>els[id];"
            "S.threads={ORCH:{id:'ORCH',title:'orchestrator',driver:'board'},T65:{id:'T65',title:'sample importer',driver:'board'}};")

    def ask(self, body):
        return run(self.FAKE + "const drafts={}; let draftFor=null;\n"
                   + "\n".join([const("toLabel"), const("toPlace"), func("renderTo"), func("swapDraft")])
                   + "\n" + body)

    def test_the_empty_box_names_the_orchestrator_or_the_thread(self):
        # 8 Dec, the user: no "your message goes to ..." label above the box; the box itself says it
        self.assertNotIn("to-who", HTML + PAGE + CSS)
        self.assertNotIn("your message goes", PAGE)
        got = self.ask("const out=[];"
                       "for(const id of ['ORCH','T65']){ renderTo(S.threads[id]);"
                       "  out.push([els.msg.placeholder, els.composer.classList.on.has('to-thread')]); }"
                       "renderTo(undefined); out.push([els.msg.placeholder, els.composer.classList.on.has('to-thread')]);"
                       "console.log(JSON.stringify(out));")
        self.assertEqual(got, [["write to the orchestrator", False],
                               ["write to T65 · sample importer", True],          # a thread's box: orange edge
                               ["pick a thread on the right", False]])

    def test_each_thread_keeps_its_own_draft(self):
        # 8 Dec: words typed for one thread stayed in the box on every other thread and read like a suggestion
        got = self.ask("const out=[];"
                       "swapDraft('T65'); els.msg.value='for the importer';"
                       "swapDraft('ORCH'); out.push(els.msg.value); els.msg.value='for the orchestrator';"
                       "swapDraft('T65'); out.push(els.msg.value);"
                       "swapDraft('ORCH'); out.push(els.msg.value); els.msg.value='  ';"
                       "swapDraft('T65'); swapDraft('ORCH'); out.push(els.msg.value, Object.keys(drafts).sort());"
                       "console.log(JSON.stringify(out));")
        self.assertEqual(got, ["", "for the importer", "for the orchestrator", "", ["T65"]])

    def test_the_box_is_not_refilled_by_the_browser(self):
        self.assertIn('<textarea id="msg" placeholder="type here" autocomplete="off"', HTML)

    def test_no_send_to_the_orchestrator_instead_link(self):
        # 8 Dec, the user: the link was not needed ("still there"); the orchestrator is picked on the right
        self.assertNotIn("orchestrator instead", HTML)
        for text in ("to-orch", "toOrch"):
            self.assertNotIn(text, HTML + PAGE + CSS)

    def test_no_sent_to_line_after_a_send(self):
        # 9 Dec, the user: the "sent to the orchestrator" / "sent to T.." line above the box is not wanted
        for text in ("to-line", "to-sent", "toSent", '"sent "+', "sent to the orchestrator"):
            self.assertNotIn(text, HTML + PAGE + CSS)
        self.assertIn('<div class="composer" id="composer">', HTML)
        self.assertIn(".composer.to-thread textarea{border-color:var(--orange)}", CSS)
        self.assertIn('<textarea id="msg" placeholder="type here" autocomplete="off"', HTML)


@unittest.skipUnless(NODE, "node is not installed")
class CompareView(unittest.TestCase):
    """The stats' "compare periods" (board/periods.py through /api/stats/compare): the period's numbers, the
    baseline's beside them with better or worse, per model and effort, per reviewer, and "record as baseline"."""
    CMP = "\n".join([const("CMP_ROWS"), const("cmpQ"), const("dayStr"), func("cmpDefaults"), func("cmpArgs"),
                     func("cmpFmt"), func("cmpTable"), func("cmpBy"), func("cmpReviewers"), const("when"),
                     # up to the page's async loaders, which the record test brings in by itself
                     func("cmpHtml").split("\n  async function")[0]])
    TOTAL: ClassVar[dict[str, Any]] = {
        "spend": 120.5, "spendPerDay": 17.21, "spendByKind": {"work": 90, "review": 10, "orchestrator": 15, "engine": 5.5},
        "threads": 12, "finished": 9, "reviews": 10, "reviewsStarted": 11, "reviewsPassed": 7, "reviewsMustFix": 3,
        "reviewsSignificant": 2, "reviewsSignificantEstimated": 1, "reviewsNothingShare": 0.6, "reworkShare": 0.25}
    GROUP: ClassVar[dict[str, Any]] = {"model": "claude-sonnet-5-5", "effort": "<medium>", "threads": 8, "finished": 6,
                                       "spend": 40, "spendPerDay": 5.71, "spendPerThread": 5, "reworkShare": 0.25,
                                       "reviewsNothingShare": 0.5, "finishedPerDay": 0.86, "reviewsStarted": 4,
                                       "reviewsPassed": 2, "reviewsMustFix": 2, "reviewsSignificant": 1}
    PERIOD: ClassVar[dict[str, Any]] = {
        "from": "2026-12-14T00:00:00Z", "to": "2026-12-21T00:00:00Z", "days": 7, "total": TOTAL, "by": [GROUP],
        "reviewers": [{"model": "claude-opus-5-5", "effort": "high", "reviews": 10, "cost": 10, "passed": 7, "mustFix": 3,
                       "nothing": 6, "nothingShare": 0.6}], "noSpend": 4}
    COMPARE: ClassVar[dict[str, Any]] = {
        "period": PERIOD,
        "baseline": {"id": "b1", "name": "before <sonnet>", "byHand": True, "from": "2026-12-12T18:00Z", "to": "2026-12-13T05:30Z"},
        "rows": [{"metric": "spendPerDay", "now": 17.21, "baseline": 30, "change": -0.426, "verdict": "better"},
                 {"metric": "reworkShare", "now": 0.25, "baseline": 0.2, "change": 0.25, "verdict": "worse"},
                 {"metric": "reviewsSignificant", "now": 2, "baseline": 14, "change": -0.857, "verdict": None, "estimated": 1}],
        "by": [{"model": "claude-sonnet-5-5", "effort": "<medium>",
                "rows": [{"metric": "spendPerThread", "now": 5, "baseline": 8, "change": -0.375, "verdict": "better"},
                         {"metric": "reworkShare", "now": 0.25, "baseline": None, "change": None, "verdict": None}]}]}

    def html(self, j, baseline=""):
        return run(self.CMP + f"\ncmpQ.from='2026-12-14'; cmpQ.to='2026-12-20'; cmpQ.baseline={json.dumps(baseline)};"
                   "cmpList=[{id:'b1',name:'before <sonnet>',recorded:'2026-12-13T10:00:00Z'}];"
                   f"\nconsole.log(JSON.stringify(cmpHtml({json.dumps(j)})));")

    def test_against_a_baseline(self):
        h = self.html(self.COMPARE, "b1")
        self.assertIn('<option value="b1" selected>before &lt;sonnet&gt; (2026-12-13)</option>', h)
        self.assertIn('baseline "before &lt;sonnet&gt;": 2026-12-12 18:00 UTC to 2026-12-13 05:30 UTC (written by hand', h)
        self.assertIn('<td>spend per day</td><td>$17.21</td><td>$30.00</td><td class="good">-43% better</td>', h)
        self.assertIn('<td>threads that needed rework</td><td>25%</td><td>20%</td><td class="bad">+25% worse</td>', h)
        # an estimate says so, with why
        self.assertIn('<td>2 <span class="dash-note" title="reviews from before the board recorded whether a fix followed', h)
        self.assertIn("(1 estimated)</span></td><td>14</td>", h)

    def test_by_model_and_effort_against_the_baseline(self):
        h = self.html(self.COMPARE, "b1")
        by = h[h.index("by model and effort"):h.index("reviewers")]
        self.assertIn("claude-sonnet-5-5 · &lt;medium&gt;", by)
        self.assertIn('<td>$5.00 <span class="dash-note good">vs $8.00</span></td>', by)
        self.assertIn("<td>25%</td>", by)                         # no baseline number: the period's alone
        for label in ("finished / day", "spend / day", "reviews started", "passed", "with must-fix", "significant catches"):
            self.assertIn(f"<th>{label}</th>", by)
        self.assertIn("<td>$40.00</td><td>$5.71</td>", by)           # spend, then spend per day

    def test_the_period_alone_and_the_summary(self):
        h = self.html(self.PERIOD)
        self.assertIn('<option value="">no baseline</option>', h)
        self.assertNotIn(" selected>", h)
        self.assertIn("7 days: $120.50 spent (work $90.00, reviews $10.00, orchestrator $15.00, decision engine $5.50)", h)
        self.assertIn("12 threads, 9 finished · 10 reviews (11 started), 7 passed, 3 with must-fix", h)
        self.assertIn("4 runs logged no cost", h)
        self.assertIn('<td>significant catches (must-fix, then fixed)</td><td>2 <span class="dash-note"', h)
        self.assertIn("<td>–</td><td>–</td>", h)                   # nothing to compare against
        rev = h[h.index("reviewers"):]
        self.assertIn("<td>claude-opus-5-5 · high</td><td>10</td><td>$10.00</td><td>7</td><td>3</td><td>60%</td>", rev)

    def test_dates_and_the_last_day_included(self):
        got = run(self.CMP + "\ncmpQ.from='2026-12-14'; cmpQ.to='2026-12-31';"
                  "console.log(JSON.stringify(cmpArgs().toString()));")
        self.assertEqual(got, "from=2026-12-14&to=2027-01-01")

    def test_record_as_baseline_posts_the_period(self):
        got = run(self.CMP + "\nlet sent=null, loads=0; const prompt=()=>'week on sonnet', alert=()=>{};"
                  "const post=async (path,body)=>{ sent=[path,body]; return {id:'2026-12-21-week-on-sonnet'}; };"
                  "const cmpLoad=()=>{ loads++; };\n" + afunc("cmpRecord") +
                  "\ncmpQ.from='2026-12-14'; cmpQ.to='2026-12-20';"
                  "cmpRecord().then(()=>console.log(JSON.stringify({sent,loads,baseline:cmpQ.baseline,list:cmpList})));")
        self.assertEqual(got["sent"], ["/api/stats/baseline", {"name": "week on sonnet", "from": "2026-12-14", "to": "2026-12-21"}])
        self.assertEqual((got["loads"], got["baseline"], got["list"]), (1, "2026-12-21-week-on-sonnet", None))


@unittest.skipUnless(NODE, "node is not installed")
class DeepAppLinks(unittest.TestCase):
    """A deep link (#app/<app>/<tab>, or #<app>/<tab> for the four apps) names a canvas app and its tab; a thread's
    address (#T42, a uuid) is no app link; tab aliases resolve to the app's own tab names."""

    def test_links_name_an_app_and_a_tab(self):
        body = const("APP_TAB_ALIAS") + const("DEEP_APPS") + func("deepLinkTarget") + (
            "console.log(JSON.stringify(['#app/stats/morning-report','#settings/appearance','#app/boards/all','#app/threads/needs',"
            "'#threads/needs-you','#APP/Stats','#app/stats/','#T42','#00000000-0000-4000-8000-000000000042','#app/nope/x','','#app/settings/a/b']"
            ".map(h=>{ const d=deepLinkTarget(h); return d&&[d.app,d.tab,d.href]; })));")
        self.assertEqual(run(body), [["stats", "morning", "#app/stats/morning-report"], ["settings", "appearance", "#app/settings/appearance"],
                                     ["boards", "all", "#app/boards/all"], ["threads", "need", "#app/threads/needs"],
                                     ["threads", "need", "#app/threads/needs-you"], ["stats", "", "#app/stats"], ["stats", "", "#app/stats"],
                                     None, None, ["nope", "x", "#app/nope/x"], None, None])

    def test_a_tab_the_app_does_not_have_is_not_known(self):
        """The guard that keeps an unknown tab from switching apps: each app knows only its own tabs."""
        body = const("DASH_TABS") + const("settingsPanels") + func("deepTabKnown") + (
            "const document={querySelector:q=>/data-f=\"(need|working|done|all)\"/.test(q)?{}:null}, CSS={escape:x=>x};"
            "console.log(JSON.stringify([['boards','all'],['boards','nope'],['stats','morning'],['stats','morning-report'],"
            "['settings','appearance'],['settings','unknown'],['settings','constructor'],['threads','need'],['threads','needs'],"
            "['threads','working'],['nope','all']].map(([a,t])=>deepTabKnown(a,t))));")
        self.assertEqual(run(body), [True, False, True, False, True, False, False, True, False, True, False])


@unittest.skipUnless(NODE, "node is not installed")
class Dashboard(unittest.TestCase):
    """The stats page: 7-day metrics on top, then agent runs as stacked bars per hour or day with filters, read from
    GET /api/stats."""
    DASH = "\n".join([const("DASH_DIMS"), const("DASH_COLORS"), const("DASH_MAX"), func("dashUrl"), func("dashSeries"),
                      func("dashChart"), const("STAT_WHY"), func("statFmt"), func("statTrend"), func("statSpark"),
                      func("statCard"), func("statsHtml"), func("usageHtml"), func("dashHtml")])
    NOW: ClassVar[dict[str, Any]] = {
        "threads": 14, "threadsPerDay": 2.0, "threadsPerHour": 0.083, "turnsPerThread": 8.0, "tokensPerThread": 2000000,
        "complexity": 1.9, "complexityEstimated": 3, "decisions": 21, "decisionsPerThread": 1.5, "decisionsPerHour": 0.125,
        "decisionsPerWorkHour": 0.8, "decisionsBy": {"engine": 10, "orchestrator": 5, "card": 3, "failed": 1, "done": 2},
        "prsOpened": 9, "prsMerged": 7, "reviews": 4, "reviewsBy": {"quality": 3, "<sec>": 1}, "reviewsMustFix": 2,
    }
    METRICS: ClassVar[dict[str, Any]] = {
        "now": NOW, "before": dict(NOW, turnsPerThread=6.0, tokensPerThread=1400000, threadsPerDay=1.0, decisionsPerThread=3.0, complexity=1.9),
        "series": {"labels": ["Mon 01 Dec", "Tue 02 Dec", "Wed 03 Dec"], "threadsPerDay": [1.0, 1.5, 2.0],
                   "decisionsPerThread": [3.0, None, 1.5]},
    }
    DATA: ClassVar[dict[str, Any]] = {
        "period": "week", "by": "engine", "filters": {},
        "buckets": [{"start": i, "label": f"Mon 0{i} Dec", "threads": i % 3} for i in range(7)],
        "series": [{"key": "claude", "counts": [1, 2, 0, 4, 0, 1, 3]}, {"key": "codex", "counts": [0, 1, 0, 0, 2, 0, 1]}],
        "breakdown": [{"value": "claude", "runs": 11, "threads": 4, "guessed": 0}, {"value": "<codex>", "runs": 4, "threads": 2, "guessed": 1}],
        "totals": {"threads": 5, "runs": 15, "perThread": 3.0, "backfilled": 6},
        "options": {"engine": ["claude", "codex"], "repo": ["osnova-gmbh/board"]},
        "metrics": METRICS,
    }

    def html(self, data=None, q=None):
        q = q or {"period": "week", "by": "engine", "f": {}}
        return run(self.DASH + f"\nconsole.log(JSON.stringify(dashHtml({json.dumps(data or self.DATA)},{json.dumps(q)})));")

    def test_url_carries_period_dimension_and_filters(self):
        url = run(self.DASH + "\nconsole.log(JSON.stringify(dashUrl({period:'day',by:'repo',f:{engine:'codex',model:''}})));")
        self.assertEqual(url, "/api/stats?period=day&by=repo&engine=codex")

    def test_the_two_key_metrics_lead_with_their_trend(self):
        h = self.html()
        top = h[h.index('class="st-top"'):h.index('class="st-row"')]
        self.assertLess(top.index("threads per day"), top.index("your decisions per thread"))
        self.assertIn('<div class="st-val">2</div><span class="st-trend good">▲ +100% vs 7 days before</span>', top)
        # fewer decisions per thread is the good direction
        self.assertIn('<div class="st-val">1.5</div><span class="st-trend good">▼ -50% vs 7 days before</span>', top)
        self.assertIn("0.13 per hour · 0.8 per hour of agent work · 21 in the last 7 days", top)
        self.assertEqual(top.count('<svg class="st-spark"'), 2)         # a gap in a series is skipped, not drawn as 0

    def test_rising_turns_and_tokens_are_bad(self):
        html = self.html()
        for label, change in (("turns per thread", 33), ("tokens per thread", 43)):
            trend = re.search(r'class="st-trend (\w+)">([^<]+)', html.split(label, 1)[1])
            self.assertEqual(trend.groups(), ("bad", f"▲ +{change}% vs 7 days before"))

    def test_constraints_counts_and_why(self):
        h = self.html()
        row = h[h.index('class="st-row"'):h.index('class="st-whys"')]
        for label in ("turns per thread", "tokens per thread", "complexity", "pull requests merged", "reviews"):
            self.assertIn(label, row)
        self.assertIn('<div class="st-val">2.0M</div>', row)
        self.assertIn("mostly medium · estimated for 3 of 14, the orchestrator&#39;s size for 11", row.replace("'", "&#39;"))
        none = self.html(dict(self.DATA, metrics=dict(self.METRICS, now=dict(self.NOW, complexityEstimated=0))))
        self.assertIn("the orchestrator's size for all 14", none)
        self.assertIn("= same vs 7 days before", row)            # complexity held
        self.assertIn("9 opened", row)
        self.assertIn("3 quality · 1 &lt;sec&gt; · 2 found must-fix", row)
        whys = h[h.index('class="st-whys"'):]
        for label in ("Permission cards", "Thread questions", "Super questions", "Other owner actions"):
            self.assertIn(label, whys)

    def test_the_stats_leave_room_for_the_comparison(self):
        self.assertIn('<div id="cmp-body" class="cmp"></div>', self.html())

    def test_runs_chart_legend_and_breakdown_stay(self):
        h = self.html()
        self.assertIn('<strong class="dash-title">stats</strong>', h)
        self.assertIn("agent runs: 15 in 5 threads, 3 per thread", h)
        self.assertIn('<svg class="dash-svg"', h)
        self.assertEqual(h.count("<rect "), 8)                       # one per non-zero count
        self.assertIn("<title>Mon 03 Dec · claude: 4 runs</title>", h)
        self.assertIn('class="dash-thr"', h)                         # threads per bucket as a line over the bars
        self.assertIn("&lt;codex&gt;", h)                            # values are escaped
        self.assertNotIn("<codex>", h)
        self.assertIn('data-dash-period="week" aria-pressed="true"', h)
        self.assertIn("6 of these runs are from before", h)
        for dim in ("engine", "model", "effort", "repo", "where", "kind"):
            self.assertIn(f'data-dash-f="{dim}"', h)

    def test_no_metrics_from_an_older_server(self):
        h = self.html(dict(self.DATA, metrics=None))
        self.assertNotIn("st-top", h)
        self.assertIn('<svg class="dash-svg"', h)

    def test_many_values_stack_as_other(self):
        data = dict(self.DATA, series=[{"key": f"m{i}", "counts": [1] * 7} for i in range(10)])
        keys = run(self.DASH + f"\nconsole.log(JSON.stringify(dashSeries({json.dumps(data)}).map(s=>[s.key,s.counts[0]])));")
        self.assertEqual(len(keys), 7)
        self.assertEqual(keys[-1], ["other (4)", 4])

    def test_empty_period_says_so(self):
        data = dict(self.DATA, series=[], breakdown=[], totals={"threads": 0, "runs": 0, "perThread": 0, "backfilled": 0})
        h = self.html(data, {"period": "day", "by": "kind", "f": {"engine": "pi"}})
        self.assertIn("no agent runs", h)
        self.assertIn("with these filters", h)
        self.assertIn('<option value="pi" selected>pi</option>', h)  # a chosen filter stays even with no runs left
        self.assertNotIn('<svg class="dash-svg"', h)

    def test_page_has_the_button_and_the_view(self):
        bridge = HTML.split('<nav class="bridge"', 1)[1].split("</nav>", 1)[0]
        self.assertIn('id="dash-open" data-view-go="stats" aria-pressed="false" aria-label="stats" data-tip="stats · 3"', bridge)
        self.assertIn('<section class="dash" id="dash" data-tab="overview" hidden aria-label="stats">', HTML)
        self.assertIn("body.in-dash .table-container", CSS)

    def test_the_page_says_what_the_period_changes_and_opens_at_its_top(self):
        # 13 Dec: "until I clicked on it once again, it did nothing". Opened from far down the table the page stayed in
        # the stats' lower half, the tab still looked chosen, and the period buttons left the big numbers as they were
        h = self.html()
        self.assertIn("each number is its average over the 7 days up to now; the period above sets how far back", h)
        self.assertIn("threads worked on in the last 7 days", h)
        self.assertIn("body.in-dash .threads-tabs{display:none}", CSS)     # the stats show their own tabs in its place
        show = PAGE[PAGE.index("function dashShow("):PAGE.index("dashLoad(); } }", PAGE.index("function dashShow("))]
        self.assertIn('scrollIntoView({block:"start"})', show)

    def test_the_stats_stay_open_when_the_page_reloads_itself(self):
        # the page reloads itself when the board's files change; the open stats, their period and filters come back
        mem = "const store={}; const sessionStorage={setItem:(k,v)=>{store[k]=v;},getItem:k=>store[k]??null};"
        body = "\n".join([mem, const("DASH_KEY"), func("dashKeep"), func("dashKept"),
                          "let dashOn=true, dashTab='latency'; const dashQ={period:'day',by:'repo',f:{engine:'codex'}}; dashKeep();",
                          "const a=dashKept(); store[DASH_KEY]='{broken'; const b=dashKept();",
                          "console.log(JSON.stringify([a,b]));"])
        self.assertEqual(run(body), [{"on": True, "q": {"period": "day", "by": "repo", "f": {"engine": "codex"}}, "tab": "latency"}, None])
        boot = PAGE[PAGE.index('const kept=dashKept();'):PAGE.index("dashShow(true); }")]
        self.assertIn("if(kept&&kept.on)", boot)
        self.assertIn("dashKeep();", PAGE[PAGE.index("function dashShow("):PAGE.index("function dashShow(") + 600])

if __name__ == "__main__":
    unittest.main()


class ReplyFromNeedsYou(unittest.TestCase):
    """A reply to a thread in "needs you" sends it to work on its own: the panel goes back to the orchestrator. A
    message to a thread that is working keeps the panel on it."""
    def setUp(self):
        if not NODE:
            self.skipTest("node is not installed")

    def after_send(self, status, fail=False, view="chat"):
        run_state = "running" if status == "working" else "idle"
        body = "\n".join([
            "const el={value:'',dataset:{},textContent:'',placeholder:'',classList:{add(){},remove(){}},focus(){}};",
            "const $=()=>el; let sel='T1', sending=false, connected=true; const outbox=[], pendingAtt={};",
            "const render=()=>{}, renderPanel=()=>{}, renderTray=()=>{}, status=()=>{}, queueOffline=()=>{}, scrWritten=()=>{};",
            func("applySent"),
            f"const view='{view}';",
            "const setTimeout=()=>{};",
            "async function post(){ " + ("throw new Error('no');" if fail else "return {};") + " }",
            f"S.threads={{ORCH:{{id:'ORCH'}},T1:{{id:'T1',status:'{status}',run:'{run_state}'}}}};",
            const("scrSnoozedAway"), const("scrHidden"), const("scrNeeds"), afunc("send"),
            "send('hi').catch(()=>{}).finally(()=>console.log(JSON.stringify(sel)));",
        ])
        return run(body)

    def test_probe_id_is_not_a_thread_snapshot(self):
        body = "\n".join([
            func("applySent"),
            "S.threads={T1:{id:'T1',status:'need'}};",
            "applySent('T1',{thread:'T92'});",
            "const probe={...S.threads.T1};",
            "applySent('T1',{thread:{id:'T1',status:'working'}});",
            "console.log(JSON.stringify([probe,S.threads.T1]));",
        ])
        self.assertEqual(run(body), [{"id": "T1", "status": "need"}, {"id": "T1", "status": "working"}])

    def test_needs_you_keeps_the_open_chat(self):
        # the right canvas stays on the thread the user answered: no jump back to the orchestrator
        self.assertEqual(self.after_send("need"), "T1")

    def test_a_working_thread_keeps_the_panel(self):
        self.assertEqual(self.after_send("working"), "T1")

    def test_a_failed_send_stays(self):
        self.assertEqual(self.after_send("need", fail=True), "T1")

    def test_the_cards_move_on_by_themselves(self):
        self.assertEqual(self.after_send("need", view="screens"), "T1")   # the deck is not yanked to the orchestrator


@unittest.skipUnless(NODE, "node is not installed")
class BatchGroups(unittest.TestCase):
    """A batch's threads sit together under one header with the topic and the whole batch's progress, on every tab;
    standalone threads stay as they are; a batch that is all done starts folded."""
    HELPERS = "\n".join([const("batchMembers"), const("batchOf"),
                         func("batchProgress"), func("batchLine"), const("batchFold"), const("folded"), func("foldBatch"),
                         func("groupRows"), func("batchHead")])

    def go(self, threads, expr, batches=None, *, grouped=True):
        S = {"threads": {t["id"]: t for t in threads}, "messages": [], "permissions": [],
             "batches": batches if batches is not None else {"b1": {"id": "b1", "topic": "azure phase 2"}}}
        return run(f"S={json.dumps(S)}; const groupBatches={json.dumps(grouped)};\n{self.HELPERS}\nconsole.log(JSON.stringify({expr}));")

    THREADS = ({"id": "ORCH", "status": "need"},
               {"id": "T10", "status": "done", "batch": "b1"},
               {"id": "T05", "status": "need", "title": "standalone"},
               {"id": "T9", "status": "working", "run": "running", "batch": "b1"},
               {"id": "T11", "status": "need", "batch": "b1", "complete": True},
               {"id": "T12", "status": "need", "batch": "b1", "startWhen": {"text": "T9 done"}},
               {"id": "T13", "status": "need", "batch": "b1"},
               {"id": "P1", "status": "working", "kind": "probe", "spawned_by": "T9"})

    def test_members_sit_together_in_their_order_under_one_header(self):
        rows = self.go(self.THREADS, "groupRows(Object.values(S.threads)).map(r=>r.head?'#'+r.head:r.id)")
        self.assertEqual(["ORCH", "#b1", "T10", "T9", "T11", "T12", "T13", "P1", "T05"], rows)

    def test_flat_mode_ignores_folds_and_returns_the_original_list(self):
        self.assertTrue(self.go(self.THREADS, "(foldBatch('b1'), (list=>groupRows(list)===list)(Object.values(S.threads)))",
                                grouped=False))

    def test_header_names_the_topic_and_the_whole_batchs_progress(self):
        self.assertEqual("1 of 5 done · 1 to accept · 1 working · 1 needs you · 1 waiting",
                         self.go(self.THREADS, "batchLine('b1')"))
        head = self.go(self.THREADS, "batchHead('b1')")
        self.assertIn('data-batch-toggle="b1"', head)
        self.assertIn("azure phase 2", head)
        self.assertIn('aria-expanded="true"', head)

    def test_a_tab_shows_only_its_members_but_the_header_counts_all(self):
        rows = self.go(self.THREADS, "groupRows(Object.values(S.threads).filter(t=>t.id==='T13'||t.id==='T05'))"
                                     ".map(r=>r.head?'#'+r.head:r.id)")
        self.assertEqual(["T05", "#b1", "T13"], rows)

    def test_a_batch_all_done_starts_folded_and_a_click_unfolds_it(self):
        done = [{"id": "T1", "status": "done", "batch": "b1"}, {"id": "T2", "status": "done", "batch": "b1"}]
        self.assertEqual(["#b1"], self.go(done, "groupRows(Object.values(S.threads)).map(r=>r.head?'#'+r.head:r.id)"))
        self.assertEqual(["#b1", "T1", "T2"],
                         self.go(done, "(foldBatch('b1'), groupRows(Object.values(S.threads)).map(r=>r.head?'#'+r.head:r.id))"))

    def test_lone_or_unknown_batches_stay_standalone(self):
        lone = [{"id": "T1", "status": "need", "batch": "b1"}, {"id": "T2", "status": "need", "batch": "gone"},
                {"id": "T3", "status": "need", "batch": "gone"}]
        self.assertEqual(["T1", "T2", "T3"], self.go(lone, "groupRows(Object.values(S.threads)).map(r=>r.head?'#'+r.head:r.id)"))

    def test_rows_are_drawn_grouped_and_the_header_folds(self):
        self.assertIn("groupRows(shown).map(t=>{", PAGE)
        self.assertIn("if(t.head) return batchHead(t.head);", PAGE)
        self.assertIn('const bt=e.target.closest("[data-batch-toggle]"); if(bt){ foldBatch(bt.dataset.batchToggle); render(); return; }', PAGE)
        self.assertRegex(CSS, r"tr\.batch-head td\{")


@unittest.skipUnless(NODE, "node is not installed")
class FollowupsAndOrchFolding(unittest.TestCase):
    def test_no_blue_followups_card_in_chat(self):
        self.assertNotIn("html.push(followBlock(t))", PAGE)
        self.assertNotRegex(CSS, r"\.screen\.followups\{")
        self.assertNotIn("#eef2f6", CSS)
        self.assertNotIn("#17232c", CSS)

    def test_internal_decision_engine_prompts_are_hidden_on_work_threads_and_screens(self):
        self.assertNotIn('m.decider==="engine"?"decision engine"', PAGE)
        self.assertIn("const hidePrompt=m=>!s.orch&&(!!m.by_orch||!!boardSent(m)||(!!m.from_agent&&(m.decider===\"orchestrator\"||m.decider===\"intake\")));", PAGE)

    def test_followups_digest_appears_in_screens_card(self):
        self.assertIn('lines.push(scrLine("Found: "+f.found))', PAGE)
        self.assertIn('lines.push(scrLine("Recommends: "+f.recommends))', PAGE)
        self.assertIn('lines.push(scrLine("Costs: "+f.costs))', PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class AdditiveUiSurfacesAndDefectFixes(unittest.TestCase):
    def test_safe_uri_allows_only_validated_schemes(self):
        code = (
            const("safeUri")
            + "\nconsole.log(JSON.stringify(["
            + "safeUri('claude://resume?session=abc', true),"
            + "safeUri('codex://threads/abc', true),"
            + "safeUri('claude://resume?session=abc', false),"
            + "safeUri('https://example.com/a', false),"
            + "safeUri('http://127.0.0.1:7820/', false),"
            + "safeUri('javascript:alert(1)', true),"
            + "safeUri('data:text/html,<h1>x</h1>', true),"
            + "safeUri('file:///etc/passwd', true),"
            + "safeUri('claude://bad space', true)"
            + "]));"
        )
        self.assertEqual(
            run(code),
            [
                "claude://resume?session=abc",
                "codex://threads/abc",
                "",
                "https://example.com/a",
                "http://127.0.0.1:7820/",
                "",
                "",
                "",
                "",
            ],
        )

    def test_long_thread_title_is_ellipsized_in_composer_placeholder(self):
        code = (
            const("toLabel") + "\n" + const("toPlace") + "\n"
            + "const longTitle = 'A very long thread title that used to wrap onto three lines and clip into the composer bottom border';\n"
            + "console.log(JSON.stringify([toPlace({id:'T77',title:longTitle,driver:'board'}), toPlace({id:'T78',title:'short',driver:'board'})]));"
        )
        long_ph, short_ph = run(code)
        self.assertTrue(long_ph.startswith("write to T77 · "))
        self.assertTrue(long_ph.endswith("…"))
        self.assertLessEqual(len(long_ph), 60)
        self.assertEqual(short_ph, "write to T78 · short")

    def test_usage_html_renders_and_escapes_compaction_telemetry(self):
        data = {
            "note": "Estimates",
            "engines": [],
            "compaction": {
                "totals": {
                    "compactions": 2,
                    "ok": 2,
                    "failed": 0,
                    "warm": 1,
                    "cold": 1,
                    "overhead_tokens": {"total": 24000},
                    "overhead_usd": 0.18,
                    "compaction_token_share": 0.245,
                    "compaction_output_share": 0.112,
                },
                "by_arm": [
                    {
                        "arm": "arm-<script>x</script>",
                        "compactions": 2,
                        "ok": 2,
                        "overhead_tokens": {"total": 24000},
                        "compaction_token_share": 0.245,
                    }
                ],
            },
        }
        rendered = run(func("usageHtml") + "\nconsole.log(JSON.stringify(usageHtml(" + json.dumps(data) + ")));")
        self.assertIn("data-compaction-telemetry", rendered)
        self.assertIn("2 compactions (2 ok)", rendered)
        self.assertIn("24.5%", rendered)
        self.assertIn("arm-&lt;script&gt;x&lt;/script&gt;", rendered)
        self.assertNotIn("<script>x</script>", rendered)

    def test_welcome_and_done_cards_replace_raw_emojis_with_inline_svg(self):
        for ch in ("\U0001F680", "\U0001F916", "\U0001F449", "\u2705"):
            self.assertNotIn(ch, PAGE)
        self.assertIn('<svg class="sc-ico"', PAGE)
        self.assertIn('id="tab-plugins"', HTML)
        self.assertIn('id="settings-plugins"', HTML)

    def test_settings_is_a_canvas_app_with_the_shared_tab_skeleton(self):
        self.assertNotIn('<dialog class="who marked" id="who"', HTML)
        self.assertRegex(HTML, r'<section class="canvas-app settings-app who" id="who" hidden')
        tabs = re.findall(r'data-settings-tab="([a-z]+)"', HTML)
        self.assertEqual(tabs, ["general", "engines", "federation", "plugins", "appearance"])
        self.assertIn('data-view-go="settings"', HTML)
        self.assertNotIn('role="menu"', HTML)

    def test_browser_additive_ui_surfaces_import_does_not_open_default_store(self):
        import sys

        probe = (
            "import importlib.util, sys; "
            f"spec = importlib.util.spec_from_file_location('probe_additive', {str(ROOT / 'tests' / 'browser' / 'test_additive_ui_surfaces.py')!r}); "
            "mod = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(mod); "
            "assert 'board.store' not in sys.modules, 'board.store imported at collection time'"
        )
        res = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)


