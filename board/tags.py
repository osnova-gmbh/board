"""Project tags of threads: short lowercase slugs that group the threads of one project or batch, however few.

A thread's "tags" is a list of strings. normalize_tags checks and cleans a request's tags (trimmed, lowercase, no
duplicates, order kept, at most MAX_TAGS, each a slug of TAG_RE); set_tags, add_tags and remove_tags change one thread's
tags, log the change and save it (board.db keeps the thread); list_tags counts the tags of the page's threads for the
filter bar and GET /api/tags; matches_tag is the filter of GET /api/threads?tag=."""
import re
from typing import Any

from . import store

MAX_TAGS = 16
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,39}$")
ACTIONS = ("set", "add", "remove")


def normalize_tags(raw: Any) -> list[str]:
    """The clean tag list of raw: a list of strings, or one comma-separated string (the page's form), or None.
    ValueError, naming the tag, when one is not a short slug or when there are more than MAX_TAGS."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):                 # the page's form: blanks between commas are just typing
        raw = [x for x in raw.split(",") if x.strip()]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("tags is a list of short lowercase strings (or one comma-separated string)")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("every tag is a string")
        tag = item.strip().lower()
        if not tag:
            raise ValueError("a tag can't be empty")
        if not TAG_RE.fullmatch(tag):
            raise ValueError(f"tag {tag[:40]!r} is not a short slug: 1 to 40 characters of a-z, 0-9, . _ : / -, "
                             "starting with a letter or digit")
        if tag not in out:
            out.append(tag)
    if len(out) > MAX_TAGS:
        raise ValueError(f"a thread takes at most {MAX_TAGS} tags")
    return out


def thread_tags(t: dict[str, Any]) -> list[str]:
    """The tags a thread carries (never raises: a malformed stored value gives what is valid in it)."""
    raw = t.get("tags") if isinstance(t, dict) else None
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, str) and TAG_RE.fullmatch(x)]


def matches_tag(t: dict[str, Any], tag: str) -> bool:
    return str(tag or "").strip().lower() in thread_tags(t)


def list_tags(threads_map: dict[str, Any]) -> list[dict[str, Any]]:
    """[{"tag", "count"}] over the threads, most used first, then by name."""
    counts: dict[str, int] = {}
    for t in threads_map.values():
        for tag in thread_tags(t):
            counts[tag] = counts.get(tag, 0) + 1
    return [{"tag": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def _change(tid: str, tags: Any, mode: str, actor: str) -> list[str]:
    wanted = normalize_tags(tags)
    with store.lock:
        t = store.state["threads"].get(tid)
        if not isinstance(t, dict) or tid == "ORCH":
            raise KeyError(tid)
        old = thread_tags(t)
        if mode == "set":
            new = wanted
        elif mode == "add":
            new = [*old, *(x for x in wanted if x not in old)]
            if len(new) > MAX_TAGS:
                raise ValueError(f"a thread takes at most {MAX_TAGS} tags")
        else:
            new = [x for x in old if x not in wanted]
        if new == old and ("tags" in t or not new):
            return new
        t["tags"] = new
    store.log_decision({"thread": tid, "decision": "tags-changed", "source": actor,
                        "message": f"{mode}: {', '.join(old) or '-'} -> {', '.join(new) or '-'}"[:160]})
    store.save_and_push(tids=[tid])
    return new


def set_tags(tid: str, tags: Any, *, actor: str = "user") -> list[str]:
    """Replace the thread's tags. KeyError: no such thread. ValueError: a bad tag."""
    return _change(tid, tags, "set", actor)


def add_tags(tid: str, tags: Any, *, actor: str = "user") -> list[str]:
    return _change(tid, tags, "add", actor)


def remove_tags(tid: str, tags: Any, *, actor: str = "user") -> list[str]:
    return _change(tid, tags, "remove", actor)
