"""The orchestrator's screens are its chat history, at phone and desktop panel widths."""
from __future__ import annotations

import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import page_replay


PROBE = r"""
setTimeout(async()=>{ try{
  document.querySelector('tr[data-t="ORCH"]').click();
  await new Promise(r=>setTimeout(r,500));
  const cards=[...$('scr-feed').children].filter(e=>!e.classList.contains('end'));
  const out={view, width:window.innerWidth, count:cards.length,
    text:cards.map(e=>e.innerText), labels:cards.map(e=>e.querySelector('.who')?.textContent||''),
    messages:cards.map(e=>e.querySelector('.message')?.outerHTML||''), errors:window.replayErrors||[]};
  out.buttons=[...$('scr-feed').querySelectorAll('[data-i],[data-oi]')].map(b=>b.textContent);
  if(typeof chatMessages==='function'){ const c=document.createElement('div');
    c.innerHTML=chatMessages(S.threads.ORCH,threadMsgs('ORCH')).html.join('');
    out.chatLabels=[...c.querySelectorAll('.message>.who, .message>details>summary>.who')].map(e=>e.textContent); }
  const first=cards[0];
  if(first){ const f=$('scr-feed'), r=first.getBoundingClientRect(), b=f.getBoundingClientRect();
    out.fit=[r.left-b.left,r.right-b.right];
    scrGo(cards.length-1,false); out.last=scrIndex();
    const sc=cards[cards.length-1].querySelector('.scr-scroll');
    if(sc){ sc.scrollTop=100; out.scroll=sc.scrollTop; }
  }
  out.empty=$('screens').innerText;
  parent.document.title='H'+JSON.stringify(out);
}catch(e){ parent.document.title='E'+e.stack; } },3000);
"""


def replay(state: dict, width: int, source: str = "", archived: tuple = ()) -> dict:
    """Run the actual page with local state and read-only responses, without a board server."""
    previous = page_replay.PROBE
    page_replay.PROBE = PROBE + "\n// %d\n"
    try:
        # page_html imports the payload builder; its data folder belongs to this replay and is removed here.
        with tempfile.TemporaryDirectory(prefix="board-orch-page-") as data:
            with patch.object(page_replay, "tempfile", SimpleNamespace(mkdtemp=lambda **_: data)):
                markup = page_replay.page_html(state)
    finally:
        page_replay.PROBE = previous
    # The actual page initially receives the compact payload, then fetches older chat messages.
    replies = {"messages": [m for m in state.get("messages", []) if m.get("thread") == "ORCH"],
               "permissions": [p for p in state.get("permissions", []) if p.get("thread") == "ORCH"]}
    markup = markup.replace('window.fetch=()=>Promise.resolve(new Response("{}",',
                            'window.fetch=u=>Promise.resolve(new Response(String(u).startsWith("/api/messages?")?'
                            + json.dumps(json.dumps(replies).replace("</", "<\\/"))
                            + ':String(u).startsWith("/api/history?")?'
                            + json.dumps(json.dumps({"items": archived}).replace("</", "<\\/")) + ':"{}",')
    if source:
        current = (page_replay.ROOT / "static/board.js").read_text(encoding="utf-8")
        markup = markup.replace(current[:current.rstrip().rfind("})();")].replace("</script>", "<\\/script>"),
                                source[:source.rstrip().rfind("})();")].replace("</script>", "<\\/script>"))
    markup = markup.replace('<script>\nwindow.__STATE__=', '<script>window.replayErrors=[];window.onerror=m=>{replayErrors.push(m);parent.document.title="E"+m;};\nwindow.__STATE__=')
    with tempfile.TemporaryDirectory(prefix="board-orch-history-") as folder:
        page = Path(folder) / "page.html"
        page.write_text(markup, encoding="utf-8")
        frame = page_replay.viewport(folder, page, width, 844)
        result = subprocess.run([page_replay.BROWSER, "--headless=new", "--disable-gpu", "--no-first-run",
                                 *page_replay.NO_SANDBOX, "--allow-file-access-from-files",
                                 f"--user-data-dir={Path(folder) / 'profile'}", "--virtual-time-budget=10000",
                                 "--window-size=1440,900", "--dump-dom", frame.as_uri()],
                                capture_output=True, text=True, encoding="utf-8", timeout=180)
    title = re.search(r"<title>(.*?)</title>", result.stdout, re.S)
    value = html.unescape(title.group(1)) if title else ""
    if os.name != "nt" and not value.startswith("H"):
        raise unittest.SkipTest("headless browser does not draw frames here")
    if not value.startswith("H"):
        raise AssertionError(value or result.stderr[-1000:])
    return json.loads(value[1:])


def fixture() -> dict:
    """More than both the payload window and the former 25-answer cutoff; no answer for needs."""
    messages = [{"id": f"m{i}", "thread": "ORCH", "state": "answered", "text": f"request {i}",
                 "at": f"2026-12-13T{i // 60:02}:{i % 60:02}:00Z", "answer": f"answer {i}",
                 "answeredAt": f"2026-12-13T{i // 60:02}:{i % 60:02}:30Z", "title": f"result {i}",
                 "summary": f"summary {i}", "options": []} for i in range(31)]
    messages[0]["text"] += "\n\n" + "a long paragraph to scroll\n\n" * 150
    messages[-1].update(from_agent=True)
    messages[1].update(by_orch=True, orch_kind="events", decider="orchestrator")
    messages[2].update(by_orch=True, orch_kind="review-fix")
    messages[3].update(review="quality")
    messages[4]["options"] = [{"label": "older choice", "text": "Take this older choice"}]
    messages.append({"id": "deleted", "thread": "ORCH", "state": "deleted", "text": "removed"})
    return {"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "driver": "board",
                                  "status": "need", "needs": "Write in this chat: continue", "options": []}},
            "messages": messages, "permissions": []}


@unittest.skipUnless(page_replay.BROWSER, "needs Chrome or Edge")
class OrchestratorHistory(unittest.TestCase):
    def test_full_chat_history_newest_first_and_scrollable(self) -> None:
        for width in (390, 1440):
            with self.subTest(width=width):
                got = replay(fixture(), width)
                self.assertEqual(got["errors"], [])
                self.assertEqual(got["view"], "screens")
                self.assertEqual(got["width"], width)
                self.assertEqual(got["count"], 62)
                self.assertIn("summary 30", got["text"][0])
                self.assertIn("request 30", got["text"][1])
                self.assertEqual(got["labels"][0].replace("copy", "").strip(), "orchestrator")
                self.assertEqual(got["labels"][1].replace("copy", "").strip(), "agent")
                self.assertIn("request 0", got["text"][-1])
                self.assertIn("older choice", got["buttons"])
                self.assertIn("independent reviewer", " ".join(got["labels"]))
                self.assertIn("board", " ".join(got["labels"]))
                self.assertEqual(sorted(got["labels"]), sorted(got["chatLabels"]))
                self.assertEqual(got["last"], 61)
                self.assertGreater(got["scroll"], 0)
                self.assertTrue(all(abs(x) <= 1 for x in got["fit"]), got["fit"])
                self.assertRegex(got["messages"][0], r'title="\d{2}:\d{2}"')
                self.assertNotRegex(got["text"][0], r"\d{2}:\d{2}")

    def test_archived_conversation_is_in_the_same_deck(self) -> None:
        state = fixture()
        state["threads"]["ORCH"]["ccid"] = "test-history"
        archived = ({"role": "user", "at": "2026-12-12T01:00:00Z", "text": "archived request"},
                    {"role": "assistant", "at": "2026-12-12T01:00:30Z", "text": "archived reply"})
        got = replay(state, 390, archived=archived)
        self.assertEqual(got["count"], 64)
        self.assertIn("archived request", got["text"][-1])
        self.assertIn("archived reply", got["text"][-2])
        self.assertEqual(got["labels"][-2:], ["agent", "you"])

    def test_empty_deck_has_words(self) -> None:
        state = fixture()
        state["messages"] = []
        for width in (390, 1440):
            with self.subTest(width=width):
                got = replay(state, width)
                self.assertEqual(got["view"], "screens")
                self.assertIn("nothing to swipe yet", got["empty"])


if __name__ == "__main__":
    unittest.main()
