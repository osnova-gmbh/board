"""The context layer: one private index of where things are (context/index.md in the board's data folder), read by
agents only when a task needs it.

The board never puts the index into a prompt. Every thread's prompt gets one line (prompt_line) naming the file and
the read-only route GET /api/context/index (?section=<heading or slug>), and the agent looks there on demand. The
repository ships only the generic template context-index.example.md; the user's own index lives in the data folder,
which stays out of Git. Where it is: BOARD_CONTEXT_INDEX, else the "context_index" setting, else
<context>/index.md (config.CONTEXT_DIR: <root>/context in the AppData layout, <BOARD_DATA>/context otherwise)."""
from __future__ import annotations

import os
import pathlib
import re
import shutil
from collections.abc import Mapping
from typing import Any

from . import config

EXAMPLE = "context-index.example.md"
MAX_CHARS = 16000
HARD_MAX = 64000
ROUTE = "/api/context/index"
_HEADING = re.compile(r"^##\s+(.+?)\s*#*\s*$")


def default_path() -> pathlib.Path:
    return config.CONTEXT_DIR / "index.md"


def index_path() -> pathlib.Path:
    """Where the index is: BOARD_CONTEXT_INDEX, else the "context_index" setting, else <context>/index.md."""
    raw = os.environ.get("BOARD_CONTEXT_INDEX") or config.setting("context_index", "")
    if isinstance(raw, str) and raw.strip():
        return pathlib.Path(os.path.expanduser(raw.strip()))
    return default_path()


def ensure_template(path: pathlib.Path | None = None) -> pathlib.Path:
    """Make the index's folder and, where no index exists yet, a copy of the generic template. An existing index is
    never touched."""
    target = path or index_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() and not target.is_symlink():
        example = config.asset_path(EXAMPLE)
        if example.is_file():
            try:
                with open(target, "x", encoding="utf-8") as out, open(example, encoding="utf-8") as src:
                    shutil.copyfileobj(src, out)
            except FileExistsError:
                pass
    return target


def safe_path() -> tuple[pathlib.Path | None, str]:
    """The index file to read, or why not. The default index must stay inside the context folder (no symlink out of it);
    an index the user named must be a local .md file (never a network path)."""
    path = index_path()
    if config.is_unc(str(path)):
        return None, "the context index can't be a network path"
    try:
        real = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None, "the context index path can't be resolved"
    if config.is_unc(str(real)):
        return None, "the context index can't be a network path"
    if path == default_path():
        root = config.CONTEXT_DIR.resolve()
        if root not in real.parents:
            return None, "the context index points outside the board's context folder"
    if real.suffix.lower() not in (".md", ".markdown", ".txt"):
        return None, "the context index is a markdown file"
    return real, ""


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _sections(text: str) -> list[dict[str, Any]]:
    out = []
    for i, line in enumerate(text.splitlines()):
        m = _HEADING.match(line)
        if m:
            out.append({"title": m.group(1), "slug": slug(m.group(1)), "line": i + 1})
    return out


def _one_section(text: str, want: str) -> str | None:
    lines = text.splitlines(keepends=True)
    key = want.strip().lower()
    start = None
    for i, line in enumerate(lines):
        m = _HEADING.match(line.rstrip("\r\n"))
        if not m:
            continue
        if start is not None:
            return "".join(lines[start:i])
        title = m.group(1).strip()
        if key in (title.lower(), slug(title)) or slug(key) == slug(title):
            start = i
    return "".join(lines[start:]) if start is not None else None


def _cut(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = text[:limit]
    nl = head.rfind("\n")
    return (head[:nl + 1] if nl > limit // 2 else head), True


def read_index(*, section: str = "", max_chars: int = MAX_CHARS) -> dict[str, Any]:
    """The index, read now: {"exists", "path", "sections" (its ## headings), "content" (all of it or the one section
    asked for, cut at a line end to max_chars), "truncated"}; "error" when it can't be read, "section" when one was
    asked for (missing: content is '' and "error" says so)."""
    limit = max(1, min(int(max_chars or MAX_CHARS), HARD_MAX))
    shown = str(index_path())
    out: dict[str, Any] = {"exists": False, "path": shown, "sections": [], "content": "", "truncated": False}
    real, why = safe_path()
    if real is None:
        return {**out, "error": why}
    if not real.is_file():
        return out
    try:
        with open(real, encoding="utf-8", errors="replace") as f:
            text = f.read(HARD_MAX * 4)
    except OSError as ex:
        return {**out, "error": f"the context index can't be read: {type(ex).__name__}"}
    out.update(exists=True, sections=_sections(text))
    body: str | None = text
    if section:
        out["section"] = section
        body = _one_section(text, section)
        if body is None:
            return {**out, "error": "no such section: see sections"}
    out["content"], out["truncated"] = _cut(body or "", limit)
    return out


def prompt_line(tid: str, t: Mapping[str, Any]) -> str:
    """The one line every thread's prompt gets: where the index is and how to read it, never what it says. '' for the
    orchestrator (its prompt is its own) and cloud sessions (neither the file nor the board is reachable there)."""
    if tid == "ORCH" or t.get("cloud"):
        return ""
    return (f"Context index (on-demand lookup only, do NOT preload by default): {index_path()} or "
            f"GET http://127.0.0.1:{config.PORT}{ROUTE}?section=<heading> lists machine and routing notes, local and "
            "remote repositories, information sources, the owner and company master profile pointer and curated "
            "Obsidian vault folders; read it only when the task needs one of them.")
