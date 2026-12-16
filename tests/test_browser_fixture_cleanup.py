"""Renderer shutdown owns its subprocess tree, not just the parent process."""
import contextlib
import json
import os
from pathlib import Path
import signal
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_fixture


def test_renderer_stops_profile_writing_children(tmp_path):
    heartbeat = tmp_path / "heartbeat"
    ready = tmp_path / "ready"
    child = tmp_path / "child.py"
    child.write_text('''
import os, pathlib, signal, sys, time
if os.name != "nt":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
heartbeat, ready = map(pathlib.Path, sys.argv[1:])
ready.write_text("ready")
while True:
    heartbeat.write_text("active")
    time.sleep(.005)
''', encoding="utf-8")
    parent = tmp_path / "parent.py"
    parent.write_text('''
import json, pathlib, subprocess, sys, time, urllib.request
child, heartbeat, ready, profile, url = sys.argv[1:6]
proc = subprocess.Popen([sys.executable, child, heartbeat, ready])
deadline = time.monotonic() + 10
while not pathlib.Path(heartbeat).exists():
    if proc.poll() is not None or time.monotonic() > deadline:
        raise RuntimeError("child did not start")
    time.sleep(.01)
request = urllib.request.Request(url.rsplit("/", 1)[0] + "/result",
                                 data=json.dumps({"child": proc.pid}).encode())
urllib.request.urlopen(request, timeout=5).close()
# Exit after reporting. The owned child remains alive until fixture teardown.
''', encoding="utf-8")
    page = tmp_path / "page.html"
    page.write_text("<title>fixture</title>", encoding="utf-8")
    result = browser_fixture._render_once(page, [sys.executable, str(parent), str(child), str(heartbeat), str(ready),
                                                 f"--user-data-dir={tmp_path / 'profile'}"])
    pid = json.loads(result.stdout)["child"]
    try:
        heartbeat.unlink(missing_ok=True)
        time.sleep(.2)
        assert not heartbeat.exists(), "renderer left a child writing its profile after shutdown"
    finally:
        if heartbeat.exists():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
