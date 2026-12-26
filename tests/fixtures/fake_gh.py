"""A real `gh` executable for tests: the external GitHub service as a process.

It answers from the JSON state file named by FAKE_GH_STATE, appends every call's argv to the JSONL file named by
FAKE_GH_LOG, and can hold a `pr view` until a release file appears (state["hold"] = {"entered": path, "release": path}).
Production code runs it through its ordinary subprocess path, so argument quoting, exit codes and timeouts are real.
"""
import json
import os
import sys
import time

args = sys.argv[1:]
with open(os.environ["FAKE_GH_STATE"], encoding="utf-8") as handle:
    state = json.load(handle)


def log(entry):
    """One whole line per call, the processes taking turns: a plain append is a seek and a write on Windows, so two
    calls at once lose or tear each other's lines."""
    path = os.environ["FAKE_GH_LOG"]
    lock = path + ".lock"
    end = time.time() + 20
    while time.time() < end:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if time.time() - os.stat(lock).st_mtime > 10:     # left by a process that died holding it
                    os.unlink(lock)
                    continue
            except OSError:
                pass
            time.sleep(0.005)
        except OSError:
            time.sleep(0.005)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0))
        try:
            os.write(fd, (json.dumps(entry) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    finally:
        try:
            os.unlink(lock)
        except OSError:
            pass


def reply(data):
    print(json.dumps(data))
    raise SystemExit(0)


log(args)
for canned in state.get("responses") or []:   # tests may script any call: the first substring match of the argv wins
    if canned["match"] in " ".join(args):
        reply(canned["data"])
if args[:2] == ["pr", "view"]:
    hold = state.get("hold")
    if hold:
        open(hold["entered"], "w").close()
        deadline = time.monotonic() + 5
        while not os.path.exists(hold["release"]):
            if time.monotonic() > deadline:
                print("GitHub response was never released", file=sys.stderr)
                raise SystemExit(3)
            time.sleep(0.02)
    reply(state["pr"])
if args[:2] == ["pr", "merge"]:
    if state.get("remote_error"):
        print(state["remote_error"])
        raise SystemExit(1)
    print("merged")
    raise SystemExit(0)
if args[:2] == ["pr", "comment"] and state.get("comment_error"):
    print(state["comment_error"])
    raise SystemExit(1)
if args[:2] == ["pr", "comment"] and state.get("comment_lag_url"):   # GitHub took it but does not show it yet
    print(state["comment_lag_url"])
    raise SystemExit(0)
if args[:2] == ["pr", "comment"]:
    comments = state["pr"].setdefault("comments", [])
    number = state["comment_seq"] = int(state.get("comment_seq", len(comments))) + 1   # ids count posts, not what is listed
    url = f"https://github.com/osnova-gmbh/board/pull/{args[2]}#issuecomment-{number}"
    comments.append({"id": f"IC_{number}", "url": url, "author": {"login": "owner"}, "body": args[-1],
                     "createdAt": "2026-01-03T00:00:00Z"})
    with open(os.environ["FAKE_GH_STATE"], "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    print(url)
    raise SystemExit(0)
if args[:2] == ["api", "-i"] and args[2].startswith("repos/osnova-gmbh/board/pulls/"):
    pr = state["pr"]
    print("HTTP/2 200 OK")
    print()
    reply({"state": pr["state"].lower(), "merged": pr["state"] == "MERGED", "head": {"sha": pr["headRefOid"]}})
if args[:2] == ["api", "-i"] and args[2].startswith(f"repos/osnova-gmbh/board/commits/{state['pr']['headRefOid']}/"):
    print("HTTP/2 200 OK")
    print()
    if "/check-runs?" in args[2]:
        reply({"check_runs": state["pr"]["statusCheckRollup"]})
    if "/status?" in args[2]:
        reply({"statuses": []})
if args[:2] == ["api", "-i"] and len(args) > 2 and args[2] == "repos/osnova-gmbh/board":
    # `gh api -i`: the HTTP status line and headers, a blank line, then the body (no ETag: nothing is cached).
    # Written as bytes, as gh writes them: print() on Windows would turn each \r\n into \r\r\n, which the board's
    # universal-newline read sees as a blank line right after the status line (22 Dec 2026: the sweep found the
    # repository's data unreadable on Windows only).
    sys.stdout.buffer.write(("HTTP/2.0 200 OK\r\ncontent-type: application/json\r\n\r\n"
                             + json.dumps({"default_branch": state["default"]}) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    raise SystemExit(0)
if args[:2] == ["api", "rate_limit"]:
    quota = {"limit": 5000, "remaining": 4999, "reset": 4102444800}
    reply({"resources": {"core": quota, "graphql": quota}})
if args[:2] == ["api", "user"]:
    reply({"login": "test-user"})
if args[:2] == ["api", "repos/osnova-gmbh/board"]:
    reply({"default_branch": state["default"]})
if args[:2] == ["api", "repos/osnova-gmbh/board/branches/main"]:
    if state.get("branch_sleep"):                      # a read that outlasts the caller's deadline: a real timeout
        time.sleep(float(state["branch_sleep"]))
    failures = state.get("branch_failures") or []   # one stderr text per failing read, consumed in order; "" = bad JSON
    if failures:
        state["branch_failures"] = failures[1:]
        with open(os.environ["FAKE_GH_STATE"], "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        if failures[0] == "malformed":
            print("[]")
            raise SystemExit(0)
        print(failures[0], file=sys.stderr)
        raise SystemExit(1)
    reply({} if state["protection"] is None else {"protected": state["protection"]})
if args and args[0] == "api" and len(args) > 1 and "/compare/" in args[1]:
    reply({"behind_by": state["behind_by"]})
if args and args[0] == "api" and len(args) > 1 and "/check-runs" in args[1]:
    reply({"check_runs": [{"name": "tests", "head_sha": state["base"], "conclusion": "success"}]})
log({"unexpected": args})
print("unexpected gh request: " + " ".join(args), file=sys.stderr)
raise SystemExit(2)
