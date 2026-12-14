"""Board page logic: tabs while a thread works, the short "why", bare links, and no "none" buttons.

The helpers are taken from static/board.js as they are and run in node, so the tests follow the page's real code.
Before the split lands (index.html still inlines its <style> and <script>) the same checks read the inline blocks.
BOARD_PAGE=index.next.html points the markup checks at another page file.
"""
import json
import types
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
    m = re.search(r"^  function " + re.escape(name) + r"\(.*?(?=^  (?:const|function|//))", PAGE, re.S | re.M)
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
    "const renderOutInd=()=>{}, renderOutFail=()=>{}, optimOf=()=>null, optimLine=()=>'', outbox=[], outShown=()=>true, outHas=()=>false, outLabel=()=>'', outPending=()=>false;",
    const("TAB_NOTE"), const("snoozed"), const("onHold"), const("heldByYou"), const("ACTOR_SHORT"), const("ACTOR_WORDS"), const("actorShort"), const("holdWho"), const("nothing"), const("DECIDING_NOTE"), const("deciding"), const("parked"), const("parkOwn"), const("parkNote"), func("untilText"),
    const("parkLine"), const("esc"), const("trimTail"), const("linkBare"), const("md"), const("hm"), const("clip"),
    const("FILE_RE"), const("BARE_RE"), const("fspan"), func("fileMark"),
    const("inl"), const("junkOpt"), const("closeOpt"), const("closedOpt"), const("dropOpt"), const("liveParts"), const("sumWait"), const("summarizing"), const("isRunning"), const("busy"), const("waitOn"), const("waitStart"), const("waitsQuietly"), const("expiredStop"), const("tabOf"),
    const("orchAsked"), const("canRedecide"), const("againBtn"),
    const("openWhy"), const("decKey"), const("decWords"), const("shortWhy"), func("decLine"),
    func("waitingPerms"), const("permWhy"), const("checking"),
    const("fileName"), func("describe"), const("permBy"), const("isOrderer"), const("senderOf"), const("refKind"), const("boardSent"), const("newsFrom"), const("answerBy"), const("permOwner"), const("byLines"),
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


@unittest.skipUnless(NODE, "node is not installed")
class WorkingTab(unittest.TestCase):
    def tab(self, thread, messages=()):
        return run(f"S.messages={json.dumps(list(messages))}; console.log(JSON.stringify(tabOf({json.dumps(thread)})));")

    def test_a_stop_whose_clock_ran_out_is_the_users(self):
        # board/effective.py: an orchestrator hold, a wait or a park past its clock is "needs you"; before it, as it was
        hold = {"why": "kept for the judge", "by": "orchestrator", "at": "2026-12-12T09:00:00Z", "stop": False}
        gone = {"state": "needs", "kind": "expired:orchestrator", "why": "kept for the judge", "until": "2026-12-13T09:00:00Z"}
        self.assertEqual(self.tab({"id": "T1", "status": "need", "hold": hold, "effective": gone}), "need")
        self.assertEqual(self.tab({"id": "T1", "status": "need", "hold": hold,
                                   "effective": dict(gone, state="working", kind="orchestrator")}), "working")
        self.assertEqual(self.tab({"id": "T1", "status": "need", "hold": hold}), "working", "an older server sends no effective")
        self.assertEqual(self.tab({"id": "T1", "status": "need", "waitFor": {"text": "x"}, "effective": dict(gone, kind="expired:wait")}), "need")
        self.assertEqual(self.tab({"id": "T1", "status": "working", "effective": dict(gone, kind="expired:idle-working")}), "working",
                         "working with nothing going stays the rounds'")
        self.assertEqual(self.tab({"id": "T1", "status": "done", "effective": gone}), "done")

    def test_running_or_deciding_is_working_whatever_the_status(self):
        self.assertEqual(self.tab({"id": "T14", "status": "need", "run": "running"}), "working")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "deciding": True}), "working")
        self.assertEqual(self.tab({"id": "T14", "status": "done", "run": "running"}), "working")

    def test_waiting_to_start_is_working_until_blocked(self):
        # nothing is asked of the user while its condition can still happen; a blocked one asks (start or discard)
        self.assertEqual(self.tab({"id": "T14", "status": "need", "startWhen": {"text": "T13 is done"}}), "working")
        self.assertEqual(self.tab({"id": "T14", "status": "need",
                                   "startWhen": {"text": "T13 is done", "blocked": "T13 was discarded"}}), "need")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "startWhen": {"text": "T13 is done"},
                                   "hold": {"by": "user", "why": "later"}}), "need")

    def test_a_row_that_says_deciding_is_working(self):
        # 11 Dec: rows reading "the orchestrator is deciding this…" sat in "needs you"; they are working, whatever
        # their status says, and they ask the user nothing
        note = "the orchestrator is deciding this…"
        self.assertEqual(self.tab({"id": "T14", "status": "need", "needs": note}), "working")
        self.assertTrue(run(f"console.log(JSON.stringify(deciding({json.dumps({'id': 'T14', 'needs': note})})));"))
        self.assertFalse(run("console.log(JSON.stringify(orchAsked({id:'T14',status:'need',needs:DECIDING_NOTE,"
                             "lastDecision:{kind:'ask-user',at:'2026-12-11T00:00:00Z'}})));"))

    def test_an_idle_item_handed_to_the_orchestrator_is_not_working(self):
        ho = {"item": "check for Docker containers labelled for this work", "why": "no Docker in this session"}
        self.assertEqual(self.tab({"id": "T14", "status": "need", "handoff": ho, "parked": {"note": "x", "on": "orchestrator"}}),
                         "need")

    def test_an_idle_wait_on_something_outside_the_board_is_not_working(self):
        outside = {"note": "the customer's answers", "on": "outside", "why": "it waits for something outside the thread"}
        self.assertEqual(self.tab({"id": "T14", "status": "need", "parked": outside}), "need")
        put_off = dict(outside, on="you")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "parked": put_off, "needs": "Not finished: x"}), "need")

    def test_an_idle_resting_thread_is_not_working(self):
        # an automatic retry is a future action, not work currently happening
        rest = {"until": "2099-01-01T00:00:00Z", "what": "decision", "rest": "brake", "why": "brake: 40 decisions"}
        self.assertEqual(self.tab({"id": "T14", "status": "need", "limit": rest, "parked": {"note": "x", "on": "board"}}),
                         "need")

    def test_explicit_idle_waits_keep_their_reason_out_of_the_working_tab(self):
        waits = [{"parked": {"on": "outside", "note": "the board's decision service to regain capacity"}},
                 {"waitFor": {"text": "CI on PR 12"}}, {"handoff": {"item": "open its pull request"}},
                 {"limit": {"until": "2099-01-01T00:00:00Z"}}]
        for wait in waits:
            with self.subTest(wait=wait):
                t = {"id": "T413", "status": "need", "run": "idle", "needs": "", **wait}
                # T413/T574 have a finished answer; a failed/missing summary must not hide their blocker.
                for message in ({"summaryError": "ValueError"}, {}):
                    msgs = [{"thread": "T413", "state": "answered", "answer": "The command was blocked.", **message}]
                    self.assertEqual(self.tab(t, msgs), "need")
                    self.assertFalse(run(f"S.messages={json.dumps(msgs)}; console.log(JSON.stringify(busy({json.dumps(t)})));"))
                self.assertTrue(run(f"console.log(JSON.stringify(waitOn({json.dumps(t)})));"))
                self.assertEqual(self.tab(dict(t, run="running")), "working")
                self.assertEqual(self.tab(dict(t, deciding=True)), "working")

    def test_a_closed_wait_does_not_reopen_in_the_page(self):
        self.assertEqual(self.tab({"id": "T413", "status": "done", "run": "idle",
                                   "parked": {"on": "outside", "note": "an old wait"}}), "done")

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
        # while summarizing: the label, no raw answer, no question and no buttons (the user, 4 Dec), and what the agent
        # wrote while it worked stays on screen until the summary takes its place (the user, 9 Dec)
        self.assertIn(': sumWait(m)', PAGE)
        self.assertIn('<span class="who">${esc(answerBy(t,m))} · summarizing…</span>${liveParts(m.live).words?mdb(liveParts(m.live).words):""}</div>`',
                      PAGE)
        self.assertIn("const qHtml=qBtns&&!deciding(t)&&!summarizing(t) ? ", PAGE)
        self.assertIn('summarizing(t) ? `<span class="number">summarizing…</span>`', PAGE)

    def test_summarizing_keeps_the_words_not_the_steps_or_summary_lines(self):
        live = "Reading the gateway config.\n· running: cat examples/gateway.json\nAll three files read.\nDONE: read\nNEEDS YOU: nothing"
        strip = const("stripSummary")                        # liveParts uses it; some classes bring their own copy
        out = run(strip + f"console.log(JSON.stringify(liveParts({json.dumps(live)})));")
        self.assertEqual(out, {"words": "Reading the gateway config.\nAll three files read.",
                               "doing": "· running: cat examples/gateway.json"})
        self.assertEqual(run(strip + "console.log(JSON.stringify(liveParts(undefined)));"), {"words": "", "doing": ""})

    def test_counts_and_pill_use_the_same_rule(self):
        self.assertIn("const k=tabOf(t)", PAGE)
        self.assertIn('busy(t)&&!isOrch(t)?`<span class="pill working">working</span>`', PAGE)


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

    def test_there_is_no_waiting_tab_a_parked_thread_needs_you(self):
        # three tabs only: working, needs you, done (the user, 5 Dec: "waiting" makes no sense)
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": {"note": "waits for the supplier"}}), "need")
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": {"note": "x"},
                                   "needs": "Not finished: x. Start it with a button, or move it to done if that is enough."}), "need")

    def test_running_complete_closed_and_limit_threads(self):
        mark = {"note": "waits for the supplier"}
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": mark, "run": "running"}), "working")
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": mark, "complete": True}), "need")
        self.assertEqual(self.tab({"id": "T2", "status": "done", "parked": mark}), "done")
        self.assertEqual(self.tab({"id": "T2", "status": "need"}), "need")
        # a scheduled automatic resume still has no work running now
        self.assertEqual(self.tab({"id": "T2", "status": "need", "parked": mark, "limit": {"until": "x"}}), "need")
        self.assertEqual(self.tab({"id": "T2", "status": "done", "limit": {"until": "x"}}), "done")

    def test_the_row_says_what_it_waits_for_once(self):
        plain = "not finished · nothing is needed from you now"
        self.assertEqual(self.note({"parked": {"note": "waits for the supplier"}, "left": "the paid run"}), "waits for the supplier")
        self.assertEqual(self.note({"parked": {"note": "the paid run"}, "left": "the paid run"}), plain)   # LEFT is on the row already
        self.assertEqual(self.note({"parked": {"note": ""}}), plain)

    def test_no_waiting_tab_count_or_pill_on_the_page(self):
        self.assertNotIn('data-f="parked"', HTML)
        self.assertNotIn('id="n-parked"', HTML)
        self.assertNotIn(">waiting<", HTML)
        self.assertIn('<span class="pill ${esc(t.status)}">${esc(t.complete?"complete · accept":(LABEL[t.status]||t.status))}</span>', PAGE)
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

    def test_a_decision_and_a_hold_say_who_made_them(self):
        dec = "console.log(JSON.stringify(decLine({id:'T2',lastDecision:%s})));"
        self.assertIn("decision engine: sent the next step", run(dec % "{kind:'continue',words:'sent the next step',actor:'engine',at:'a'}"))
        self.assertIn("board: sent the next step", run(dec % "{kind:'continue',words:'sent the next step',actor:'rule',at:'a'}"))
        self.assertIn("you: asks you", run(dec % "{kind:'ask-user',words:'asks you',actor:'user',at:'a'}"))
        self.assertEqual(run("console.log(JSON.stringify(holdWho({status:'need',hold:{by:'orchestrator',actor:'orchestrator'}})));"),
                         "held by the orchestrator")
        self.assertEqual(run("console.log(JSON.stringify(holdWho({status:'need',hold:{by:'user',actor:'user'}})));"), "held by you")
        self.assertEqual(run("console.log(JSON.stringify(holdWho({status:'need',hold:{by:'rule',actor:'rule'}})));"), "held by a board rule")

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
        html = self.md(r"written to C:\Users\me\board\index.html.")
        self.assertIn(r'<a href="#" class="loc" data-open="C:\Users\me\board\index.html"', html)
        self.assertIn("</a>.", html)

    def inl(self, s):
        return run(f"console.log(JSON.stringify(inl({json.dumps(s)})));")

    def test_path_in_backticks(self):
        self.assertEqual(self.inl(r"see `C:\x\y.txt` now"),
                         r'see <code class="ic"><a href="#" class="loc" data-open="C:\x\y.txt" data-fpath="C:\x\y.txt" '
                         r'title="C:\x\y.txt">C:\x\y.txt</a></code> now')

    def test_paths_are_marked_for_file_links(self):
        # board/filelinks.py: the page asks which marked paths are the thread's files; only those become links
        got = self.inl("see `docs/design/remote-boards.md`, board/drivers.py:12 and `server.py`; not e.g. or v1.2 "
                       "or https://a.example/x/y.md")
        for p in ("docs/design/remote-boards.md", "board/drivers.py:12", "server.py"):
            self.assertIn(f'<span class="fpath" data-fpath="{p}">{p}</span>', got)
        self.assertEqual(got.count('class="fpath"'), 3, got)
        self.assertNotIn("fpath", self.inl("plain words, a version 1.2.3, and server.py outside code"))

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
        self.assertIn("(t.options||[]).map((o,i)=>{ if(dropOpt(t,o)||rowOff.has(i)) return \"\";", PAGE)
        self.assertIn("(t.options||[]).map((o,i)=>{ if(dropOpt(t,o)||hideOpt.has(i)) return \"\";", PAGE)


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

    def test_every_render_uses_it(self):
        self.assertIn("(t.options||[]).forEach((o,i)=>{ if(dropOpt(t,o)||hide.has(i)||(base.orch&&scrTarget(o))) return;", PAGE)   # the cards
        self.assertNotRegex(PAGE, r"\(t\.options\|\|\[\]\)\.(map|forEach)\(\(?o(,i)?\)?=>\{? ?(if\(!?)?junkOpt\(o\)")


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

    def test_a_board_made_message_names_who_sent_it_and_what_it_is(self):
        said = run("console.log(JSON.stringify(["
                   "{decider:'engine'},{decider:'orchestrator'},{decider:'intake'},{decider:'rule'},{decider:'gate'},{}"
                   "].map(m=>[senderOf(m),refKind(m)])));")
        self.assertEqual(said, [["decision engine", "decision"], ["orchestrator", "order"], ["orchestrator", "order"],
                                ["board", "message"], ["board", "message"], ["board", "message"]])

    def test_the_threads_news_names_its_threads_and_so_does_the_answer(self):
        said = run("const m={text:'Events (board, 19:29): [soon] T127 paused: x \u00b7 [soon] T126 asks you: y \u00b7 "
                   "[soon] T126 asks you: z \u00b7 [soon] T123 asks you: w',by_orch:true,orch_kind:'events'};"
                   "console.log(JSON.stringify([boardSent(m), answerBy({id:'ORCH'},m), answerBy({id:'ORCH'},{text:'hi'}),"
                   " answerBy({id:'T5'},m)]));")
        self.assertEqual(said, ["news from T127, T126, T123", "orchestrator · on news from T127, T126, T123",
                                "orchestrator", "agent"])

    def test_the_conversation_draws_them_as_one_muted_line(self):
        self.assertIn("const fromBoard=boardSent(m);", PAGE)
        self.assertIn('<div class="message board" title="${esc(hm(m.at))}"><details data-full="${esc(m.id)}:board"', PAGE)
        self.assertIn('<summary><span class="who">board</span> ${esc(fromBoard)}', PAGE)
        # checked before the orchestrator's and the user's own boxes, so neither label reaches it
        self.assertLess(PAGE.index("if(fromBoard){"), PAGE.index("} else if(m.by_orch){"))
        self.assertRegex(CSS, r"\.message\.board\{")


@unittest.skipUnless(NODE, "node is not installed")
class DecideAgain(unittest.TestCase):
    """ "decide again" is offered where a thread rests on the orchestrator's own call: a waiting thread, and a thread
    that is with the user because the orchestrator's latest decision was to ask them."""

    WAITS: ClassVar[dict[str, Any]] = {"id": "T12", "status": "need", "parked": {"note": "waits for the supplier"}}
    ASKED: ClassVar[dict[str, Any]] = {"id": "T12", "status": "need", "needs": "Which design?",
                                       "lastDecision": {"kind": "ask-user", "at": "2026-12-04T10:00:00Z"}}

    def can(self, thread, messages=()):
        return run(f"S.messages={json.dumps(list(messages))}; console.log(JSON.stringify(canRedecide({json.dumps(thread)})));")

    def msg(self, at, **more):
        return dict({"thread": "T12", "state": "answered", "at": at, "answer": "x", "summary": "s"}, **more)

    def test_a_waiting_thread_can_be_decided_again(self):
        self.assertTrue(self.can(self.WAITS))

    def test_a_thread_the_orchestrator_passed_to_the_user_can_be_decided_again(self):
        self.assertTrue(self.can(self.ASKED))
        self.assertTrue(self.can(self.ASKED, [self.msg("2026-12-04T09:00:00Z")]))                      # the answer it decided on
        self.assertTrue(self.can(self.ASKED, [self.msg("2026-12-04T11:00:00Z", state="deleted")]))
        self.assertTrue(self.can(self.ASKED, [self.msg("2026-12-04T11:00:00Z", thread="T9")]))         # another thread's

    def test_not_once_the_thread_moved_on_or_when_the_question_is_its_own(self):
        self.assertFalse(self.can(self.ASKED, [self.msg("2026-12-04T11:00:00Z")]))                     # a newer message
        self.assertFalse(self.can({"id": "T12", "status": "need", "needs": "Which design?"}))          # no decision at all
        self.assertFalse(self.can(dict(self.ASKED, lastDecision={"kind": "continue", "at": "2026-12-04T10:00:00Z"})))
        self.assertFalse(self.can(dict(self.ASKED, needs="nothing")))
        self.assertFalse(self.can(dict(self.ASKED, complete=True)))
        self.assertFalse(self.can(dict(self.ASKED, status="done")))

    def test_not_while_it_works_and_never_for_the_orchestrator(self):
        self.assertFalse(self.can(dict(self.WAITS, run="running")))
        self.assertFalse(self.can(dict(self.WAITS, deciding=True)))
        self.assertFalse(self.can(dict(self.WAITS, id="ORCH")))
        self.assertFalse(self.can(None))

    def test_the_button_is_quiet_and_says_what_it_does(self):
        self.assertEqual(run("console.log(JSON.stringify(againBtn('T12')));"),
                         '<button class="again" data-redecide="T12" title="ask the orchestrator to decide this thread again '
                         'under your current rules">decide again</button>')
        self.assertIn('data-redecide="T&quot;1"', run("""console.log(JSON.stringify(againBtn('T"1')));"""))
        self.assertRegex(CSS, r"\.again\{")

    def test_it_is_on_the_waiting_row_and_in_the_open_thread(self):
        self.assertIn('const again = parked(t)&&canRedecide(t)&&!perms.length&&!t.waitingProbe ? againBtn(t.id) : "";', PAGE)
        self.assertIn('<td>${acts||again?`<div class="acts">${acts}${again}</div>`:"—"}</td>', PAGE)
        self.assertIn('+(canRedecide(t)?againBtn(t.id):"");', PAGE)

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
        # the menu item opens the panel only with the policy in hand; anything else is a line in the menu
        self.assertIn("try{ await whoOpen(); shut(); }catch(err){ say(err.message); }", PAGE)
        self.assertIn("whoPol=await whoLoad();", PAGE)

    def test_the_menu_item_and_the_dialog_are_on_the_page(self):
        self.assertIn('<button role="menuitem" data-menu="who" aria-haspopup="dialog">who decides</button>', HTML)
        self.assertLess(HTML.index('data-menu="who"'), HTML.index('data-menu="restart"'))
        for part in ('<dialog class="who marked" id="who" aria-labelledby="who-h">', 'id="who-h">who decides</strong>',
                     'id="who-x"', 'id="who-sum"', 'id="who-body"', 'id="who-foot" role="status"'):
            self.assertIn(part, HTML)
        self.assertIn('post(url||"/api/policy",make(whoPol))', PAGE)
        self.assertIn('post("/api/redecide",{})', PAGE)
        self.assertIn('||($("who")||{}).open||($("rs")||{}).open||($("nt")||{}).open;', PAGE)             # the page doesn't reload itself under an open panel
        self.assertRegex(CSS, r"dialog\.who\{")
        self.assertRegex(CSS, r"dialog\.who\[open\]\{display:flex")


@unittest.skipUnless(NODE, "node is not installed")
class PanelAndServerAgree(unittest.TestCase):
    """The panel's requests against the server's own policy code: board/policy.py, loaded on its own (as the tool-call
    hook loads it) with a policy file of its own, so neither the user's policy.json nor another test's board is touched.
    What the page sends is taken, and the description that comes back reads the way the panel shows it."""

    def setUp(self):
        import importlib.util
        import tempfile
        spec = importlib.util.spec_from_file_location("board_policy_for_the_page", ROOT / "board" / "authority" / "policy.py")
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
    """The page is markup only and links its style and code; the open tab reloads when any of the three changes."""

    def test_page_links_style_and_code_and_inlines_neither(self):
        if not LINKS_STATIC:
            self.skipTest("this page still inlines its style and code (index.next.html not swapped in yet)")
        self.assertIn('<link rel="stylesheet" href="/static/board.css">', HTML)
        self.assertNotIn("<style>", HTML)
        self.assertNotIn("<script>", HTML)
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
        self.assertLess(HTML.index('<div class="composer"'), HTML.index("</aside>"))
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
    """The screens: the panel as small cards, one at a time. The orchestrator's card first, then the thread opened from
    the table, then one card per thread that needs the user, newest request first. A card has a short title, at most
    three sentences, two to five buttons with exactly one preselected, and the full answer one tap away. A choice grays
    the card's buttons out and the view moves on to the next card that still needs the user."""
    HELP = "\n".join([const("stripSummary"), func("mdb"), "const SCR_KEEP=30;", const("scrLastMsg"), const("scrLast"), const("scrBody"), const("FIXED_NEED"), const("DESTRUCTIVE"),
                      const("scrSnoozedAway"), const("scrNeeds"), const("scrLine"), "const sameAsk=()=>false, optTargets=()=>[];", const("scrTarget"), const("askedAt"), func("dupOpts"),
                      const("ACTIVE_ST"), const("sinceAnswer"), const("optSent"), const("optKey"), const("optOnWay"), const("optMark"),
                      func("scrOf"), func("scrFeed"), const("scrNext"), const("scrMineSt"), const("scrMine"), const("scrMineHtml"), func("scrHtml"), const("scrStart"), const("scrPosText")])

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
        return f"S={{threads:{json.dumps(th)},messages:{json.dumps(msgs)},permissions:{json.dumps(perms)}}};"

    def feed(self, pin="null"):
        return f"scrFeed(Object.values(S.threads),new Map(),new Map(),undefined,{pin})"

    def test_the_orchestrator_comes_first_then_who_needs_you_newest_request_first(self):
        got = self.ask(self.state() + f"console.log(JSON.stringify({self.feed()}.map(s=>[s.tid,s.kind,s.state,!!s.head])));")
        # running and done threads have no card of their own; a waiting permission does, even while its thread runs
        self.assertEqual(got, [["ORCH", "ask", "open", True], ["T2", "ask", "open", False], ["T3", "perm", "open", False],
                               ["T1", "ask", "open", False]])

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
        self.assertEqual(deck["T6"], ("goal reached", "", [["accept as done", True], ["check quality", False]]))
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
        self.assertEqual(t6[3], [["accept as done", True], ["Re-review PR #79", False]])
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
        self.assertNotIn("T6", deck)                                     # held, not snoozed: no card
        self.assertIn("T7", deck)
        self.assertIn("T8", deck)
        self.assertNotIn("T9", deck)                                     # held (snoozed as well): no card

    def test_a_snoozed_thread_has_no_screen_until_its_snooze_ends(self):
        # 14 Dec (reverses #180): the table lists a snoozed thread under "working", and the deck shows no screen for it
        got = self.ask(self.state() +
            "S.threads.Z1={id:'Z1',title:'snoozed question',status:'need',run:'idle',driver:'board',updated:'2026-01-02T20:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z',needs:'pick one',options:[{label:'go',text:'go on',rec:true}]};"
            "S.threads.Z2={id:'Z2',title:'snoozed and working',status:'need',run:'running',driver:'board',updated:'2026-01-02T21:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z'};"
            "S.permissions.push({id:'p2',thread:'Z3',tool:'Bash',input:{command:'ls'},at:'2026-01-02T22:00:00Z',state:'waiting'});"
            "S.threads.Z3={id:'Z3',title:'snoozed card',status:'working',run:'running',driver:'board',updated:'2026-01-02T22:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z'};"
            f"const f={self.feed()};"
            "console.log(JSON.stringify([tabOf(S.threads.Z1), f.map(s=>s.tid), f.filter(s=>s.zz).map(s=>[s.tid,s.state,s.acts.map(a=>a.label)]),"
            " 0]));")
        tab, order, snoozed_cards, _ = got
        self.assertEqual(tab, "working")                                  # not under "needs you" in the table
        self.assertEqual(order[0], "ORCH")
        for z in ("Z1", "Z2", "Z3"):
            self.assertNotIn(z, order)                                    # snoozed, asking, working, with a permission: none has a screen
        self.assertEqual(snoozed_cards, [])

    def test_a_thread_you_just_snoozed_leaves_the_deck_at_once(self):
        # T298: 5c67f72 keeps a thread that was snoozed elsewhere as a last, marked card; one snoozed here (scrSnoozedAway)
        # is gone, and "wake now" or the end of the snooze brings the rule back
        got = self.ask(self.state() +
            "S.threads.Z1={id:'Z1',title:'snoozed question',status:'need',run:'idle',driver:'board',updated:'2026-01-02T20:00:00Z',"
            "snoozeUntil:'2999-01-01T08:00:00Z',needs:'pick one',options:[{label:'go',text:'go on',rec:true}]};"
            "const before=scrNeeds(S.threads.Z1); scrSnoozedAway.add('Z1'); const away=scrNeeds(S.threads.Z1);"
            "S.threads.Z1.snoozeUntil=''; const woke=scrNeeds(S.threads.Z1); S.threads.Z1.snoozeUntil='2999-01-01T08:00:00Z';"
            "scrSnoozedAway.delete('Z1'); const again=scrNeeds(S.threads.Z1);"
            "console.log(JSON.stringify([before,away,woke,again]));")
        self.assertEqual(got, [False, False, True, False])   # snoozed: no screen; woken: its screen is back

    def test_the_board_stopped_threads_each_get_an_open_card_in_the_orchestrators_deck(self):
        # as the board leaves them: the done check found the goal reached (complete, its own "Accept as done" option);
        # a brake asked the user (ask-user "brake: ...", no options of its own). each: its own open card, its own
        # buttons. a hold (board/holds.py) is no card: it waits for what its reason says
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
                               [["accept as done", "/api/status", "D1"]]]])
        self.assertEqual(b1, [["open", False, "your call",
                               [["continue", "/api/continue", "B1"]]]])
        self.assertEqual(h1, [])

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
            "return [f.filter(s=>!s.head).some(s=>s.tid===k), f.filter(s=>s.head&&s.tid===k).map(s=>[s.tag,s.sub,s.lines[0],s.acts.map(a=>a.label)])[0], tabOf(S.threads[k])]; })));")
        (in1, c1, tab1), (in2, c2, tab2) = got
        self.assertEqual((in1, in2), (False, False))                     # in the deck only as the opened thread
        self.assertEqual(c1, ["orchestrator holds it", "kept for the blind judge",
                              "Nothing is needed from you: the orchestrator lifts the hold.", ["continue here"]])
        self.assertEqual(c2, ["held by you", "you stopped every agent",
                              "Nothing starts it until you write to it or press continue here.", ["continue here"]])
        self.assertEqual((tab1, tab2), ("working", "need"))              # the orchestrator's hold is not under "needs you"

    def test_the_panel_opens_as_the_deck_and_the_orchestrators_row_opens_it(self):
        self.assertIn('let view="screens"', PAGE)
        self.assertIn('if(localStorage.getItem(VIEW_KEY)==="chat") view="chat";', PAGE)
        self.assertIn('if(isOrch(S.threads[sel])&&view!=="screens") setView("screens");', PAGE)

    def test_a_thread_opened_from_the_table_gets_its_card_after_the_orchestrators(self):
        got = self.ask(self.state() + f"const a={self.feed('S.threads.T4')}, b={self.feed('S.threads.T1')}, c={self.feed('S.threads.ORCH')};"
                       "console.log(JSON.stringify([a,b,c].map(f=>f.map(s=>s.tid))));")
        self.assertEqual(got[0], ["ORCH", "T4", "T2", "T3", "T1"])
        self.assertEqual(got[1], ["ORCH", "T2", "T3", "T1"])          # it has its own card already: not twice
        self.assertEqual(got[2], ["ORCH", "T2", "T3", "T1"])

    def test_a_card_is_a_short_title_three_sentences_at_most_and_the_full_answer(self):
        got = self.ask(self.state() + "console.log(JSON.stringify(['T1','T2','T3','T4','T5','ORCH'].map(k=>scrOf(S.threads[k]))));")
        t1, t2, t3, t4, t5, orch = got
        for c in got:
            self.assertLessEqual(len(c["tag"].split()), 3, c["tag"])
            self.assertLessEqual(len(c["lines"]), 3)
        self.assertEqual((t1["tag"], t1["sub"], t1["lines"]), ("your call", "pick one", ["short body"]))   # the summary, not the DONE line
        self.assertEqual((t1["full"], t1["fullHead"]), ("long raw text", "two ways"))   # without its status lines
        self.assertEqual((t2["tag"], t2["sub"], t2["lines"]), ("your next step", "", ["Left: the tests on the server"]))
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
        self.assertIn('<span class="scr-n">${esc(s.tag)}</span>', PAGE)   # where it stands: the small line above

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

    def test_the_orchestrators_card_offers_only_its_own_buttons_and_never_reopens_itself(self):
        # 13 Dec: it used to add "accept <title>" for up to three finished threads its answer named: buttons of completely
        # different threads mixed into one card. A close button the orchestrator offers is its own (it names the threads);
        # the card never offers anything but that and its own options, and no "reopen" of the orchestrator itself
        got = self.ask(self.state() + "S.threads.T2.complete=true; S.threads.ORCH.status='done'; S.threads.ORCH.options=[];"
                       "S.messages.push({id:'mo',thread:'ORCH',state:'answered',at:'2026-01-01T15:00:00Z',answer:'T2 reached its goal; accept it. T4 runs.',summary:'T2 is ready.',title:'ready'});"
                       "const s=scrOf(S.threads.ORCH); console.log(JSON.stringify(s.acts.map(a=>[a.label,a.primary])));")
        self.assertEqual(got, [["open the chat", True]])
        self.assertNotIn("reopen", [a[0] for a in got])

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
        self.assertEqual(got[0], [["accept as done", True], ["Push the fix", False]])
        self.assertEqual(got[1], [["raise it", False], ["keep it", False]])

    def test_a_permission_card_preselects_the_chat_never_allow(self):
        # opening the screens focuses the deck and enter clicks the preselected button: a stray enter must not
        # approve the agent's command
        got = self.ask(self.state() + "const s=scrOf(S.threads.T3); console.log(JSON.stringify([s.kind, s.acts.map(a=>[a.label,!!a.primary]), scrHtml({...s,state:'open'},0,1,'')]));")
        kind, acts, html = got
        self.assertEqual(kind, "perm")
        self.assertEqual(acts, [["allow", False], ["always allow commands", False], ["don't allow", False], ["open the chat", True]])
        self.assertNotIn('data-scr-act="0" title="allow" aria-current', html)
        self.assertIn('class="scr-b primary local" data-scr-act="3"', html)
        self.assertEqual(html.count('aria-current="true"'), 1)

    def test_a_button_sends_what_the_tables_button_sends(self):
        got = self.ask(self.state() + "console.log(JSON.stringify(scrOf(S.threads.T1).acts[0]));")
        self.assertEqual(got, {"label": "a", "title": "do a", "primary": True, "off": False, "path": "/api/send",
                               "body": {"thread": "T1", "text": "do a", "by": "you", "via": "click"}})

    def test_a_card_says_one_sentence_per_line_and_cuts_long_ones(self):
        got = self.ask("console.log(JSON.stringify([scrLine('One. Two.'), scrLine('no stop at all'), scrLine('x '.repeat(200)).length<=180, scrLine('')]));")
        self.assertEqual(got, ["One.", "no stop at all", True, ""])

    def test_a_choice_grays_the_card_out_and_keeps_it_in_place(self):
        got = self.ask(self.state() + "const done=new Map(), seen=new Map();"
                       "const f0=scrFeed(Object.values(S.threads),done,seen), s=f0[1];"
                       "done.set(s.key,{...s,chosen:0});"
                       "S.threads.T2.run='running';"                     # the thread works on the answer
                       "const f1=scrFeed(Object.values(S.threads),done,seen), h=scrHtml(f1[1],1,f1.length,'');"
                       "console.log(JSON.stringify([f1.map(x=>[x.tid,x.state]), h]));")
        feed, html = got
        self.assertEqual(feed, [["ORCH", "open"], ["T2", "answered"], ["T3", "open"], ["T1", "open"]])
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

    def test_open_buttons_are_live_and_a_card_that_moved_on_by_itself_grays_out(self):
        got = self.ask(self.state() + "const seen=new Map(); const f0=scrFeed(Object.values(S.threads),new Map(),seen);"
                       "const open=scrHtml(f0[3],3,4,'');"
                       "S.threads.T1.status='done';"
                       "const f1=scrFeed(Object.values(S.threads),new Map(),seen);"
                       "console.log(JSON.stringify([open, f1.map(x=>[x.tid,x.state]), scrHtml(f1[3],3,4,'')]));")
        open_html, feed, gone_html = got
        self.assertNotIn("disabled", open_html)
        self.assertIn('class="scr-b primary" data-scr-act="0" title="do a" aria-current="true"', open_html)
        self.assertIn('<summary title="full answer: two ways">full answer: two ways</summary>', open_html)
        self.assertEqual(feed[3], ["T1", "gone"])
        self.assertIn("no longer needs you", gone_html)
        self.assertEqual(gone_html.count("disabled"), 2)

    def test_the_full_answer_stays_open_across_redraws(self):
        got = self.ask(self.state() + "const s=scrOf(S.threads.T1); console.log(JSON.stringify([scrHtml({...s,state:'open'},0,1,'','',true),scrHtml({...s,state:'open'},0,1,'','',false)]));")
        self.assertIn('data-full="scr:T1|m:m1" open>', got[0])
        self.assertIn('data-full="scr:T1|m:m1">', got[1])

    def test_the_threads_name_follows_its_number_also_when_the_headline_is_the_same(self):
        # T2 has no summary title: its headline is the thread's own title, and the top line still names it
        got = self.ask(self.state() + "const s=scrOf(S.threads.T2); console.log(JSON.stringify([s.title, scrHtml({...s,state:'open'},0,1,'')]));")
        title, html = got
        self.assertEqual(title, "new question")
        self.assertIn('>T2</button><span class="scr-name" title="new question">new question</span>', html)

    def test_a_redrawn_card_keeps_where_you_were_reading(self):
        # live updates and opening the full answer redraw a card; its text must not jump back to the top
        self.assertIn("scrSetHtml(c,w.html)", PAGE)
        self.assertIn("scrKeepPlace(c)", func("scrSetHtml"))
        self.assertIn('if(c) scrReadAt.set(c,sc.scrollTop); },{passive:true,capture:true});', PAGE)
        got = run(const("scrReadAt") + "\n" + func("scrKeepPlace") +
                  "const sc={scrollTop:0}, c={querySelector:()=>sc}; scrReadAt.set(c,640); scrKeepPlace(c);"
                  "const sc2={scrollTop:0}, c2={querySelector:()=>sc2}; scrKeepPlace(c2);"
                  "console.log(JSON.stringify([sc.scrollTop, sc2.scrollTop]));")
        self.assertEqual(got, [640, 0])

    def test_a_new_request_in_the_same_thread_is_a_new_open_card(self):
        got = self.ask(self.state() + "const done=new Map(), seen=new Map(); let f=scrFeed(Object.values(S.threads),done,seen);"
                       "const s=f.find(x=>x.tid==='T1'); done.set(s.key,{...s,chosen:1});"
                       "S.messages.push({id:'m9',thread:'T1',state:'answered',at:'2026-01-01T16:00:00Z',answeredAt:'2026-01-01T16:05:00Z',answer:'x',summary:'again'});"
                       "S.threads.T1.done='';"
                       "f=scrFeed(Object.values(S.threads),done,seen); console.log(JSON.stringify(f.map(x=>[x.tid,x.state,x.lines[0]||''])));")
        self.assertEqual(got[1], ["T1", "open", "again"])
        self.assertIn(["T1", "answered", "short body"], got)

    def test_the_next_card_skips_the_ones_in_front_then_wraps(self):
        got = self.ask("const F=s=>s.split('').map(c=>({state:c==='a'?'answered':'open',head:c==='h'}));"
                       "console.log(JSON.stringify([scrNext(F('aoao'),1),scrNext(F('oaaa'),2),scrNext(F('aaaa'),1),scrNext(F('oaa'),-1),scrNext([],0),scrNext(F('hhaa'),2),scrNext(F('hoa'),2)]));")
        self.assertEqual(got, [3, 0, -1, 0, -1, -1, 1])

    def test_a_fresh_look_starts_at_the_open_threads_card(self):
        got = self.ask("const F=[{tid:'ORCH',state:'open'},{tid:'T1',state:'answered'},{tid:'T1',state:'open'},{tid:'T2',state:'gone'}];"
                       "console.log(JSON.stringify([scrStart(F,'T1'),scrStart(F,'T2'),scrStart(F,'T9'),scrStart(F,'ORCH')]));")
        self.assertEqual(got, [2, 3, 0, 0])

    def test_past_the_last_card_the_orchestrators_chat_opens(self):
        # 13 Dec: the deck ended on a card "nothing else needs you ... back to the chat"; it drops to the orchestrator
        end = const("scrEndHtml").split("\n  let ")[0]
        got = self.ask(end + "\nconsole.log(JSON.stringify([scrEndHtml(true),scrEndHtml(false),scrEndHtml(true,true)]));")
        self.assertNotIn("button", got[0])
        self.assertIn("orchestrator", got[0])
        self.assertIn("loading", got[1])
        self.assertIn("nothing to swipe yet", got[2])
        for gone in ("nothing else needs you", "back to the chat", "go to the next one", "data-scr-next", "scr-at-end"):
            self.assertNotIn(gone, PAGE + CSS)
        self.assertIn('if(S.threads.ORCH) sel="ORCH"; setView("chat"); render();', PAGE)
        self.assertIn("if(dataAt&&scrList.length&&i>=scrList.length) return scrDrop();", PAGE)       # right, wheel, a choice on the last
        self.assertIn("if(dataAt&&scrList.length&&i>=scrList.length) scrDrop(); else { scrFollow(i); scrAlign(); }", PAGE)   # a swipe past it
        self.assertIn("if(dataAt&&!n){ scrPos(); return; }", PAGE)                  # an empty deck stays and explains

    def test_the_cards_live_in_the_panel_and_swipe_sideways(self):
        panel = HTML.split('<aside class="panel')[1].split("</aside>")[0]
        workspace = HTML.split('<main class="workspace">')[1].split("</main>")[0]
        self.assertIn('id="scr-feed"', panel)                          # in the panel, beside the chat
        self.assertNotIn('id="screens"', workspace)                    # not in place of the table
        self.assertIn('data-scr-step="-1"', panel)
        self.assertNotIn('id="view-switch"', workspace)                 # the top bar has no screens button
        self.assertIn('id="panel-view"', panel)
        self.assertIn("scroll-snap-type:x mandatory", CSS)
        self.assertIn("scroll-snap-align:start;scroll-snap-stop:always", CSS)
        self.assertIn("body.in-screens .conversation,body.in-screens .dock{display:none}", CSS)
        self.assertNotIn("in-screens .panel-foot", CSS)                 # the panel's own text box stays under the cards
        self.assertNotIn("scr-say", PAGE + CSS)                         # no little form per card: one composer for both views
        self.assertNotIn("or write your own", PAGE)
        self.assertIn("scrWritten(tid,text,card)", PAGE)                     # words from it answer the open card of that thread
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
        self.assertIn('id="scr-pos"', panel)
        self.assertIn('feed.addEventListener("wheel"', PAGE)            # the wheel in the panel moves one card
        self.assertIn("body.in-screens #p-sub:not(.said){display:none}", CSS)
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
        self.assertIn('hold&&!busy(t)?`<span class="pill parked">${holdWho(t)}</span>`', PAGE)   # not "needs you"
        self.assertIn(".row-dim b{", CSS)

    def test_the_deck_says_where_you_are(self):
        got = self.ask("console.log(JSON.stringify([scrPosText(0,7),scrPosText(2,7),scrPosText(7,7),scrPosText(0,0),"
                       "scrPosText(12,50,30),scrPosText(0,3,1),scrPosText(1,3,0)]));")
        self.assertEqual(got, ["1 / 7", "3 / 7", "7 / 7", "", "13 / 50 · 30 need you", "1 / 3 · 1 needs you",
                               "2 / 3 · none needs you"])

    def test_the_counter_counts_decisions_and_shows_the_one_click_threads_apart(self):
        # 13 Dec: the footer said "1/48, 47 need you" when 41 of them only waited for "accept as done"
        got = self.ask("console.log(JSON.stringify([scrPosText(0,48,6,41,1),scrPosText(0,48,0,41),scrPosText(0,3,2,0,0)]));")
        self.assertEqual(got, ["1 / 6 · 6 need you · 41 to accept · 1 to merge", "1 / 7 · none needs you · 41 to accept",
                               "1 / 3 · 2 need you"])

    def test_the_place_counts_the_decision_cards_and_the_finished_ones_apart(self):
        # the finished cards lie after the decisions: the total is the decisions, then "finished k / m"
        got = self.ask("console.log(JSON.stringify([scrPosText(5,48,6,41,1),scrPosText(6,48,6,41,1),scrPosText(47,48,6,41,1),"
                       "scrPosText(0,2,0,2),scrPosText(1,2,0,2)]));")
        self.assertEqual(got, ["6 / 6 · 6 need you · 41 to accept · 1 to merge", "finished 1 / 42 · 6 need you · 41 to accept · 1 to merge",
                               "finished 42 / 42 · 6 need you · 41 to accept · 1 to merge", "finished 1 / 2 · none needs you · 2 to accept",
                               "finished 2 / 2 · none needs you · 2 to accept"])

    def test_the_bulk_bar_lists_only_the_threads_the_server_marked_and_the_deck_puts_them_last(self):
        done = ("{id:'%s',title:'t',status:'need',run:'idle',driver:'board',complete:true,left:'nothing',updated:'2026-01-01T1%d:00:00Z',"
                "needs:'the goal looks reached: accept as done'%s}")
        got = self.ask(const("bulkOf") + const("bulkDecisions") + "S={threads:{ORCH:{id:'ORCH',status:'need'},"
            "A:" + done % ("A", 1, ",acceptReady:true") + ",B:" + done % ("B", 2, ",acceptReady:true,snoozeUntil:'2999-01-01T00:00:00Z'")
            + ",C:" + done % ("C", 3, "") + ",D:{id:'D',title:'t',status:'need',run:'idle',driver:'board',updated:'2026-01-01T14:00:00Z',needs:'pick',mergeStep:{repo:'a/b',pr:4}}"
            ",E:{id:'E',title:'q',status:'need',run:'idle',driver:'board',updated:'2026-01-01T15:00:00Z',needs:'pick one',options:[{label:'x',text:'x'}]}"
            ",F:{id:'F',title:'w',status:'need',run:'running',driver:'board',acceptReady:true,updated:'2026-01-01T16:00:00Z'}},messages:[],permissions:[]};"
            "console.log(JSON.stringify([bulkOf('accept').map(t=>t.id),bulkOf('merge').map(t=>t.id),bulkDecisions(),"
            "scrFeed(Object.values(S.threads),new Map(),new Map(),undefined,null).filter(s=>!s.head).map(s=>[s.tid,s.rdy])]));")
        # A: ready; B: snoozed on purpose, F: running (the page's own tab says working): never in the click; C: not marked
        self.assertEqual(got[0], ["A"])
        self.assertEqual(got[1], ["D"])
        self.assertEqual(got[2], 2)                       # C and E need a decision (B is snoozed: no screen)
        self.assertEqual([s[0] for s in got[3] if not s[1]][:2], ["E", "C"])
        self.assertEqual([s for s in got[3] if s[1]], [["D", "merge"], ["A", "accept"]])   # newest first; B is snoozed: no screen


@unittest.skipUnless(NODE, "node is not installed")
class Recipient(unittest.TestCase):
    def test_closed_screen_cards_leave_after_snooze_and_send(self):
        # 13 Dec: browser-checked on a throwaway board: a snoozed or answered card stayed as a gray card
        self.assertIn("a card you answered or snoozed leaves once you look away", PAGE)
        self.assertIn("function scrLeave(tid,soft)", PAGE)
        self.assertIn("if(zh>0) scrLeave(ztid);", PAGE)
        self.assertIn('if(view==="screens"&&fromBox) scrWritten(tid,text,card);', PAGE)   # answered: the card leaves at once

    def test_text_box_is_two_lines_for_orchestrator_and_threads(self):
        # 13 Dec: the orchestrator's box was one line tall while a thread's (longer placeholder) wrapped to two
        self.assertRegex(CSS, r"\.composer\{[^}]*flex:none;min-height:64px")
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
class StatsPage(unittest.TestCase):
    """The stats page (board/statsview.py through GET /api/stats/overview): four lead metrics, each a dated chart with
    numbers on the bars, a unit, a "how this is counted" line and a tooltip per column; filters, a baseline and the
    methodology."""
    SV = "\n".join([const("SV_DIMS"), const("SV_PERIODS"), const("SV_WHY"), const("SV_KINDS"), const("SV_REVIEW"), const("SV_LABELS"),
                    func("svNum"), func("svUsd"), func("svUsdShort"), func("svPct"), func("svFmt"), const("svDay"), const("svDays"), const("svSpan"),
                    func("svTicks"), func("svUrl"), const("svTips"), func("svBars"), func("svDelta"), func("svCard"),
                    func("svOverview"), func("svBaseline"), func("svBreakdown"), const("SV_METHOD"), func("svFilters"),
                    func("svHtml"), func("svBuilding")])
    DAY = 86400
    START = 1797033600          # 2026-12-12 00:00 UTC

    @classmethod
    def data(cls, **over: Any) -> dict[str, Any]:
        def bucket(i: int, fin: int, thr: int, dec: dict[str, int], spend: float) -> dict[str, Any]:
            return {"label": f"{12 + i} Dec", "tip": f"Day {12 + i}", "finished": fin, "threads": thr, "runs": 10 * thr,
                    "decisions": sum(dec.values()), "decisionsBy": dec, "decisionsPerThread": 1.5 if thr else None,
                    "spend": spend, "spendByKind": {"work": spend, "review": 0, "orchestrator": 0, "engine": 0}, "noCost": 1,
                    "reviews": 3, "reviewClasses": {"caught": 1, "mustFixNoFix": 0, "nothing": 2, "other": 0},
                    "answersClicked": 4 - i, "answersTyped": 1 + 2 * i}
        series = [bucket(0, 2, 5, {"engine": 3, "card": 1}, 40.0), bucket(1, 5, 7, {"engine": 6}, 120.5)]
        total = {"threads": 9, "threadsPerDay": 4.5, "finished": 7, "finishedPerDay": 3.5, "decisions": 10, "decisionsPerThread": 1.11,
                 "decisionsBy": {"engine": 9, "card": 1}, "runs": 120, "runsPerThread": 9.3, "spend": 160.5, "spendPerDay": 80.25,
                 "workSpend": 150.0, "spendPerFinished": 21.43, "reviews": 6, "reviewClasses": {"caught": 2, "mustFixNoFix": 0, "nothing": 4, "other": 0},
                 "reviewCost": 3.2, "reviewCostPerCatch": 1.6, "reviewsSignificantShare": 0.33, "reviewsNothingShare": 0.67,
                 "reviewsEstimated": 1, "noCost": 2, "spendByKind": {"work": 150},
                 "answersClicked": 7, "answersTyped": 4, "typedShare": 0.36}
        d = {"building": False, "asOf": 1797100000, "stale": False,
             "query": {"period": "7d", "from": cls.START, "to": cls.START + 2 * cls.DAY, "days": 2, "bucket": "day", "filters": {}, "baseline": "", "by": "model"},
             "totals": total, "previous": dict(total, finishedPerDay=7.0, decisionsPerThread=1.0), "series": series,
             "options": {"engine": [{"value": "claude", "runs": 100}, {"value": "<codex>", "runs": 20}], "model": [], "effort": [], "repo": [], "kind": [], "where": []},
             "breakdown": [{"value": "claude-opus-5-5", "runs": 100, "threads": 8, "workThreads": 8, "spend": 150.0, "spendPerThread": 18.75, "noCost": 1}],
             "baselines": [{"id": "b1", "name": "before <sonnet>", "recorded": "2026-12-13"}], "baseline": None}
        d.update(over)
        return d

    def html(self, data: dict[str, Any] | None = None, q: dict[str, Any] | None = None) -> str:
        q = q or {"period": "7d", "from": "", "to": "", "by": "model", "f": {}, "baseline": ""}
        return run(self.SV + f"\nconsole.log(JSON.stringify(svHtml({json.dumps(data or self.data())},{json.dumps(q)})));")

    def test_four_lead_metrics_each_with_a_chart_a_unit_and_a_method_line(self) -> None:
        h = self.html()
        for title in ("threads finished per day", "your decisions per thread", "cost per finished thread", "review value"):
            self.assertIn(f"<h3>{title}</h3>", h)
        self.assertEqual(h.count('<svg class="sv-svg"'), 5)
        self.assertEqual(h.count("how this is counted"), 5)
        for unit in ("threads finished per day", "decisions that reached you per day", "US dollars per day", "answered reviews per day"):
            self.assertIn(f">{unit}</text>", h)

    def test_the_cleanup_total_shows_under_the_range(self) -> None:
        # board/cleanup.py totals(), sent with the overview (board/web.py)
        h = self.html(self.data(cleanup={"rounds": 3, "folders": 412, "bytes": 1, "freed": "1.3 GB", "boards": 2,
                                         "since": "2026-12-14T01:00:00Z", "last": ""}))
        self.assertIn("412 test folders removed, 1.3 GB freed, 2 test boards stopped</b> since 2026-12-14 01:00", h)
        self.assertIn("nothing to clean up so far", self.html(self.data(cleanup={"rounds": 0})))
        self.assertNotIn("cleanup (hourly", self.html())          # an older board sends none: no line

    def test_bars_carry_dates_and_numbers(self) -> None:
        h = self.html()
        self.assertIn('>12 Dec</text>', h)
        self.assertIn('>13 Dec</text>', h)
        self.assertIn('<text class="sv-val" x=', h)
        self.assertIn(">5</text>", h)                  # the 13th's finished threads, printed over its bar
        self.assertIn(">$121</text>", h)               # its spend (120.5), in dollars
        self.assertIn(">$40</text>", h)

    def test_every_column_has_a_tooltip_with_exact_values(self) -> None:
        out = run(self.SV + f"\nsvHtml({json.dumps(self.data())},{json.dumps({'period': '7d', 'f': {}, 'by': 'model'})});console.log(JSON.stringify(svTips));")
        self.assertEqual(sorted(out), ["ans", "cost", "dec", "fin", "rev"])
        self.assertEqual(len(out["fin"]), 2)
        self.assertIn("finished: <b>5</b> threads", out["fin"][1])
        self.assertIn("Day 13", out["fin"][1])
        self.assertIn("decision engine asked: <b>6</b>", out["dec"][1])
        self.assertIn("total: <b>$120.50</b>", out["cost"][1])
        self.assertIn("1 without a logged cost", out["cost"][1])
        self.assertIn("caught a defect: <b>1</b>", out["rev"][0])
        h = self.html()
        self.assertEqual(h.count('class="sv-hit"'), 10)
        self.assertIn('data-chart="cost" data-tip="1"', h)

    def test_headline_numbers_and_the_change_since_the_period_before(self) -> None:
        h = self.html()
        self.assertIn('<span class="sv-val-big">3.5</span>', h)
        self.assertIn("▼ -50% worse than the equally long period before 7", h)             # finished per day fell from 7 to 3.5
        self.assertIn('<span class="sv-val-big">$21.43</span>', h)
        self.assertIn("work cost <b>$150.00</b> ÷ 7 finished", h)
        self.assertIn('<span class="sv-val-big">$1.60</span>', h)
        self.assertIn("<b>2</b> of 6 reviews caught a defect (33%)", h)
        self.assertIn("1 older reviews are estimates", h)

    def test_how_you_answer_is_shown_with_its_numbers(self) -> None:
        # the share of answers typed instead of clicked (the sign a question was not clear), its counts and a chart
        h = self.html()
        self.assertIn("<h3>how you answer</h3>", h)
        self.assertIn('<span class="sv-val-big">36%</span><span class="sv-unit-big">typed</span>', h)
        self.assertIn("<b>7</b> answers by a click on a button · <b>4</b> typed · 11 in all", h)
        self.assertIn(">your answers per day</text>", h)
        out = run(self.SV + f"\nsvHtml({json.dumps(self.data())},{json.dumps({'period': '7d', 'f': {}, 'by': 'model'})});console.log(JSON.stringify(svTips));")
        self.assertIn("clicked a button: <b>3</b>", out["ans"][1])
        self.assertIn("typed: <b>3</b>", out["ans"][1])

    def test_how_you_answer_says_so_when_nothing_is_recorded(self) -> None:
        t = dict(self.data()["totals"], answersClicked=0, answersTyped=0, typedShare=None)
        h = self.html(self.data(totals=t))
        self.assertIn('<span class="sv-val-big">–</span><span class="sv-unit-big">no answers recorded</span>', h)

    def test_a_baseline_is_named_and_its_numbers_set_beside_the_periods(self) -> None:
        base = {"id": "b1", "name": "before <sonnet>", "from": "2026-12-12T18:00Z", "to": "2026-12-13T05:30Z", "days": 0.48, "byHand": True,
                "note": "written by hand", "filtered": False, "values": {"spendPerDay": 1031, "reviewsNothingShare": 0.8},
                "rows": [{"metric": "spendPerDay", "now": 80.25, "baseline": 1031, "change": -0.92, "verdict": "better"}]}
        h = self.html(self.data(baseline=base), {"period": "7d", "f": {}, "by": "model", "baseline": "b1"})
        self.assertIn("against the baseline “before &lt;sonnet&gt;”", h)
        self.assertIn("baseline window: 2026-12-12 18:00 to 2026-12-13 05:30 UTC, 0.48 days", h)
        self.assertIn("<td>spend per day, all runs</td><td>$80.25</td><td>$1,031</td><td class=\"good\">-92% better</td>", h)
        self.assertIn("baseline $1.0k", h)                                     # the cost chart's reference line
        self.assertIn("baseline “before &lt;sonnet&gt;”: $1,031 per day", h)
        self.assertNotIn("<sonnet>", h)
        self.assertIn("1 of the numbers shown", h)

    def test_filters_for_every_dimension_and_a_chosen_one_stays(self) -> None:
        q = {"period": "7d", "from": "", "to": "", "by": "model", "f": {"engine": ["<codex>"], "repo": ["gone/repo"]}, "baseline": "b1"}
        h = self.html(self.data(query=dict(self.data()["query"], filters={"engine": ["<codex>"]})), q)
        for dim in ("engine", "model", "effort", "repo", "kind", "where"):
            self.assertIn(f'data-sv-f="{dim}"', h)
        self.assertIn('<option value="&lt;codex&gt;" selected>&lt;codex&gt; (20 runs)</option>', h)
        self.assertIn('<option value="gone/repo" selected>gone/repo (0 runs)</option>', h)     # a choice with no runs left stays
        self.assertIn('data-sv-clear', h)
        self.assertIn("matching the filters", h)
        self.assertIn('<option value="b1" selected>before &lt;sonnet&gt; (2026-12-13)</option>', h)
        for p in ("today", "7d", "30d", "custom"):
            self.assertIn(f'data-sv-period="{p}"', h)
        self.assertIn('data-sv-period="7d" aria-pressed="true"', h)

    def test_custom_period_shows_its_dates(self) -> None:
        h = self.html(None, {"period": "custom", "from": "2026-12-01", "to": "2026-12-08", "by": "model", "f": {}, "baseline": ""})
        self.assertIn('data-sv-date="from" value="2026-12-01"', h)
        self.assertIn('data-sv-date="to" value="2026-12-08"', h)

    def test_the_request_names_period_filters_and_baseline(self) -> None:
        got = run(self.SV + "\nconsole.log(JSON.stringify([svUrl({period:'7d',f:{engine:['codex'],model:[]},baseline:'b1',by:'repo'}),"
                  "svUrl({period:'custom',from:'2026-12-01',to:'2026-12-08',f:{},baseline:'',by:'model'})]));")
        self.assertEqual(got[0], "/api/stats/overview?period=7d&engine=codex&baseline=b1&by=repo")
        self.assertEqual(got[1], "/api/stats/overview?period=custom&from=2026-12-01&to=2026-12-08&by=model")

    def test_the_methodology_is_on_the_page(self) -> None:
        h = self.html()
        for text in ("how the numbers are counted", "sum of its per-result deltas", "model_usage_since_last_result",
                     "Running totals are never added together", 'class="uc">API</span> list prices', "Baseline."):
            self.assertIn(text, h)

    def test_breakdown_and_escaping(self) -> None:
        data = self.data(breakdown=[{"value": "<x>", "runs": 3, "threads": 1, "workThreads": 1, "spend": 2.0, "spendPerThread": 2.0, "noCost": 0}])
        h = self.html(data)
        self.assertIn("&lt;x&gt;", h)
        self.assertNotIn("<x>", h)
        self.assertIn('data-sv-pick="&lt;x&gt;"', h)
        self.assertIn("cost per work thread", h)

    def test_no_runs_says_so_and_the_page_still_has_its_filters(self) -> None:
        total = dict(self.data()["totals"], runs=0)
        h = self.html(self.data(totals=total, series=[]), {"period": "7d", "f": {"engine": ["pi"]}, "by": "model", "baseline": ""})
        self.assertIn("no agent runs", h)
        self.assertNotIn('<svg class="sv-svg"', h)
        self.assertIn("data-sv-f=", h)

    def test_building_shows_progress(self) -> None:
        h = run(self.SV + "\nconsole.log(JSON.stringify(svBuilding({phase:'the decision log',step:2,steps:4})));")
        self.assertIn("preparing the numbers", h)
        self.assertIn("reading the decision log · step 2 of 4", h)
        self.assertIn('style="width:25%"', h)

    def test_many_buckets_label_only_some_dates_but_every_bar_has_a_tooltip(self) -> None:
        bs = [{"label": f"{i} Nov", "tip": f"d{i}", "finished": i % 5, "threads": 3, "runs": 1, "decisions": 0, "decisionsBy": {},
               "spend": 1.0, "spendByKind": {}, "reviews": 0, "reviewClasses": {}} for i in range(1, 31)]
        h = self.html(self.data(series=bs))
        self.assertEqual(h.count('data-chart="fin"'), 30)
        self.assertLess(h.count(">1 Nov</text>"), 6)          # once per chart (five), never once per bar
        self.assertLess(h.count(">2 Nov</text>"), h.count(">1 Nov</text>") + 1)

    def test_the_span_is_said_in_whole_days_and_the_cost_unit_per_finished_thread(self) -> None:
        q = {"period": "7d", "from": "", "to": "", "by": "model", "f": {}, "baseline": ""}
        d = self.data()
        d["query"] = dict(d["query"], days=6.8)
        h = self.html(d, q)
        self.assertIn("7 days up to now, one bar per day", h)
        self.assertIn("finished in 7 days", h)
        self.assertNotIn("6.8 days", h)
        self.assertIn('<span class="sv-unit-big">per finished thread</span>', h)
        d["query"] = dict(d["query"], period="custom", days=1.0)
        h = self.html(d, dict(q, period="custom", **{"from": "2026-12-12", "to": "2026-12-12"}))
        self.assertIn("1 day, one bar per day", h)
        self.assertNotIn("1 days", h)
        d["query"] = dict(d["query"], period="today", days=0.8, bucket="hour")
        h = self.html(d, dict(q, period="today"))
        self.assertIn("today so far, one bar per hour", h)
        self.assertIn("finished today so far", h)
        self.assertIn("than yesterday up to this time", h)
        self.assertNotIn("yesterday so far", h)

    def test_probe_spend_is_a_segment_of_the_cost_bars_and_in_its_tooltip(self) -> None:
        d = self.data()
        d["series"][1]["spendByKind"] = {"work": 100.5, "review": 5.0, "orchestrator": 0, "engine": 0, "probe": 15.0}
        d["series"][1]["spend"] = 120.5
        out = run(self.SV + f"\nconst h=svHtml({json.dumps(d)},{json.dumps({'period': '7d', 'f': {}, 'by': 'model'})});"
                  "console.log(JSON.stringify({h, tip:svTips.cost[1]}));")
        self.assertIn("probes: <b>$15.00</b>", out["tip"])
        self.assertIn("total: <b>$120.50</b>", out["tip"])
        self.assertIn('fill="#8f6f9e"', out["h"])                             # the probe segment is drawn
        self.assertIn("</i>probes</span>", out["h"])                          # and named in the legend
        self.assertIn(">$121</text>", out["h"])                               # the printed total is the sum of the segments

    def test_on_a_phone_the_charts_scroll_sideways_and_a_tap_shows_the_tooltip(self) -> None:
        self.assertIn('<div class="sv-chart"><svg class="sv-svg"', self.html())
        self.assertRegex(CSS, r"\.sv-chart\{overflow-x:auto\}")
        self.assertRegex(CSS, r"\.sv-svg\{[^}]*min-width:560px")
        self.assertIn('s.addEventListener("click",svHover)', PAGE)             # a tap has no mousemove

    def test_save_as_baseline_records_the_shown_period_and_selects_it(self) -> None:
        body = "\n".join([self.SV, afunc("svRecord"),
                          "const sent=[]; let reloads=0, alerts=[]; let answer='week on Sonnet';",
                          "const prompt=()=>answer, alert=m=>alerts.push(m), dashLoad=()=>{ reloads++; };",
                          "const post=async(u,b)=>{ sent.push([u,b]); if(b.name==='bad') throw new Error('no'); return {id:'2026-12-14-week-on-sonnet'}; };",
                          "const fetch=async()=>({json:async()=>({query:{from:1797033600,to:1797206400}})});",
                          "const dashQ={period:'7d',from:'',to:'',by:'model',f:{engine:['claude']},baseline:''};",
                          "(async()=>{ await svRecord(); const first=[sent.slice(), dashQ.baseline, reloads];",
                          "  answer=''; await svRecord(); const cancelled=[sent.length, reloads];",
                          "  answer='bad'; await svRecord(); console.log(JSON.stringify({first,cancelled,failed:[sent.length,alerts,reloads,dashQ.baseline]})); })();"])
        got = run(body)
        self.assertEqual(got["first"], [[["/api/stats/baseline", {"name": "week on Sonnet", "from": "1797033600", "to": "1797206400"}]],
                                        "2026-12-14-week-on-sonnet", 1])
        self.assertEqual(got["cancelled"], [1, 1])                       # no name: nothing recorded, nothing reloaded
        self.assertEqual(got["failed"][0], 2)
        self.assertIn("couldn't record the baseline: no", got["failed"][1][0])
        self.assertEqual(got["failed"][3], "2026-12-14-week-on-sonnet")     # a failed record keeps the baseline that was chosen

    def test_page_has_the_button_and_the_view(self) -> None:
        self.assertIn('id="dash-open" aria-pressed="false" title="stats: threads finished, your decisions', HTML)
        self.assertIn('<section class="dash" id="dash" hidden aria-label="stats">', HTML)
        self.assertIn("body.in-dash .table-container", CSS)
        self.assertIn('body.in-dash .tab[aria-selected="true"]{color:var(--muted);background:none', CSS)
        show = PAGE[PAGE.index("function dashShow("):PAGE.index("dashLoad(); } }", PAGE.index("function dashShow("))]
        self.assertIn('scrollIntoView({block:"start"})', show)       # opened from far down the table, it starts at its top

    def test_the_first_view_waits_for_the_numbers_and_polls_while_they_are_built(self) -> None:
        load = PAGE[PAGE.index("async function dashLoad("):PAGE.index("async function svRecord(")]
        self.assertIn("if(j.building){ box.innerHTML=svBuilding(j); await svSleep(500); continue; }", load)
        self.assertIn("if(j.stale&&refresh<3)", load)            # numbers that changed since the last build: shown, then refreshed

    def test_the_stats_stay_open_when_the_page_reloads_itself(self) -> None:
        # the page reloads itself when the board's files change; the open stats, their period and filters come back
        mem = "const store={}; const sessionStorage={setItem:(k,v)=>{store[k]=v;},getItem:k=>store[k]??null};"
        body = "\n".join([mem, const("DASH_KEY"), func("dashKeep"), func("dashKept"),
                          "let dashOn=true; const dashQ={period:'30d',by:'repo',f:{engine:['codex']},baseline:'b1'}; dashKeep();",
                          "const a=dashKept(); store[DASH_KEY]='{broken'; const b=dashKept();",
                          "console.log(JSON.stringify([a,b]));"])
        self.assertEqual(run(body), [{"on": True, "q": {"period": "30d", "by": "repo", "f": {"engine": ["codex"]}, "baseline": "b1"}}, None])
        boot = PAGE[PAGE.index('const kept=dashKept();'):PAGE.index("dashShow(true); }")]
        self.assertIn("if(kept&&kept.on)", boot)
        self.assertIn("dashKeep();", PAGE[PAGE.index("function dashShow("):PAGE.index("function dashShow(") + 600])


@unittest.skipUnless(NODE, "node is not installed")
class UpdateRow(unittest.TestCase):
    """The orchestrator's row says why an update is held or waiting (board/selfupdate.py, GET /api/update)."""

    def line(self, upd, tid="ORCH"):
        return run("const lastUpd=" + json.dumps(upd) + ";" + func("updLine")
                   + f"console.log(JSON.stringify(isOrch({{id:{json.dumps(tid)}}})?updLine():''));")

    HELD = types.MappingProxyType({"running": "abc1234", "state": "held", "why": "main's checks are red on the new commit", "target": "def5678",
            "enabled": True, "behind": 3, "authority": ["grants.py", "web.py"]})

    def test_a_held_update_shows_its_reason_the_distance_and_the_authority_wait(self) -> None:
        html = self.line(dict(self.HELD))
        for part in ("update held", "running abc1234", "main is 3 commits ahead", "(to def5678)",
                     "checks are red on the new commit",
                     "changes grants.py, web.py", "automatic restarts wait for a quiet page and board"):
            self.assertIn(part, html)

    def test_a_normal_waiting_update_has_no_authority_text(self) -> None:
        html = self.line(dict(self.HELD, state="ready", behind=1, authority=[], why="main moved a moment ago"))
        self.assertIn("update waiting", html)
        self.assertIn("1 commit ahead", html)
        self.assertNotIn("at most", html)

    def test_waiting_and_failed_updates_are_shown_and_the_two_distances_apart(self):
        waiting = self.line(dict(self.HELD, state="waiting", why="main's checks are still running", authority=[],
                                 mainAhead=4, behind=2))
        self.assertIn("update waiting", waiting)
        self.assertIn("main is 4 commits ahead; this update takes 2 commits", waiting)
        self.assertIn("update failed", self.line(dict(self.HELD, state="failed", authority=[])))

    def test_no_line_when_current_off_or_unknown(self) -> None:
        for upd in (None, dict(self.HELD, state="current"), dict(self.HELD, enabled=False), dict(self.HELD, state="off")):
            self.assertEqual(self.line(upd), "")

    def test_the_line_is_on_the_orchestrators_row_only_and_the_page_loads_it(self) -> None:
        self.assertEqual(self.line(dict(self.HELD), tid="T1"), "")
        self.assertIn('${isOrch(t)?updLine():""}', PAGE)
        self.assertIn("lastUpd=u;", PAGE)


if __name__ == "__main__":
    unittest.main()


class ReplyFromNeedsYou(unittest.TestCase):
    """A reply to a thread in "needs you" sends it to work on its own: the panel goes back to the orchestrator. A
    message to a thread that is working keeps the panel on it."""
    def setUp(self):
        if not NODE:
            self.skipTest("node is not installed")

    def after_send(self, status, fail=False, view="chat"):
        body = "\n".join([
            "const el={value:'',dataset:{},textContent:'',placeholder:'',classList:{add(){},remove(){}},focus(){}};",
            "const $=()=>el; let sel='T1', connected=true, scrPin=null; const pendingAtt={};",
            "const render=()=>{}, renderPanel=()=>{}, renderTray=()=>{}, status=()=>{}, scrWritten=()=>{}, scrUnwritten=()=>{}, scrRender=()=>{}, scrLeave=()=>{};",
            f"const view='{view}';",
            "const setTimeout=()=>{};",
            "const outSend=()=>" + ("Promise.reject(new Error('no'));" if fail else "Promise.resolve({});"),
            f"S.threads={{ORCH:{{id:'ORCH'}},T1:{{id:'T1',status:'{status}',run:'idle'}}}};",
            const("scrSnoozedAway"), const("scrNeeds"), func("send"),
            "(async()=>{ send('hi'); for(let i=0;i<6;i++) await null; console.log(JSON.stringify(sel)); })();",
        ])
        return run(body)

    def test_needs_you_goes_back_to_the_orchestrator(self):
        self.assertEqual(self.after_send("need"), "ORCH")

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
    HELPERS = "\n".join([const("idOrder"), const("batchMembers"), const("batchOf"), const("grouped"),
                         func("batchProgress"), func("batchLine"), const("batchFold"), const("folded"), func("foldBatch"),
                         func("groupRows"), func("batchHead")])

    def go(self, threads, expr, batches=None):
        S = {"threads": {t["id"]: t for t in threads}, "messages": [], "permissions": [],
             "batches": batches if batches is not None else {"b1": {"id": "b1", "topic": "azure phase 2"}}}
        return run(f"S={json.dumps(S)};\n{self.HELPERS}\nconsole.log(JSON.stringify({expr}));")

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
        self.assertEqual(["ORCH", "#b1", "T9", "P1", "T10", "T11", "T12", "T13", "T05"], rows)

    def test_header_names_the_topic_and_the_whole_batchs_progress(self):
        self.assertEqual("1 of 5 done · 1 to accept · 1 working · 1 needs you · 1 waiting to start",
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
