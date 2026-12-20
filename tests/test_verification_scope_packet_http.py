"""Characterize retained reports through Board's real late-summary gate, disk and HTTP.

This is an investigation regression, not a scope exemption or a model decision.
The server has no agent/maintenance watchers; no provider can be started. Operational
continuation dispatch is covered separately in test_status_and_routing.py.
"""
import http.cookiejar
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
PACKET = ROOT / "tests/fixtures/verification_scope"
BOOT = r'''
import json, pathlib, subprocess, sys
sys.path.insert(0, sys.argv[1])
from board import app, config, ownbranches, reviewgate, status, store, summaries, textrules, web
repo = pathlib.Path(sys.argv[2])
repo.mkdir()
def git(*args: str) -> str:
    return subprocess.run(["git", *config.GIT_SAFE, "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.strip()
git("init", "-b", "main")
(repo / "runtime.py").write_text("COUNT = 1\n")
git("add", ".")
git("-c", "user.name=Board Test", "-c", "user.email=test@example.invalid", "commit", "-m", "baseline")
base = git("rev-parse", "HEAD")
git("update-ref", "refs/remotes/origin/main", base)
clean = reviewgate.diff_of(str(repo), base)
assert clean["paths"] == []
# A different thread's real operational commit must not become T670's ownership.
ownbranches.record("T900", "git switch -c fix/t900-runtime")
git("switch", "-c", "fix/t900-runtime")
(repo / "runtime.py").write_text("COUNT = 2\n")
git("add", ".")
git("-c", "user.name=Board Test", "-c", "user.email=test@example.invalid", "commit", "-m", "runtime change")
changed = reviewgate.diff_of(str(repo), base)
assert changed["paths"] == ["runtime.py"]
assert ownbranches.of("T900") == {"fix/t900-runtime"}
assert not ownbranches.of("T670")
assert ownbranches.claimed_elsewhere("T670", "fix/t900-runtime")
results = {}
for tid, t in list(store.state["threads"].items()):
    msg = next(m for m in store.state["messages"] if m["thread"] == tid)
    answer, note = msg["answer"], textrules.note_of(msg)
    results[tid] = {"gap": textrules.verification_gap(answer, note),
                    "unfinished": textrules.not_finished(answer, note),
                    "closing_blocker": textrules.lines_say_open(answer),
                    "first_task": status.first_task(tid)}
    # Exercise withdrawal of a previously supplied complete proposal. at_start
    # also covers a running thread without launching an external agent process.
    summaries.uncomplete_if_open(msg, at_start=True)
store.save_and_push()
store.flush()
(config.DATA / "observed.json").write_text(json.dumps({"reports": results,
    "clean_paths": clean["paths"], "changed_paths": changed["paths"],
    "audit_owns": sorted(ownbranches.of("T670")),
    "runtime_owns": sorted(ownbranches.of("T900"))}))
server = app.Server(("127.0.0.1", config.PORT), web.H)
server.serve_forever()
'''


def test_retained_reports_and_conservative_guards_over_real_board_http(tmp_path: Path) -> None:
    closing = "\nDONE: checks recorded\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    audit = (PACKET / "T670-report.md").read_text(encoding="utf-8")
    cases = {
        "T670": (audit, "", True),
        "T584": ((PACKET / "T584-report.md").read_text(encoding="utf-8"), "", True),
        "T667": ((PACKET / "T667-report.md").read_text(encoding="utf-8"), "", False),
        "T900": ("Research: operational change delivered. Live verification was skipped." + closing, "", False),
        "T901": ("The new tests only use FakeRequest and stubbed handlers." + closing, "", False),
        "T902": ("The end-to-end trial is outside scope; T999 will run it." + closing, "", False),
        "T903": ("Live runtime check passed." + closing, "Live runtime check was not performed.", False),
        "T904": ("Live runtime check passed." + closing, "> Live verification was skipped.", False),
        "T905": (audit.replace("LEFT: nothing", "LEFT: Required live verification is not done"), "", False),
        "T907": ("I never ran the live queue trial." + closing, "", False),
        "T908": ("I tested exclusively with mocks." + closing, "", False),
        "T909": ("I only tested with mocks." + closing, "", False),
        "T910": ("I did not test this live." + closing, "", False),
        "T911": ("Real tests passed." + closing, "I used mocks only.", False),
        "T912": ("I did not only test with mocks. Live HTTP passed." + closing, "", True),
        "T906": (audit.replace("GOAL REACHED: yes", "GOAL REACHED: no"), "", False),
    }
    # T903/T904 are synthetic ambiguous/stale notes, not supplied packet fields.
    # They characterize the conservative current rule; no historical exemption
    # is inferred from a clean closing line or a successful-looking answer.
    tasks = {
        "T670": (PACKET / "T670-task.md").read_text(encoding="utf-8"),
        "T584": "Do ONLY PLAN Workstream B Slice 3. Shared-file changes go to final integration rather than conflicting "
                "with another slice's ownership. Build via core CI, normal PR and green merge/main watch; "
                "final local verifier tests actual emulator/live flows.",
        "T667": "Fix cloud branch ownership and enforce live verification. Real Behavioral Tests & Live Verification.",
    }
    repo = tmp_path / "disposable-repo"
    state: dict[str, Any] = {"threads": {}, "messages": [], "permissions": []}
    for tid, (answer, note, expected) in cases.items():
        state["threads"][tid] = dict(id=tid, title=tid, status="need", complete=True,
                                     run="idle" if expected or tid == "T667" else "running",
                                     cwd=str(repo), driver="board", needs="", options=[])
        state["messages"].append(dict(id="report-" + tid, thread=tid, state="answered",
                                      text=tasks.get(tid, "Implement a runtime change and run live verification."),
                                      answer=answer, summary=note))
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 7820
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_DATA=str(tmp_path), BOARD_PORT=str(port), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_NO_BROWSER="1", BOARD_SETTINGS=str(tmp_path / "absent-settings.json"),
               BOARD_AUTHORITY=str(ROOT / "authority.example.md"), BOARD_POLICY="strict")
    log = tmp_path / "server.log"
    with log.open("w", encoding="utf-8") as output, subprocess.Popen(
        [sys.executable, "-I", "-c", BOOT, str(ROOT), str(repo)], cwd=ROOT, env=env, stdout=output, stderr=output,
    ) as proc:
        try:
            base = f"http://127.0.0.1:{port}"
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            deadline = time.monotonic() + 60
            while True:
                assert proc.poll() is None, log.read_text(encoding="utf-8")
                try:
                    with opener.open(base + "/login", timeout=1) as response:
                        assert response.status == 200
                    break
                except OSError:
                    assert time.monotonic() < deadline, log.read_text(encoding="utf-8")
                    time.sleep(0.05)
            with opener.open(base + "/api/state", timeout=5) as response:
                live = json.load(response)
            observed = json.loads((tmp_path / "observed.json").read_text(encoding="utf-8"))
            for tid, (_answer, _note, expected) in cases.items():
                thread = live["threads"][tid]
                assert bool(thread.get("complete")) is expected, (tid, thread, observed["reports"][tid])
                assert thread["status"] != "done", tid  # acceptance stays the user's
                assert not thread.get("autoAccepted"), tid
                assert bool(observed["reports"][tid]["unfinished"]) is not expected, tid
            assert observed["clean_paths"] == []
            assert observed["changed_paths"] == ["runtime.py"]
            assert observed["audit_owns"] == []
            assert observed["runtime_owns"] == ["fix/t900-runtime"]
            assert "Board-side runtime access" in observed["reports"]["T667"]["closing_blocker"]
            assert (tmp_path / "board.db").is_file()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
    assert "Traceback" not in log.read_text(encoding="utf-8")
    # Independently reopen persisted state after the HTTP server has stopped.
    # A fresh process avoids the in-memory store and other suites' module patches.
    readback = subprocess.run(
        [sys.executable, "-I", "-c",
         "import json, pathlib, sys; sys.path.insert(0, sys.argv[1]); "
         "from board.db import SqliteBoardStore; "
         "print(json.dumps(SqliteBoardStore(pathlib.Path(sys.argv[2])).read_state()))",
         str(ROOT), str(tmp_path / "board.db")],
        cwd=ROOT, env=env, check=True, capture_output=True, text=True,
    )
    persisted = json.loads(readback.stdout)
    assert isinstance(persisted, dict)
    for tid, (answer, _note, expected) in cases.items():
        thread = persisted["threads"][tid]
        assert bool(thread.get("complete")) is expected, (tid, thread)
        assert thread["status"] != "done", tid
        assert not thread.get("autoAccepted"), tid
        report = next(m for m in persisted["messages"] if m["id"] == "report-" + tid)
        assert report["answer"] == answer, tid
        assert report["text"] == tasks.get(tid, "Implement a runtime change and run live verification."), tid
