# ruff: noqa
"""Shared helpers: real isolated Board server + Playwright with video. No mocks, no product edits."""
import json, os, socket, subprocess, sys, time
from contextlib import contextmanager
from pathlib import Path
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
from scale_state_500 import build  # noqa: E402
OUT = Path(os.getenv("T943_OUT", ROOT / "docs/verification/t943/artifacts")); OUT.mkdir(parents=True, exist_ok=True)
CHROMIUM = os.getenv("BOARD_CHROMIUM") or "/opt/pw-browsers/chromium"

def exe():
    p = Path(CHROMIUM)
    if p.is_dir():
        c = sorted(Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome"))
        return str(c[0]) if c else None
    return str(p)

@contextmanager
def server(data, overrides=None, settings=None):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    assert port != 7820
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_NO_BROWSER="1", BOARD_PAGE_FROM_DISK="1", BOARD_POLICY=str(data / "policy.json"))
    env.update(overrides or {})
    (data / "settings.json").write_text(json.dumps({"ci_watch": False, **(settings or {})}))
    (data / "policy.json").write_text(json.dumps({"preset": "strict"}))
    log = data / "stderr.log"
    with log.open("wb") as err, subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stderr=err) as proc:
        try:
            end = time.monotonic() + 20
            while proc.poll() is None and time.monotonic() < end:
                try:
                    socket.create_connection(("127.0.0.1", port), 0.2).close(); break
                except OSError: time.sleep(0.05)
            else: raise AssertionError(log.read_text())
            yield f"http://127.0.0.1:{port}", log, proc
        finally:
            proc.terminate(); proc.wait(timeout=8)

def seed(data, long_n=65):
    """547-thread real fixture reduced to five varied thread types + ORCH + one 65-message done thread."""
    build(data)
    p = data / "state.json"; st = json.loads(p.read_text())
    ids = ("T509", "T541", "T512", "T508", "ORCH", "T1")
    st["threads"] = {k: st["threads"][k] for k in ids}; st["permissions"] = []
    st["messages"] = [m for m in st["messages"] if m["thread"] in ids and m["thread"] != "T1"]
    next(m for m in reversed(st["messages"]) if m["thread"] == "T541")["answeredAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    st["threads"]["T512"]["hold"] = {"by": "user", "why": "Waiting for review", "stop": True}
    st["threads"]["T508"]["snoozeUntil"] = "2999-01-01T00:00:00Z"
    for i in range(long_n):
        st["messages"].append(dict(id=f"long{i:02}", thread="T1", state="answered", at=f"2026-01-01T12:{i//60:02}:{i%60:02}Z",
            text=f"Question {i}", title=f"Result {i}", subtitle="Export checked", summary="Totals match",
            answer=f"Answer {i} " + "Detailed report. " * 250))
    p.write_text(json.dumps(st))
    return ids
