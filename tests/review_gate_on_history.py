"""Replay the review gate (board/reviewgate.py) over recorded history: which reviews would it start now, and which of
the findings the recorded reviews made would it still make?

    python -I tests/review_gate_on_history.py --from 2026-12-12T18:00Z --to 2026-12-13T05:00Z [--labels audit.json] [--list]

Reads the board's data folder (BOARD_DATA, else data/ next to this folder): decisions.jsonl, and state.json opened so
the running board can still replace it (on Windows with share mode read | write | delete). Nothing is written there.
It runs git (read-only) in the threads' worktrees and gh (read-only) for their pull requests, caching gh's answers
in --cache (default: the system's temp folder).

How it replays. Every point where the board ran its gate (a decision with a "gate" entry) is taken again in time
order, per thread, with the thread's change measured as the gate measures it now:
- a worktree the old gate measured: its branch as committed at that time, against main at that time (work that was
  not committed yet is not seen);
- otherwise the pull request of the thread's latest answer before that time, at its last commit before that time;
- otherwise nothing measurable: the code files the report names.
Reproducing a replay: worktrees move on and disappear, so a later run measures differently (and a worktree that is
gone falls back to the old gate's recorded numbers, every file counted as code, which counts high). --measures FILE
writes every measured change on the first run and reads it on later runs: the same file, the same data folder and the
same --labels give the same result. The labels are your own judgement of each review; they are not in the repository.

When the new gate starts a review that was also started then (same kind, same work), the recorded verdict counts;
one that was never run counts as ok. A recorded review the new gate does not start is dropped, and so are its
findings; the history after it is replayed as it happened. --labels: a JSON list of {"id": <review thread>,
"cls": "S" | "M" | "OK" | "F"} (significant, minor, nothing found, false), to say which catches are kept.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board import reviewgate, textrules

GH_CACHE: pathlib.Path


def load_state(path: pathlib.Path) -> dict[str, Any]:
    """state.json, opened so the board can replace it meanwhile (share mode 7 on Windows)."""
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                  wintypes.DWORD, wintypes.HANDLE]
        h = k.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)      # GENERIC_READ, share 7, OPEN_EXISTING
        if h in (None, wintypes.HANDLE(-1).value):
            raise OSError(ctypes.get_last_error(), f"can't open {path}")
        with os.fdopen(msvcrt.open_osfhandle(h, os.O_RDONLY), "rb") as f:
            return json.loads(f.read().decode("utf-8"))
    return json.loads(path.read_bytes().decode("utf-8"))


def run(args: list[str], cwd: str | None = None, timeout: int = 90) -> str:
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def gh(args: list[str], cwd: str) -> str:
    """gh's answer, cached: the same question gets the same answer on the next replay."""
    key = hashlib.sha256(json.dumps([args, cwd]).encode()).hexdigest()[:32]
    f = GH_CACHE / f"{key}.txt"
    if f.exists():
        return f.read_text(encoding="utf-8")
    out = run(["gh", *args], cwd)
    if out:
        f.write_text(out, encoding="utf-8")
    return out


def git(cwd: str, *a: str) -> str:
    return run(["git", "-C", cwd, *a], timeout=60)


def from_raw(raw: str, numstat: str) -> dict[str, Any]:
    per, paths = reviewgate._numstat(numstat)
    by = reviewgate.added_by_file(raw)
    return {"files": len(per), "lines": sum(per.values()), "paths": paths, "per_file": per, "added_by": by,
            "removed_by": reviewgate.added_by_file(raw, removed=True),
            "added": "\n".join(by.values())}


def at_or_before(iso: str) -> str:
    return iso.replace("T", " ").replace("Z", " +0000")


def worktree_at(path: str, when: str) -> dict[str, Any]:
    """A worktree's branch as committed at that time, against main at that time."""
    head = git(path, "rev-list", "-1", f"--before={at_or_before(when)}", "HEAD").strip()
    main = next((x for x in (git(path, "rev-list", "-1", f"--before={at_or_before(when)}", ref).strip()
                             for ref in ("origin/main", "origin/master", "main", "master")) if x), "")
    base = git(path, "merge-base", head, main).strip() if head and main else ""
    if not base:
        return {}
    d = from_raw(git(path, "diff", "-U0", base, head), git(path, "diff", "--numstat", base, head))
    return ({**d, "sig": "c:" + head, "head": head, "where": path, "src": [{"kind": "wt", "where": path, "head": head}]}
            if d["files"] else {})


def own_commits_at(cwd: str, created: str, when: str) -> dict[str, Any]:
    """A thread in a folder it shares (a repository's main folder): its commits between its start and that time."""
    commits = reviewgate.local_commits(cwd, reviewgate.store.ts(created), reviewgate.store.ts(when))
    if not commits:
        return {}
    raw = "\n".join(git(cwd, "show", "-U0", "--format=", c) for c in commits)
    num = "\n".join(git(cwd, "show", "--numstat", "--format=", c) for c in commits)
    d = from_raw(raw, num)
    return ({**d, "sig": "c:" + commits[0], "head": commits[0], "where": cwd,
             "src": [{"kind": "wt", "where": cwd, "head": commits[0]}]} if d["files"] else {})


def pr_at(cwd: str, number: str, when: str) -> dict[str, Any]:
    """A pull request as it was at that time: its last commit before then, against its base branch."""
    j = gh(["pr", "view", number, "--json", "commits,headRefOid,baseRefName,url,createdAt,statusCheckRollup"], cwd)
    try:
        info = json.loads(j)
    except ValueError:
        return {}
    commits = [c for c in info.get("commits") or [] if str(c.get("committedDate") or "") <= when]
    if not commits:
        return {}
    head = commits[-1]["oid"]
    repo = "/".join(str(info.get("url") or "").split("/")[3:5])
    if head == info.get("headRefOid"):
        raw = gh(["pr", "diff", number], cwd)
        files = json.loads(gh(["pr", "view", number, "--json", "files"], cwd) or "{}").get("files") or []
        per = {str(f.get("path")): int(f.get("additions") or 0) + int(f.get("deletions") or 0) for f in files}
        by = reviewgate.added_by_file(raw)
        d = {"files": len(per), "lines": sum(per.values()), "paths": list(per), "per_file": per, "added_by": by,
             "removed_by": reviewgate.added_by_file(raw, removed=True),
             "added": "\n".join(by.values())}
    else:
        c = compare(cwd, repo, info.get("baseRefName") or "main", head)
        if not c:
            return {}
        d = c
    ci = reviewgate.ci_of(info.get("statusCheckRollup")) if head == info.get("headRefOid") else ""
    return {**d, "sig": "pr:" + head, "head": head, "pr": number, "repo": repo, "where": f"PR #{number}", "ci": ci,
            "src": [{"kind": "pr", "pr": number, "repo": repo, "head": head}]}


def compare(cwd: str, repo: str, a: str, b: str) -> dict[str, Any]:
    out = gh(["api", f"repos/{repo}/compare/{a}...{b}"], cwd)
    try:
        j = json.loads(out)
    except ValueError:
        return {}
    per, by, removed, text = {}, {}, {}, []
    for f in j.get("files") or []:
        p = str(f.get("filename") or "")
        per[p] = int(f.get("additions") or 0) + int(f.get("deletions") or 0)
        patch = str(f.get("patch") or "")
        by[p] = "\n".join(x[1:] for x in patch.splitlines() if x.startswith("+") and not x.startswith("+++"))
        removed[str(f.get("previous_filename") or p)] = "\n".join(
            x[1:] for x in patch.splitlines() if x.startswith("-") and not x.startswith("---"))
        text.append(f"--- {p}\n{patch}")
    return {"files": len(per), "lines": sum(per.values()), "paths": list(per), "per_file": per, "added_by": by,
            "removed_by": removed,
            "added": "\n".join(by.values()), "text": "\n".join(text)}


def delta_between(cwd: str):
    """reviewgate.delta_of with the replay's own lookups: gh answers from the cache, a worktree between two commits."""
    def since(where: str, old: str, new: str) -> dict[str, Any]:
        if not (os.path.isdir(where) and old and new):
            return {}
        d = from_raw(git(where, "diff", "-U0", old, new), git(where, "diff", "--numstat", old, new))
        return {**d, "text": git(where, "diff", old, new)}

    def delta(seen: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any] | None:
        return reviewgate.delta_of(seen, cur, compare=lambda repo, a, b: compare(cwd, repo, a, b), since=since)
    return delta


def old_numbers(gate: dict[str, Any], where: str) -> dict[str, Any]:
    """What the old gate measured, when the change can't be rebuilt now (work that was never committed): its files
    and lines, all counted as code, with no text to read."""
    n, lines = int(gate.get("files") or 0), int(gate.get("lines") or 0)
    if not n:
        return {}
    per = {f"(not recorded {i})": lines // n + (1 if i < lines % n else 0) for i in range(n)}
    return {"files": n, "lines": lines, "paths": list(per), "per_file": per, "added_by": {}, "sig": f"old:{where}:{n}:{lines}",
            "where": where, "src": []}


OLD_WHERE = re.compile(r" in ((?:[A-Za-z]:)?/[^,]+|PR #\d+), checks")


def replay_snapshot(d: dict[str, Any], a: dict[str, Any], t: dict[str, Any]) -> dict[str, Any]:
    """The assessed categories must travel with manual and gated replay verdicts."""
    return {**reviewgate.seen_of("", d), "paths": list(d.get("paths") or [])[:200],
            "code_lines": a["code_lines"], "risks": list(a["risks"]),
            "finding_ids": {k: [item["id"] for item in fix.get("items", [])] or ["legacy"]
                            for k, fix in (t.get("reviewFix") or {}).items()}}


def main() -> None:
    global GH_CACHE
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.environ.get("BOARD_DATA") or str(HERE / "data"))
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--labels", default="")
    ap.add_argument("--cache", default=str(pathlib.Path(tempfile.gettempdir()) / "board-gate-replay"))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--measures", default="", help="a JSON file of every measured change: read when it exists, else written")
    o = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    GH_CACHE = pathlib.Path(o.cache)
    GH_CACHE.mkdir(parents=True, exist_ok=True)
    data = pathlib.Path(o.data)
    pinned_file = pathlib.Path(o.measures) if o.measures else None
    pinned: dict[str, Any] = json.loads(pinned_file.read_text(encoding="utf-8")) if pinned_file and pinned_file.exists() else {}
    measured: dict[str, Any] = {}
    S = load_state(data / "state.json")
    TH = S["threads"]
    decs = [json.loads(ln) for ln in (data / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    labels = {x["id"]: x.get("cls", "") for x in json.loads(pathlib.Path(o.labels).read_text(encoding="utf-8"))} if o.labels else {}
    start, end = o.start, o.end
    # the review threads of the window, what started them and what they found
    rv = {k: v for k, v in TH.items() if v.get("kind") == "review" and start <= str(v.get("created") or "") < end}
    result = {d["from"]: d for d in decs if d.get("decision") == "review-result" and d.get("from") in rv}
    started_by: dict[str, dict[str, Any]] = {}
    for i, d in enumerate(decs):
        if d.get("decision") == "review-thread" and d.get("child") in rv:
            gate_d = next((x for x in reversed(decs[max(0, i - 40):i]) if x.get("thread") == d["thread"]
                           and x.get("decision") == "review" and x.get("review") == d.get("review")), None)
            started_by[d["child"]] = {"at": d.get("at") or TH[d["child"]].get("created"), "gated": bool(gate_d and gate_d.get("gate")),
                                      "point": (gate_d or {}).get("at", "")}
    outside = sorted(k for k in rv if not started_by.get(k, {}).get("gated"))
    # the gate points of the window, per thread
    points: dict[str, list[dict[str, Any]]] = {}
    for d in decs:
        if d.get("gate") and start <= str(d.get("at") or "") < end and d["thread"] in TH and TH[d["thread"]].get("kind") != "review":
            points.setdefault(d["thread"], []).append(d)
    msgs = S["messages"]
    new_starts: list[dict[str, Any]] = []
    kept: dict[str, str] = {}
    passes_by_where: dict[tuple[str, str], set[str]] = {}
    for tid in sorted(points, key=lambda k: points[k][0]["at"]):
        t = TH[tid]
        cwd = str(t.get("cwd") or "")
        mine = [m for m in msgs if m["thread"] == tid and not m.get("review") and m.get("answer")]
        hist = sorted(((v["at"], k) for k, v in started_by.items() if v["gated"] and rv[k].get("reviewOf") == tid))
        # reviews started outside the gate (by the user or the orchestrator) record their verdict too, as on the board
        manual = sorted((str((result.get(k) or {}).get("at") or ""), k) for k in outside if rv[k].get("reviewOf") == tid
                        and rv[k].get("reviewKind") in reviewgate.KINDS)
        used: set[str] = set()
        sim: dict[str, Any] = {"id": tid}
        findings = sorted(str(d.get("at")) for d in decs if d.get("thread") == tid and d.get("decision") == "review-findings")
        last_seen: dict[str, Any] = {}
        for p in points[tid]:
            when = p["at"]
            sim["findingsAt"] = max([f for f in findings if f <= when], default="")
            answers = [m["answer"] for m in mine if str(m.get("answeredAt") or "") <= when]
            report = answers[-1] if answers else ""
            while manual and manual[0][0] and manual[0][0] <= when and last_seen:
                _at, k = manual.pop(0)
                r = result.get(k) or {}
                reviewgate.record(tid, sim, str(rv[k].get("reviewKind")), str(r.get("verdict") or ""), str(r.get("must_fix") or ""), last_seen)
            ow = OLD_WHERE.search((p.get("gate") or {}).get("why") or "")
            old_where = ow.group(1) if ow else ""
            key = f"{tid}@{when}"
            parts = []
            if key not in pinned and old_where and not old_where.startswith("PR #") and "/.worktrees/" in old_where \
                    and os.path.isdir(old_where):
                parts.append(worktree_at(old_where, when))
            if key not in pinned:
                parts += [pr_at(cwd, n, when) for n in reviewgate.latest_prs(answers)]
            d = pinned[key] if key in pinned else reviewgate.merge(parts)      # as measured on the pinned run
            if key in pinned:
                pass
            elif not d and "/.worktrees/" in old_where:
                d = old_numbers(p.get("gate") or {}, old_where)        # its own worktree, never committed then
            elif not d and not git(cwd, "rev-parse", "--is-inside-work-tree").strip():
                d = reviewgate.files_since(cwd, reviewgate.store.ts(t.get("created")))      # as the folder is now
            elif not d and t.get("created"):
                d = own_commits_at(cwd, str(t["created"]), when)
            if key not in pinned:
                # with its parts (what changed since a review is told part by part), each without a nested copy
                measured[key] = ({**d, "parts": [{k: v for k, v in p.items() if k != "parts"} for p in d.get("parts") or []]}
                                 if d else {})
            a = reviewgate.judge(d, report, str(t.get("size") or ""))
            a["work"] = ""
            last_seen = replay_snapshot(d, a, sim)
            due, kind_due = None, ""
            for kind in reviewgate.KINDS:
                x = reviewgate.due(sim, kind, a, delta=delta_between(cwd))
                if x:
                    where = str(a.get("where") or "")
                    if "/.worktrees/" in where and any(o != tid for o in passes_by_where.get((where, kind), set())):
                        continue                                  # another thread's review of this worktree
                    due, kind_due = x, kind
                    break
            entry = {"thread": tid, "at": when, "measure": f"{a['code_files']} code files / {a['code_lines']} code lines"
                     + (f" in {a['where']}" if a.get("where") else ""), "risks": [f"{r} ({e})" for r, e in reviewgate.risks(d)] if d else [], "old": p.get("decision"),
                     "old_review": p.get("review", "")}
            if due and reviewgate.starts(sim) >= reviewgate.MAX_REVIEWS:
                entry["new"] = "stop (limit)"
                due = None
            if not due:
                entry.setdefault("new", "none")
                if p.get("decision") == "review" and p.get("review") in reviewgate.KINDS:
                    entry["dropped"] = True
                new_starts.append(entry)
                continue
            # the recorded review this one stands for: same kind, started at or after this point, before the next one
            # the same work: after the answer this point decided on, before the next answer
            nxt = min([str(m.get("answeredAt")) for m in mine if str(m.get("answeredAt") or "") > when] or ["9999"])
            prev = max([str(m.get("answeredAt")) for m in mine if str(m.get("answeredAt") or "") <= when] or [""])
            match = next((k for at, k in hist if k not in used and rv[k].get("reviewKind") == kind_due and prev <= at < nxt), None)
            seen = replay_snapshot(d, a, sim)
            sim["gateStarts"] = reviewgate.starts(sim) + 1
            if match:
                used.add(match)
                r = result.get(match) or {}
                verdict, must = str(r.get("verdict") or ""), str(r.get("must_fix") or "")
                kept[match] = due["mode"]
            else:
                verdict, must = "ok", "nothing"
            if verdict and reviewgate.record(tid, sim, kind_due, verdict, must, seen) and where_of(a):
                passes_by_where.setdefault((where_of(a), kind_due), set()).add(tid)
            entry.update(new=f"{kind_due} {due['mode']}", recorded=match or "(none: counted ok)", verdict=verdict)
            new_starts.append(entry)
    gated = [k for k in rv if k not in outside]
    starts = [e for e in new_starts if e.get("new", "").split(" ")[0] in reviewgate.KINDS]
    print(f"review threads {start}..{end}: {len(rv)} ({len(gated)} started by the gate, {len(outside)} outside it)")
    print(f"the new gate would start {len(starts)} gated reviews "
          f"({sum(1 for e in starts if e['new'].endswith('full'))} full, {sum(1 for e in starts if e['new'].endswith('recheck'))} re-checks), "
          f"{sum(1 for e in starts if e['recorded'].startswith('(none'))} of them never ran before; "
          f"{len(outside)} started outside the gate run as before, now on the review model")
    print(f"stops on the limit: {sum(1 for e in new_starts if e.get('new') == 'stop (limit)')}")
    if labels:
        for cls, name in (("S", "significant catches"), ("M", "minor catches"), ("OK", "found nothing"), ("F", "false or broken")):
            ids = sorted(k for k, c in labels.items() if c == cls and k in rv)
            made = [k for k in ids if k in kept or k in outside]
            print(f"\n{name}: {len(ids)}, still made {len(made)}")
            for k in ids:
                how = ("outside the gate: still runs" if k in outside else f"kept ({kept[k]})" if k in kept else "dropped")
                must = textrules.short(str((result.get(k) or {}).get("must_fix") or ""), 110)
                if cls in ("S", "M") or o.list:
                    print(f"  {k} ({rv[k].get('reviewKind')} of {rv[k].get('reviewOf')}): {how}" + (f" | {must}" if cls in ("S", "M") else ""))
    if pinned_file and not pinned:
        pinned_file.write_text(json.dumps(measured), encoding="utf-8")
        print(f"\nmeasures pinned in {pinned_file}: the next run with --measures {pinned_file} measures nothing again")
    elif pinned_file:
        print(f"\nmeasures read from {pinned_file} ({len(pinned)} gate points)")
    if o.list:
        print("\ngate points:")
        for e in new_starts:
            print(f"  {e['at'][5:16]} {e['thread']}: old {e['old']} {e['old_review']} -> new {e['new']}"
                  + (f" [{e.get('recorded')} {e.get('verdict', '')}]" if e.get("recorded") else "") + f" | {e['measure']}"
                  + (f" | risks {','.join(e['risks'])}" if e["risks"] else ""))


def where_of(a: dict[str, Any]) -> str:
    w = str(a.get("where") or "")
    return w if "/.worktrees/" in w else ""


if __name__ == "__main__":
    main()
