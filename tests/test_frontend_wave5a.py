"""Wave 5A regressions using the actual page helpers and a network-free DOM."""
import json
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE / "tests")]
import test_index_ui as ui

from board import payload


@unittest.skipUnless(ui.NODE, "node is not installed")
class Frontend(unittest.TestCase):
    def test_batch_snapshot_delta_and_removal(self):
        state = {"threads": {k: {"id": k, "batch": "b"} for k in ("T1", "T2")},
                 "batches": {"b": {"topic": "First"}}}
        feed = payload.Feed()
        feed.update(state)
        pushes = [json.loads(feed.full())]
        self.assertEqual(pushes[0]["batches"], payload.page_state(state)["batches"])
        self.assertEqual(feed.update(state), "")
        state["batches"]["b"]["topic"] = "Second"
        pushes.append(json.loads(feed.update(state)))
        pushes.append({"permissions": {"set": []}})
        state["batches"].clear()
        pushes.append(json.loads(feed.update(state)))
        got = ui.run(ui.func("applyPush") + f"const updates={json.dumps(pushes)};" + """
            console.log(JSON.stringify(updates.map(d=>{ S=applyPush(S,d); return S.batches.b?.topic; })));
        """)
        self.assertEqual(got, ["First", "Second", "Second", None])

    def test_flat_default_with_batch_metadata(self):
        html = ui.page_run("""
            threads=[{...t,id:"T2",batch:"b"},t,{...t,id:"T3",batch:"b"}];
            S.threads=Object.fromEntries(threads.map(x=>[x.id,x]));
            S.batches={b:{topic:"First"}};
            renderTable0();
            console.log(JSON.stringify($("rows").innerHTML));
        """)
        self.assertEqual(re.findall(r'<tr data-t="([^"]+)"', html), ["T2", "T1", "T3"])
        self.assertNotIn("batch-head", html)
        self.assertNotIn("in-batch", html)

    def test_inline_code_never_splices_markup_into_attributes(self):
        for fn in ("inl", "md"):
            html = ui.run(f'console.log(JSON.stringify({fn}("[site](https://a.org/x`y`) https://b.org/`<tag>`")));')
            self.assertEqual(html, '<a href="https://a.org/x`y`" target="_blank" rel="noopener noreferrer">site</a> '
                             '<a href="https://b.org/" target="_blank" rel="noopener noreferrer">https://b.org/</a>'
                             '<code class="ic">&lt;tag&gt;</code>')

    def test_reconnect_drops_held_events_and_stale_history(self):
        got = ui.page_run("""
            const old=es; old.close=noop; dataAt=1; pressed=true;
            old.onmessage({data:'{"batches":{"old":{}}}'});
            fetched.T1={messages:[]}; olderAutoTried.add("T1");
            loadingOlder.set("T1",{});
            connect();
            old.onmessage({data:'{"batches":{"late":{}}}'});
            const held=heldEvs.length;
            pressed=false; es.onmessage({data:'{"full":true}'});
            console.log(JSON.stringify([held,Object.keys(fetched),olderAutoTried.size,loadingOlder.size]));
        """)
        self.assertEqual(got, [0, [], 0, 0])

    def test_clear_invalidates_inflight_load_only_after_success(self):
        got = ui.page_run("""
            renderPanel=renderTray=scrRender=noop;
            fetched.T1={messages:[]}; fetched.T2={messages:[]}; olderAutoTried.add("T1");
            let finish; fetchWithin=()=>new Promise(resolve=>finish=resolve);
            const pending=loadOlder("T1");
            post=async()=>{ throw Error("offline"); };
            await clearHistory("T1").catch(noop);
            const kept=!!fetched.T1;
            post=async()=>({}); await clearHistory("T1");
            finish({ok:true,json:async()=>({messages:[{id:"old"}]})}); await pending;
            console.log(JSON.stringify([kept,Object.keys(fetched),olderAutoTried.size]));
        """)
        self.assertEqual(got, [True, ["T2"], 0])

    def test_lazy_done_target_and_card(self):
        got = ui.page_run("""
            t.status="done"; t.olderCount=1; view="screens"; scrPin=t.id;
            const fate=qFate({thread:"ORCH",id:"m"},[{text:"Send T1 the result"}],false);
            const calls=[]; loadOlder=id=>calls.push(id);
            scrLast("T1"); scrLast("T1");
            fetched.T1={messages:[{thread:"T1",answer:"done"}]};
            console.log(JSON.stringify([fate,calls,scrLast("T1").answer]));
        """)
        self.assertEqual(got, ["answered in T1", ["T1"], "done"])

    def test_preview_lifetime(self):
        got = ui.page_run("""
            const revoked=[]; URL.revokeObjectURL=url=>revoked.push(url);
            URL.createObjectURL=file=>file.name;
            renderPanel=renderTray=scrRender=status=noop;
            fetchWithin=async()=>({ok:true,json:async()=>({path:"a"})});
            const upload=name=>uploadFiles([{name,type:"image/png"}]);
            await upload("removed");
            const list=pendingAtt.T1;
            list[0].remove();
            await upload("queued"); connected=false; await send("a",true);
            connected=true; post=async()=>({});
            await upload("sent"); await send("b",true);
            await upload("cleared"); await clearHistory("T1");
            fetchWithin=async()=>{throw Error("failed")};
            await upload("failed");
            console.log(JSON.stringify([revoked,list.length]));
        """)
        self.assertEqual(got, [["removed", "queued", "sent", "cleared", "failed"], 0])


class Contrast(unittest.TestCase):
    def test_small_text(self):
        # This legacy static contract checks the light palette. Live browser tests
        # check both themes using computed styles, including foreground/background order.
        root = re.search(r":root\{([^}]+)\}", ui.CSS).group(1)
        colors = dict(re.findall(r"--([a-z-]+):#([0-9a-f]{6})", root))

        def luminance(name):
            channels = [v / 255 for v in bytes.fromhex(colors[name])]
            r, g, b = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
            return .2126 * r + .7152 * g + .0722 * b

        for fg in ("muted", "head"):
            for bg in ("paper", "table", "btn"):
                ratio = (luminance(bg) + .05) / (luminance(fg) + .05)
                self.assertGreaterEqual(ratio, 4.5, (fg, bg))


if __name__ == "__main__":
    unittest.main()
