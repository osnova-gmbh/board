"""The panel's header at a phone's width (360-420 px): nothing lies on anything else, the connection dot included.

14 Dec: in the screens, on a phone, the detach key sat on top of the green connection dot beside the 'board' title.
The keys are one group now; where the title and the keys do not fit on a line, the group drops under the title.
The real header markup and the page's stylesheet run in Chrome or Edge, each width in an iframe of that width.
Run:  python -I tests\\test_header_phone.py
"""
import html
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import CSS, HTML
from test_open_questions import BROWSER, NO_SANDBOX

BRAND = re.search(r'<div class="brand">.*?</button></span></div>', HTML, re.S)
WIDTHS = [360, 375, 390, 412, 420]

PAGE = """<!doctype html><html><head><meta charset="utf-8"></head><body></body><script>
const css=%s, brand=%s, widths=%s, out={};
let left=widths.length;
for(const w of widths){
  const f=document.createElement("iframe"); f.style.cssText="width:"+w+"px;height:400px;border:0"; document.body.appendChild(f);
  f.srcdoc='<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><style>'+css+'</style></head>'
    +'<body class="in-screens"><div class="frame"><aside class="panel">'+brand+'</aside></div></body></html>';
  f.onload=()=>{ setTimeout(()=>{
    const d=f.contentDocument, R=e=>{ const r=e.getBoundingClientRect(); return {x:r.left,y:r.top,r:r.right,b:r.bottom,w:r.width,h:r.height}; };
    const brandEl=d.querySelector(".brand"), items=[d.querySelector(".brand strong"), d.getElementById("live"),
      ...[...d.querySelectorAll(".keys .key")].filter(k=>getComputedStyle(k).display!=="none")];
    out[w]={brand:R(brandEl), win:f.contentWindow.innerWidth, items:items.map(e=>({id:e.id||e.tagName.toLowerCase(),...R(e)}))};
    if(!--left) document.title=JSON.stringify(out);
  },300); };
}
</script></html>"""


def overlap(a, b):
    return min(a["r"], b["r"]) - max(a["x"], b["x"]) > 0.5 and min(a["b"], b["b"]) - max(a["y"], b["y"]) > 0.5


@unittest.skipUnless(BROWSER and BRAND, "needs Chrome or Edge")
class HeaderAtPhoneWidth(unittest.TestCase):
    def test_nothing_overlaps(self):
        with tempfile.TemporaryDirectory(prefix="board-header-") as d:
            page = pathlib.Path(d) / "h.html"
            page.write_text(PAGE % (json.dumps(CSS), json.dumps(BRAND.group(0)), json.dumps(WIDTHS)), encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--window-size=900,2400",
                                "--virtual-time-budget=8000", "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=90)
        if os.name != "nt" and "<html" not in r.stdout:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        self.assertTrue(m, r.stdout[-500:] + r.stderr[-500:])
        got = json.loads(html.unescape(m.group(1)))
        for w in WIDTHS:
            g = got[str(w)]
            self.assertEqual(g["win"], w, g)
            items = g["items"]
            self.assertGreaterEqual(len(items), 7, g)    # the title, the dot and the six keys
            self.assertIn("detach-key", [i["id"] for i in items])
            for i, a in enumerate(items):
                self.assertLessEqual(a["r"], g["brand"]["r"] + 0.5, f"{a['id']} sticks out of the header at {w}px")
                self.assertGreaterEqual(a["x"], g["brand"]["x"] - 0.5, f"{a['id']} sticks out at {w}px")
                for b in items[i + 1:]:
                    self.assertFalse(overlap(a, b), f"{a['id']} lies on {b['id']} at {w}px: {a} {b}")


if __name__ == "__main__":
    unittest.main()
