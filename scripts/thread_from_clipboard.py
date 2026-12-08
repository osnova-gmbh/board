"""Send the text on the clipboard to the board's orchestrator as "make a thread from this".

Used by the Herdr right-click item "Create thread from selection": Herdr copies the
terminal selection, then runs:  python -I scripts\thread_from_clipboard.py <terminal> <folder>
Prints one short line for Herdr to show.
"""
import json
import subprocess
import sys
import urllib.request

terminal = sys.argv[1] if len(sys.argv) > 1 else "?"
folder = sys.argv[2] if len(sys.argv) > 2 else ""

clip = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                      capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
if not clip:
    print("nothing selected: select some text first")
    sys.exit(1)

text = f"make a thread from this: {clip}\n\n(from herdr terminal {terminal}" + (f" in {folder}" if folder else "") + ")"
req = urllib.request.Request("http://127.0.0.1:7820/api/send", method="POST",
                             data=json.dumps({"thread": "ORCH", "text": text}).encode(),
                             headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:7820"})
try:
    with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310 -- a fixed http://127.0.0.1 address
        out = json.loads(r.read() or b"{}")
    preview = " ".join(clip.split())[:70]
    print(("sent to the orchestrator" + (" (queued)" if out.get("queued") else "")) + ": \"" + preview + ("…" if len(clip) > 70 else "") + "\"")
except urllib.error.HTTPError as e:
    print("board said: " + json.loads(e.read() or b"{}").get("error", str(e.code)))
    sys.exit(1)
except Exception:
    print("the board isn't running: start board-local\\start-board.cmd")
    sys.exit(1)
