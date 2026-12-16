"""Read authorized measurement exports on stdin with python -m board.statsimport.

One JSON object per line. With --github, resolve explicit PR links using read-only REST.
No agent or web route can submit observations.
"""

import argparse
import json
import re
import sys
import time
from collections import Counter
from collections.abc import Iterator

from . import ghcalls, measurements as m, quality, store
from .measurements import Row

SUITES = {
    "mutationKillRate": ("killed", "survived"),
    "realVsMockTestRatio": ("real", "mockOnly"),
    "visualRegressionFailRate": ("failed", "passed"),
    "uiScopeCreepRejectionRate": ("rejected", "accepted"),
}


def suite(report: Row) -> Row:
    name = report["metric"]
    yes, no = SUITES[name]
    counts: Counter[str] = Counter(report["outcomes"])
    identity = [report["repo"], report["headSha"], report["suite"], report["version"]]
    return m.event(
        name,
        json.dumps(identity),
        report["at"],
        "suite",
        repo=report["repo"],
        headSha=report["headSha"],
        numerator=counts[yes],
        denominator=counts[yes] + counts[no],
        gen=report.get("gen"),
        excluded={k: v for k, v in counts.items() if k not in (yes, no)},
    )


def checks(link: Row, attempts: list[Row]) -> Iterator[Row]:
    """An attempt must include all required checks. A successful rerun can set first green only."""
    required = set(link["required"])
    if not required:
        raise ValueError("empty required check set")
    key = f"{link['repo']}#{link['pr']}"
    dims = {k: link.get(k) for k in ("repo", "pr", "thread", "episodeId", "required", "checkVersion", "gen")}
    # Heads can finish out of order. A newer green must not hide a
    # later-finishing failure on the first reviewable head.
    found_green = False
    for attempt in sorted(attempts, key=lambda a: a["at"]):
        results = attempt["checks"]
        complete = all(results.get(k) in ("success", "failure", "timed_out", "action_required") for k in required)
        green = complete and all(results[k] == "success" for k in required)
        if attempt["headSha"] == link["firstHead"] and attempt["attempt"] == 1:
            yield m.event(
                "firstPassGreenRate",
                key,
                attempt["at"],
                "GitHub",
                **dims,
                headSha=attempt["headSha"],
                eligible=complete,
                numerator=int(green),
                denominator=1,
            )
        if green and not found_green:
            found_green = True
            yield m.event("green", key + ":" + attempt["headSha"], attempt["at"], "GitHub", **dims, headSha=attempt["headSha"])


def pull(link: Row) -> Iterator[Row]:
    repo, pr = link["repo"], link["pr"]
    if not re.fullmatch(r"[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+", repo) or type(pr) is not int or pr <= 0:
        raise ValueError("invalid PR")
    data = ghcalls.rest("stats", f"repos/{repo}/pulls/{pr}")
    if not isinstance(data, dict) or data.get("number") != pr:
        raise ValueError("unavailable PR")
    dims = dict(
        thread=link["thread"],
        episodeId=link.get("episodeId") or link["thread"],
        repo=repo,
        pr=pr,
        headSha=data["head"]["sha"],
        gen=link.get("gen"),
    )
    key = f"{repo}#{pr}"
    for k, field in (("pr", "created_at"), ("merge", "merged_at"), ("prClosed", "closed_at")):
        if data.get(field) and not (k == "prClosed" and data.get("merged_at")):
            at = store.ts(data[field])
            if not at:
                raise ValueError("invalid GitHub timestamp")
            extra = {x: link.get(x) for x in ("allocationComplete", "hotfixThrough", "defectThrough")} if k == "merge" else {}
            yield m.event(k, key, at, "GitHub", **dims, **extra, commit=data.get("merge_commit_sha"))
    if link.get("attempts"):
        yield from checks(link, link["attempts"])


def outages(repo: str, states: list[Row]) -> Iterator[Row]:
    """Chronological default-branch required-set snapshots. Retain open outages and flag observation gaps."""
    start = None
    gap = False
    for s in sorted(states, key=lambda x: x["at"]):
        if s["state"] == "failed" and start is None:
            start = s["at"]
        if start is not None:
            gap = gap or s["state"] == "unknown"
            recovered = s["state"] == "green"
            yield m.event(
                "ciRedMinutes",
                f"{repo}:{start}",
                start,
                "GitHub",
                repo=repo,
                end=s["at"] if recovered else None,
                lastObserved=s["at"],
                gap=gap,
            )
            if recovered:
                start = None
                gap = False


def normalize(r: Row, github: bool = False) -> Iterator[Row]:
    key = r["metric"]
    if key in SUITES:
        yield suite(r)
    elif key == "pull" and github:
        yield from pull(r)
    elif key == "checks":
        yield from checks(r, r["attempts"])
    elif key == "mainChecks":
        yield from outages(r["repo"], r["states"])
    elif key == "githubReview":
        for name, field in (("githubReviewMs", "requested"), ("githubReviewExecutionMs", "started")):
            if r.get(field) and r[field] <= r["at"] and r.get("substantive"):
                yield m.event(name, r["eventId"], r["at"], "GitHub", thread=r["thread"], repo=r["repo"], value=1000 * (r["at"] - r[field]))
    elif key in ("quota", "allocation", "hotfix", "defect", "coldLoadMs", "merge", "pr", "progress"):
        common = {k: r[k] for k in ("thread", "episodeId", "repo", "pr", "gen", "headSha") if k in r}
        fields = {
            "quota": ("provider", "pool", "family", "start", "reset", "used"),
            "allocation": ("callId", "weight", "usd", "basis", "priceSource"),
            "hotfix": ("confirmed",),
            "defect": ("confirmed", "confirmedAt"),
            "coldLoadMs": ("fixture", "value", "commit", "browser", "device"),
            "merge": ("commit", "actor", "allocationComplete", "hotfixThrough", "defectThrough"),
        }
        extra = {k: r[k] for k in fields.get(key, ()) if k in r}
        if key == "quota" and (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", r["pool"]) or not m.number(r["used"]) or r["used"] > 1):
            raise ValueError("invalid quota")
        if key == "allocation" and (not r["callId"] or not m.number(r["weight"]) or r["weight"] > 1):
            raise ValueError("invalid allocation")
        yield m.event(key, r["eventId"], r["at"], r["source"], **common, **extra)
    else:
        raise ValueError("unrecognized measurement or missing --github")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--github", action="store_true")
    args = parser.parse_args()
    for line in sys.stdin:
        if not line.strip():
            continue
        for row in normalize(json.loads(line), args.github):
            if row["at"] > time.time():
                raise ValueError("future observation")
            m.append(quality.LEDGER, row)


if __name__ == "__main__":
    main()
