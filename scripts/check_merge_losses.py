"""Finds what a pull request silently takes out of main.

    python -I scripts/check_merge_losses.py [<base>] [<head>]       (defaults: origin/main and HEAD)

A branch that goes back to an older copy of a file (a merge resolved by taking one side, an editor that keeps the older
text, a file restored from a stash) removes what other pull requests added since, and nothing in the pull request says
so: on 13 Dec the merge of an old branch took the decisions index (a module change and its tests) out of main, and
nobody saw it for hours. Two checks, each over <base>..<head>:

1. The pull request as a whole (what it changes since it parted from <base>): a file it deletes, or a file it takes more
   than RATIO times as many lines out of as it puts in (at least MIN_REMOVED significant lines gone).
2. Every merge commit in the branch, for each of its two sides: the lines that side added since the sides parted must
   still stand in the merge result (in the same file, or in any file the merge changed); a file a side changed that the
   merge removed counts as lost. Reported when at least MIN_LINES (5 for FRONTEND) are gone and at least SHARE of what the side added there.

To acknowledge a removal, put INTENTIONAL-REMOVAL: <repository path> on its own line in PR_BODY or a commit
message, optionally followed by " — reason". Exit 1 when something is reported, 0 otherwise.
"""
from __future__ import annotations

import collections
import os
import re
import subprocess
import sys

MIN_REMOVED = 40       # a file the pull request as a whole takes this many lines out of ...
RATIO = 3              # ... at least this many times as many as it puts in, is reported (a rewrite puts in what it takes out)
MIN_DELETED = 20       # a file of at least this many lines that the pull request deletes
MIN_LINES = 8          # a merge that loses fewer lines of a side's is conflict resolution, not a lost change
FRONTEND = {"static/board.js", "static/board.css", "static/index.html"}
FRONTEND_MIN_LINES = 5
SHARE = 0.4            # ... and less than this part of what the side added in the file
MIN_LEN = 6            # lines shorter than this once stripped (braces, blanks, "else:") say nothing


def git(*args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if check and r.returncode:
        raise SystemExit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def significant(line: str) -> str | None:
    s = line.strip()
    return s if len(s) >= MIN_LEN and re.search(r"\w", s) else None


def added_lines(base: str, side: str) -> dict[str, list[str]]:
    """Per file (its name in <side>) the significant lines <side> added since <base>. Files the side only deleted are
    not here: a deletion is the side's own business."""
    out: dict[str, list[str]] = {}
    path = None
    for line in git("diff", "-U0", "--no-color", "--no-ext-diff", "-M", "--diff-filter=AMR", base, side).splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("+") and path:
            s = significant(line[1:])
            if s:
                out.setdefault(path, []).append(s)
    return out


def lines_of(rev: str, path: str) -> collections.Counter[str]:
    r = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, check=False)
    if r.returncode:
        return collections.Counter()
    return collections.Counter(s for s in map(significant, r.stdout.decode("utf-8", "replace").splitlines()) if s)


def exists(rev: str, path: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{rev}:{path}"], capture_output=True, check=False).returncode == 0


def net_losses(base: str, head: str) -> list[tuple[str, str, int, int]]:
    """What the pull request as a whole takes out: (file, 'deleted' or 'emptied', lines removed, lines added)."""
    start = git("merge-base", base, head, check=False).strip()
    if not start:
        return []
    removed: collections.Counter[str] = collections.Counter()
    added: collections.Counter[str] = collections.Counter()
    gone: set[str] = set()
    old = new = None
    for line in git("diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", start, head).splitlines():
        if line.startswith("--- "):
            old = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("+++ "):
            new = line[6:] if line.startswith("+++ b/") else None
            if new is None and old:
                gone.add(old)
        elif line.startswith("-") and (new or old):
            removed[new or old or ""] += 1 if significant(line[1:]) else 0
        elif line.startswith("+") and new:
            added[new] += 1 if significant(line[1:]) else 0
    found = []
    for path in removed:
        if path in gone and removed[path] >= MIN_DELETED:
            found.append((path, "deleted", removed[path], 0))
        elif path not in gone and removed[path] >= MIN_REMOVED and removed[path] >= RATIO * added[path]:
            found.append((path, "emptied", removed[path], added[path]))
    return found


def merge_losses(merge: str) -> list[tuple[str, str, int, int]]:
    """What the merge lost: (side, file, lost lines, lines the side added there); lost lines 0 for a file taken out."""
    p1, p2 = git("rev-parse", f"{merge}^1", f"{merge}^2").split()
    base = git("merge-base", p1, p2, check=False).strip()
    if not base:
        return []
    changed = [*git("diff", "--name-only", p1, merge).splitlines(), *git("diff", "--name-only", p2, merge).splitlines()]
    anywhere: collections.Counter[str] = collections.Counter()
    for f in dict.fromkeys(changed):
        anywhere.update(lines_of(merge, f))
    found = []
    for name, side in (("first parent", p1), ("second parent", p2)):
        for path, added in added_lines(base, side).items():
            if not exists(merge, path):
                found.append((name, path, 0, len(added)))
                continue
            have = lines_of(merge, path)
            gone = 0
            for line, n in collections.Counter(added).items():
                if have[line] < n and anywhere[line] < n:
                    gone += n - max(have[line], anywhere[line])
            minimum = FRONTEND_MIN_LINES if path in FRONTEND else MIN_LINES
            if gone >= minimum and gone >= SHARE * len(added):
                found.append((name, path, gone, len(added)))
    return found


def intentional_removals(text: str) -> set[str]:
    prefix = "INTENTIONAL-REMOVAL:"
    return {line[len(prefix):].partition(" — ")[0].strip() for line in text.splitlines()
            if line.startswith((prefix + " ", prefix + "\t"))}


def main(argv: list[str]) -> int:
    base = argv[0] if argv else "origin/main"
    head = argv[1] if len(argv) > 1 else "HEAD"
    said = os.environ.get("PR_BODY", "") + "\n" + git("log", "--format=%B", f"{base}..{head}")
    intentional = intentional_removals(said)
    bad = 0
    for path, how, gone, put in net_losses(base, head):
        if path not in intentional:
            print(f"the pull request {how} {path}: {gone} lines taken out, {put} put in")
            bad += 1
    for m in git("rev-list", "--merges", "--min-parents=2", "--max-parents=2", f"{base}..{head}").split():
        for side, path, gone, added in merge_losses(m):
            if path not in intentional:
                what = f"{gone} of the {added} lines it added are gone" if gone else f"the file is gone ({added} lines added or changed)"
                print(f"merge {m[:9]} lost what its {side} brought to {path}: {what}")
                bad += 1
    if bad:
        print("\nKeep what other pull requests added: take the file's text from main and put your change on it. If the "
              "removal is meant, put INTENTIONAL-REMOVAL: <path> on its own line in the PR body or a commit message.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
