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
    with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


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
REPOSITORY = {"default_branch": state["default"], "visibility": state.get("visibility", "public")}
if state.get("visibility") == "unknown":           # an answer that names no visibility
    REPOSITORY = {"default_branch": state["default"]}
if args[:2] == ["api", "-i"] and len(args) > 2 and args[2] == "repos/osnova-gmbh/board":
    # `gh api -i`: the HTTP status line and headers, a blank line, then the body (no ETag: nothing is cached).
    print("HTTP/2.0 200 OK\r\ncontent-type: application/json\r\n\r\n" + json.dumps(REPOSITORY))
    raise SystemExit(0)
if len(args) == 2 and args[0] == "api" and args[1] == "repos/osnova-gmbh/board/pulls/12":
    # GitHub's REST view of the pull request: its title and description (what a squash merge makes the commit message)
    if state.get("pr_text_error"):
        print(state["pr_text_error"], file=sys.stderr)
        raise SystemExit(1)
    pr = state.get("pr") or {}
    reply({"number": 12, "title": pr.get("title", "work"), "body": pr.get("body"), "user": {"login": pr.get("login", "owner")}})
if len(args) == 2 and args[0] == "api" and args[1].startswith("repos/osnova-gmbh/board/pulls/12/commits?"):
    # GitHub's REST list of the pull request's commits, oldest first, 100 per page; state["commits"] = [[sha, message]]; unset: the head's one plain commit
    if state.get("commits_error"):
        print(state["commits_error"], file=sys.stderr)
        raise SystemExit(1)
    query = dict(part.split("=", 1) for part in args[1].split("?", 1)[1].split("&"))
    size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
    commits = state.get("commits")
    if commits is None:                            # unscripted: one plain commit at the pull request's head
        commits = [[(state.get("pr") or {}).get("headRefOid"), "feature"]]
    # [sha, message] or [sha, message, author login]; GitHub's `author` is null for an e-mail no account claims
    listed = [{"sha": c[0], "author": None if len(c) > 2 and c[2] is None else {"login": c[2] if len(c) > 2 else "owner"},
               "commit": {"message": c[1], "author": {"name": c[2] if len(c) > 2 and c[2] else "Someone"}}} for c in commits]
    reply(listed[(page - 1) * size:page * size])
if args[:2] == ["api", "rate_limit"]:
    quota = {"limit": 5000, "remaining": 4999, "reset": 4102444800}
    reply({"resources": {"core": quota, "graphql": quota}})
if args[:2] == ["api", "user"]:
    reply({"login": "test-user"})
if args[:2] == ["api", "repos/osnova-gmbh/board"]:
    reply(REPOSITORY)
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
