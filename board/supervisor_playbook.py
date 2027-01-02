"""Super's working playbook (prompts/supervisor-prompt.md) as small, pure rules.

The supervisor behaviors that proved themselves on a busy board, distilled so `board/plugins/core/orchestration/supervisor.py` can follow them
and tests can check them without a running agent:
- crisp replies (a few short sentences, capped);
- heavy work (implementation, research, debugging, audits) is delegated, never done inline;
- UI edits are gated behind a three-option sketch first;
- parallel work is planned in waves with zero file conflicts;
- every action ends with a clickable receipt (`/#T12`, `/#ORCH`).
"""
from __future__ import annotations

import functools
import re
from typing import Any

from .core import config

PROMPT_ASSET = "prompts/supervisor-prompt.md"
MAX_REPLY_CHARS = 480

_RULE_RE = re.compile(r"^-\s+\*\*([a-z0-9-]+)\*\*:\s*(.+)$")
_HEAVY_RE = re.compile(
    r"\b(?:implement\w*|build|rebuild|refactor\w*|research\w*|investigat\w*|debug\w*|fix|fixes|fixing|audit\w*|"
    r"migrat\w*|port|rewrite|write (?:the |a |some )?tests?|add (?:a |an |the )?(?:feature|endpoint|test)s?|"
    r"profile|benchmark\w*|analy[sz]e|deep[- ]dive)\b", re.I)
_UI_RE = re.compile(
    r"\b(?:ui|ux|css|layout|page|screen|button|pill|header|drawer|panel|style|restyle|redesign|theme|colou?rs?|"
    r"font|icon|mobile view|desktop view)\b", re.I)
_SKETCH_OK_RE = re.compile(r"\b(?:option|sketch)\s*(?:[1-3]|one|two|three|a|b|c)\b|\bpicked\b|\bchose\b", re.I)


@functools.lru_cache(maxsize=1)
def prompt_text() -> str:
    """The playbook prompt as shipped (checkout first, packaged wheel asset second); empty when it is missing."""
    try:
        return config.read_asset_text(PROMPT_ASSET, base=config.HERE)
    except OSError:
        return ""


def rules() -> list[dict[str, str]]:
    """Every `- **name**: text` line of the prompt's Playbook section, in order."""
    out: list[dict[str, str]] = []
    section = ""
    for line in prompt_text().splitlines():
        if line.startswith("## "):
            section = line[3:].strip().lower()
            continue
        if section == "playbook" and (m := _RULE_RE.match(line.strip())):
            out.append({"name": m.group(1), "text": m.group(2).strip()})
    return out


def rule_names() -> list[str]:
    return [r["name"] for r in rules()]


def crisp(text: str, limit: int = MAX_REPLY_CHARS) -> str:
    """Whitespace collapsed and capped at `limit`, cut at the last sentence end that fits (else a word, with …)."""
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(flat) <= limit:
        return flat
    head = flat[:limit]
    cut = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    if cut >= limit // 3:
        return head[:cut + 1]
    space = head[:limit - 1].rfind(" ")
    return (head[:space] if space > 0 else head[:limit - 1]).rstrip(" ,;:") + "…"


def is_heavy(text: str) -> bool:
    """Work Super hands to an orchestrator instead of doing it in its reply."""
    return bool(_HEAVY_RE.search(str(text or "")))


_CHANGE_RE = re.compile(r"\b(?:change|tweak|move|make|update|restyle|redesign|resize|recolou?r|add|remove|hide|show)\b", re.I)


def is_ui_change(text: str) -> bool:
    """A request that would edit the page: it needs three sketches and the owner's pick first."""
    words = str(text or "")
    return bool(_HEAVY_RE.search(words) or _CHANGE_RE.search(words)) and bool(_UI_RE.search(words))


def sketch_chosen(text: str) -> bool:
    """The owner already picked one of the three sketches (\"go with option 2\")."""
    return bool(_SKETCH_OK_RE.search(str(text or "")))


def link(ref: str) -> str:
    """A clickable board link for a thread or orchestrator id (relative, so it works on any host)."""
    clean = re.sub(r"[^A-Za-z0-9_.:-]", "", str(ref or ""))
    return f"/#{clean}" if clean else "/"


def receipt(action: str, refs: list[str] | tuple[str, ...] = ()) -> str:
    """The receipt line every action ends with."""
    links = " ".join(link(r) for r in refs if r)
    return f"Receipt: {action}" + (f" → {links}" if links else "") + "."


# ---- waves with zero file conflicts

def parse_wave_spec(spec: str) -> list[dict[str, Any]]:
    """`T1 board/a.py board/b.py; T2 board/c.py; T3` → [{"id": "T1", "files": [...]}, ...]. A task listed without files
    has unknown files (it conflicts with everything)."""
    tasks: list[dict[str, Any]] = []
    for part in re.split(r"[;\n]+", str(spec or "")):
        words = [w.strip(",") for w in part.split() if w.strip(",")]
        if not words:
            continue
        tasks.append({"id": words[0], "files": words[1:]})
    return tasks


def _norm(path: str) -> str:
    return str(path).replace("\\", "/").strip().lstrip("./").lower()


def plan_waves(tasks: list[dict[str, Any]], *, max_width: int | None = None) -> list[list[str]]:
    """Greedy, order-keeping wave plan: a task joins the earliest wave that shares no file with it and has room; a task
    without a file list runs alone. No two tasks of one wave ever touch the same file."""
    if max_width is not None and max_width < 1:
        raise ValueError("max_width must be at least 1")
    waves: list[dict[str, Any]] = []
    seen: set[str] = set()
    for t in tasks:
        tid = str(t.get("id") or "").strip()
        if not tid or tid in seen:
            raise ValueError(f"every task needs a unique id (got {tid!r})")
        seen.add(tid)
        files = {_norm(f) for f in (t.get("files") or []) if str(f).strip()}
        placed = False
        if files:
            for w in waves:
                if w["solo"] or (max_width is not None and len(w["ids"]) >= max_width) or (w["files"] & files):
                    continue
                w["ids"].append(tid)
                w["files"] |= files
                placed = True
                break
        if not placed:
            waves.append({"ids": [tid], "files": files, "solo": not files})
    return [w["ids"] for w in waves]


def wave_conflicts(tasks: list[dict[str, Any]], waves: list[list[str]]) -> list[tuple[str, str, str]]:
    """(task, task, file) pairs that share a file inside one wave: empty for every plan `plan_waves` makes."""
    files = {str(t["id"]): {_norm(f) for f in (t.get("files") or [])} for t in tasks}
    out: list[tuple[str, str, str]] = []
    for wave in waves:
        for i, a in enumerate(wave):
            for b in wave[i + 1:]:
                out.extend((a, b, f) for f in sorted(files.get(a, set()) & files.get(b, set())))
    return out


def format_waves(waves: list[list[str]]) -> str:
    return " · ".join(f"wave {i}: {', '.join(w)}" for i, w in enumerate(waves, 1))
