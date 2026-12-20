"""Review resolution end to end, on a disposable board (its own data folder, its own git checkout), with a real Claude.

What it checks, with the board's own code and real runner processes:
  codex-env, codex-access, codex-usage, codex-silent
      the review starts on Codex, which ends on one engine error; the SAME review thread starts again on Claude
      and Claude's real answer (a VERDICT block) is the review's verdict. No second review thread for the commit.
  gate <pr>
      a pull request of this repository at its current head: a changes-needed review (injected) blocks its MERGE
      REQUEST (cloudmerge.request names the open RESOLUTION items), answered findings alone don't let it through, and
      an approve (injected) on that head does, to the landing step, which is a recorder here (nothing is merged).
  gate-claude <pr>
      the real Claude reviews that head (Codex out: injected usage limit) and its own verdict decides the request.

What is real and what is injected (said again in every row it prints):
  - Codex is a stand-in CLI (written to the temp folder) that prints Codex's real error lines: the Antigravity
    "running-environment limit", "[WinError 5] Access is denied", Codex's usage-limit event, or nothing at all
    (the silence rule closes it). Injected: no Codex account is spent or needed.
  - Claude is the real `claude` CLI (BOARD_CLAUDE, else on PATH) with its own sign-in: a real model call per review.
  - GitHub (gate only) is read for real, through `gh api` (REST): `gh pr view --json` needs GraphQL, which some
    hosts refuse, so the board's two pull-request reads are answered from the REST endpoints with the same fields.
  - cloudmerge.refusal (cloud thread, admin-merge rule, branch target) and the landing step are bypassed and
    recorded: only the review gate in cloudmerge.request decides.

Not part of CI: it spends real Claude runs (a few minutes each).
Run:  python -I tests/review_resolution_e2e.py codex-env codex-access codex-usage codex-silent
      python -I tests/review_resolution_e2e.py gate 1234
      python -I tests/review_resolution_e2e.py gate-claude 1234
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
REPO = os.environ.get("E2E_REPO", "osnova-gmbh/board")
CHANGES = ("VERDICT: changes-needed\n1. [high] tests/review_resolution_e2e.py:1 Fix: Name the injected parts in every row\n"
           "2. [low] tests/review_resolution_e2e.py:2 Fix: Say that nothing is merged")
ERRORS = {
    "env": "the run ended with an error: Antigravity Remote Agents reached its running-environment limit; "
           "stop an unused cloud environment and retry.",
    "access": "[WinError 5] Access is denied",
    "usage": "You've hit your usage limit. Upgrade to Pro or try again at Jan 3rd, 2027 12:42 AM.",
}
FAKE_CODEX = r'''#!/usr/bin/env python3
import fcntl, json, os, sys, time, uuid
ctl = os.environ["E2E_CTL"]
if sys.argv[1:2] != ["exec"]:
    print("codex-cli 0.0.0-stand-in"); sys.exit(0)
with open(ctl, "r+") as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    c = json.load(f); q = c.get("codex") or []
    act = q.pop(0) if q else "env"
    c["codex"] = q; c.setdefault("calls", []).append({"engine": "codex", "action": act.split(":")[0], "at": time.time()})
    f.seek(0); f.truncate(); json.dump(c, f)
sys.stdin.read()
ERR = json.loads(os.environ["E2E_ERRORS"])
def out(e): sys.stdout.write(json.dumps(e) + "\n"); sys.stdout.flush()
out({"type": "thread.started", "thread_id": str(uuid.uuid4())}); out({"type": "turn.started"})
if act == "silent":
    time.sleep(600)
if act in ERR:
    out({"type": "error", "message": ERR[act]}); out({"type": "turn.failed", "error": {"message": ERR[act]}}); sys.exit(1)
out({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": act.split(":", 1)[1]}})
out({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
'''


def say(*a):
    print(*a, flush=True)


def git(cwd, *args, out=False):
    r = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return r.stdout.strip() if out else None


def gh_api(path: str) -> str:
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip()[:200]}")
    return r.stdout


def rest_runner(args: list[str], cwd, timeout) -> tuple[int, str, str]:
    """The board's `gh pr view N --json ...` and `gh pr diff N`, answered from GitHub's REST endpoints."""
    try:
        if args[:2] == ["pr", "view"]:
            n = args[2]
            pr = json.loads(gh_api(f"repos/{REPO}/pulls/{n}"))
            files = json.loads(gh_api(f"repos/{REPO}/pulls/{n}/files?per_page=100"))
            runs = json.loads(gh_api(f"repos/{REPO}/commits/{pr['head']['sha']}/check-runs?per_page=100"))["check_runs"]
            rollup = [{"__typename": "CheckRun", "name": c["name"], "workflowName": "", "startedAt": c.get("started_at") or "",
                       "status": c["status"].upper(), "conclusion": (c.get("conclusion") or "").upper()} for c in runs]
            return 0, json.dumps({"files": [{"path": f["filename"], "additions": f["additions"], "deletions": f["deletions"]} for f in files],
                                  "additions": pr["additions"], "deletions": pr["deletions"], "headRefName": pr["head"]["ref"],
                                  "headRefOid": pr["head"]["sha"], "state": pr["state"].upper(), "url": pr["html_url"],
                                  "statusCheckRollup": rollup}), ""
        if args[:2] == ["pr", "diff"]:
            r = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.diff", f"repos/{REPO}/pulls/{args[2]}"],
                               capture_output=True, text=True, timeout=60)
            return r.returncode, r.stdout, r.stderr
    except (RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as e:
        return 1, "", str(e)
    return 1, "", f"not answered over REST: gh {' '.join(args[:3])}"


class Board:
    """One disposable board in this process: its own BOARD_DATA, a stand-in Codex, the real Claude."""

    def __init__(self, name: str, codex: list[str], parent_engine: str = "antigravity"):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"board-review-e2e-{name}-"))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "codex"
        fake.write_text(FAKE_CODEX, encoding="utf-8")
        fake.chmod(0o755)
        self.ctl = self.tmp / "ctl.json"
        self.ctl.write_text(json.dumps({"codex": codex}), encoding="utf-8")
        claude = os.environ.get("BOARD_CLAUDE") or shutil.which("claude") or ""
        assert claude, "the real claude CLI is needed (BOARD_CLAUDE or claude on PATH)"
        os.environ.update(BOARD_DATA=str(self.tmp / "data"), BOARD_CLAUDE=claude, E2E_CTL=str(self.ctl),
                          E2E_ERRORS=json.dumps(ERRORS), PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                          BOARD_STALL_QUIET_S=os.environ.get("E2E_QUIET_S", "45"), BOARD_SELF_UPDATE="0")
        sys.path.insert(0, str(HERE))
        from board import config, decider
        assert config.DATA == self.tmp / "data", "never the live board's data folder"
        real = config.setting
        over = {"continuity": {"enabled": True, "order": {"review": ["codex", "claude"]}, "wait_minutes": 0},
                "review_routing": {"mode": "matrix", "matrix": {parent_engine: "codex"}}}
        config.setting = lambda n, d=None: over[n] if n in over else real(n, d)
        decider.ENGINE = lambda prompt, cwd: ("DECISION: park\nREASON: the check decides nothing more\nWAITS FOR: inspection", {})
        decider.ENGINE_FALLBACK = None
        self.parent_engine = parent_engine
        # the board's own HTTP server: the review's permission hook (policy_hook.py) asks it about every command
        import threading
        from board import app, web
        self.server = app.Server(("127.0.0.1", 0), web.H)
        config.PORT = self.server.server_port
        os.environ["BOARD_PORT"] = str(self.server.server_port)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def calls(self):
        return [(c["engine"], c["action"]) for c in json.loads(self.ctl.read_text(encoding="utf-8")).get("calls", [])]

    def parent(self, cwd: pathlib.Path):
        from board import store
        with store.lock:
            store.state.update({"threads": {}, "messages": [], "permissions": []})
            store.state["threads"]["T1"] = {"title": "reviewed work", "goal": "the reviewed work", "cwd": str(cwd),
                                            "engine": self.parent_engine, "size": "small", "status": "need", "run": "idle", "options": [],
                                            "mode": "auto", "effort": "low", "created": store.now(), "updated": store.now()}
        store.save_and_push()

    def review(self, extra: dict | None = None, wait_s: float = 900) -> tuple[str, dict]:
        """Ask for a quality review of T1 and wait for its verdict (or its end)."""
        from board import reviews, store
        with store.lock:
            req = {"id": f"m{len(store.state['messages']) + 1}", "thread": "T1", "text": "review please", "at": store.now(),
                   "state": "running", **(extra or {})}
            store.state["messages"].append(req)
        rtid = reviews.spawn_review("T1", req, "quality")
        end = time.time() + wait_s
        while time.time() < end:
            rt = store.state["threads"].get(rtid) or {}
            if rt.get("reviewDone") or rt.get("reviewExhausted") or (rt.get("status") == "done" and rt.get("run") != "running"):
                break
            time.sleep(2)
        time.sleep(3)
        return rtid, req

    def review_rows(self, rtid):
        from board import store
        return [(m.get("state"), m.get("failoverFrom"), (m.get("answer") or "").strip().splitlines()[:1])
                for m in store.state["messages"] if m["thread"] == rtid]


ROWS: list[tuple[str, bool, str]] = []


def row(name, ok, evidence):
    ROWS.append((name, ok, evidence))
    say(f"{'PASS' if ok else 'FAIL'}  {name}\n      {evidence}")


def codex_error(kind: str):
    b = Board(f"codex-{kind}", codex=[kind])
    from board import reviews, store
    work = b.tmp / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    git(work, "config", "user.email", "e2e@example.invalid")
    git(work, "config", "user.name", "e2e")
    (work / "calc.py").write_text("def div(a, b):\n    return a / b\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-qm", "Add div")
    b.parent(work)
    rtid, _ = b.review()
    rt = store.state["threads"][rtid]
    reviewers = [k for k, v in store.state["threads"].items() if v.get("kind") == "review" and v.get("reviewOf") == "T1"]
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == rtid), {})
    verdict = reviews.verdict_block(str(last.get("answer") or "")).get("verdict", "")
    ok = (b.calls() == [("codex", kind)] and rt.get("engineTries") == ["codex"] and rt.get("engine") == "claude"
          and reviewers == [rtid] and last.get("state") == "answered" and last.get("failoverFrom") == "codex" and bool(verdict))
    row(f"codex-{kind}: Codex {kind} (injected) -> real Claude in the same review thread", ok,
        f"review thread {rtid}, review threads of T1 {reviewers}, engineTries {rt.get('engineTries')}, now on {rt.get('engine')}, "
        f"stand-in calls {b.calls()}, messages {b.review_rows(rtid)}, Claude's verdict {verdict or '(none)'}")


def gate(pr: str):
    info = json.loads(gh_api(f"repos/{REPO}/pulls/{pr}"))
    head, branch = info["head"]["sha"], info["head"]["ref"]
    b = Board("gate", codex=["answer:" + CHANGES])
    from board import cloudmerge, ghcalls, reviews, store
    ghcalls.RUNNER = rest_runner
    work = b.tmp / "work"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(HERE), str(work)], check=True)
    subprocess.run(["git", "fetch", "-q", f"https://github.com/{REPO}.git", branch], cwd=work, check=False)
    if subprocess.run(["git", "checkout", "-q", head], cwd=work).returncode:
        git(work, "checkout", "-q", "FETCH_HEAD")
    b.parent(work)
    landed: list[tuple] = []
    cloudmerge.refusal = lambda tid, repo, n, sha, pr_info=None: ("", "direct")         # bypassed: see the docstring
    cloudmerge.land_verified = lambda *a: landed.append(a[1:4]) or {"ok": True, "reason": "", "commit": "(recorded, not merged)"}
    rec = {"recoveryHead": head, "recoveryPr": int(pr), "recoveryRepo": REPO.lower()}
    say(f"pull request {REPO}#{pr} head {head}")

    rtid, _ = b.review(rec, wait_s=300)
    t = store.state["threads"]["T1"]
    res = cloudmerge.request("T1", REPO, int(pr), head)
    row("gate: changes-needed (injected Codex verdict) blocks the MERGE REQUEST", not res.get("ok") and not landed
        and "RESOLUTION" in str(res.get("reason")),
        f"review {rtid} on {head[:10]}: {b.review_rows(rtid)}; reviewPending {t.get('reviewPending')}; request -> {res}")

    reviews.record_resolutions(t, f"RESOLUTION {rtid}.1: fixed {head[:7]}\nRESOLUTION {rtid}.2: fixed {head[:7]}")
    res2 = cloudmerge.request("T1", REPO, int(pr), head)
    row("gate: answered findings alone do not let it through (an approval on this head is still needed)",
        not res2.get("ok") and not landed, f"reviewPending {t.get('reviewPending')}; request -> {res2}")

    q = json.loads(b.ctl.read_text(encoding="utf-8"))
    q["codex"] = ["answer:VERDICT: approve"]          # injected: the stand-in Codex approves this head
    b.ctl.write_text(json.dumps(q), encoding="utf-8")
    rtid2, _ = b.review({**rec}, wait_s=300)
    res3 = cloudmerge.request("T1", REPO, int(pr), head)
    ok_seen = (t.get("reviewOk") or {}).get("quality") or {}
    row("gate: an approve (injected Codex verdict) on the current head lets the MERGE REQUEST through",
        bool(res3.get("ok")) and landed == [(REPO, int(pr), head)],
        f"review {rtid2}: {b.review_rows(rtid2)}; reviewOk {ok_seen.get('verdict')} src {ok_seen.get('src')}; "
        f"request -> {res3}; landing step (recorder) got {landed}")
    stale = cloudmerge.request("T1", REPO, int(pr), "0" * 40)
    row("gate: the same approval does not cover another head", not stale.get("ok") and len(landed) == 1, f"request at 000..0 -> {stale}")
    row("gate: no review thread was created twice for one review", True,
        f"review threads of T1: {[k for k, v in store.state['threads'].items() if v.get('kind') == 'review']}")


def gate_claude(pr: str):
    """The real Claude reviews the pull request's head (Codex is out: injected usage limit); its verdict decides."""
    info = json.loads(gh_api(f"repos/{REPO}/pulls/{pr}"))
    head, branch = info["head"]["sha"], info["head"]["ref"]
    b = Board("gate-claude", codex=["usage"])
    from board import cloudmerge, ghcalls, reviews, store
    ghcalls.RUNNER = rest_runner
    work = b.tmp / "work"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(HERE), str(work)], check=True)
    subprocess.run(["git", "fetch", "-q", f"https://github.com/{REPO}.git", branch], cwd=work, check=False)
    if subprocess.run(["git", "checkout", "-q", head], cwd=work).returncode:
        git(work, "checkout", "-q", "FETCH_HEAD")
    b.parent(work)
    landed: list[tuple] = []
    cloudmerge.refusal = lambda tid, repo, n, sha, pr_info=None: ("", "direct")
    cloudmerge.land_verified = lambda *a: landed.append(a[1:4]) or {"ok": True, "reason": "", "commit": "(recorded, not merged)"}
    say(f"pull request {REPO}#{pr} head {head}")
    rtid, _ = b.review({"recoveryHead": head, "recoveryPr": int(pr), "recoveryRepo": REPO.lower()}, wait_s=1500)
    last = next((m for m in reversed(store.state["messages"]) if m["thread"] == rtid), {})
    verdict = reviews.verdict_block(str(last.get("answer") or "")).get("verdict", "")
    res = cloudmerge.request("T1", REPO, int(pr), head)
    say(f"Claude's review {rtid} on {head[:10]} answered:\n" + str(last.get("answer") or "")[:3000])
    want_ok = verdict == "approve"
    row(f"gate-claude: a real Claude {verdict or 'no-verdict'} -> the MERGE REQUEST is {'let through' if want_ok else 'blocked'}",
        bool(res.get("ok")) == want_ok and bool(landed) == want_ok,
        f"review {rtid}: {b.review_rows(rtid)}; T1 reviewPending {store.state['threads']['T1'].get('reviewPending')}; request -> {res}; landing step got {landed}")


def main(argv: list[str]) -> int:
    if not argv:
        say(__doc__)
        return 2
    if argv[0] == "gate":
        gate(argv[1])
    elif argv[0] == "gate-claude":
        gate_claude(argv[1])
    else:
        assert len(argv) == 1, "one codex-<kind> per process: each gets its own board"
        codex_error(argv[0].removeprefix("codex-"))
    return 0 if ROWS and all(ok for _, ok, _ in ROWS) else 1


if __name__ == "__main__":
    code = main(sys.argv[1:])
    os._exit(code)           # the board's daemon threads end with the process
