"""Skills for the board's slash syntax: "/assess-repo" (or "$assess-repo") in a message links that skill.

The list comes from Codex itself (`codex app-server` -> skills/list, the same list the Codex app shows), cached per
folder for 10 minutes. If Codex can't be asked, the skill folders are read directly (~/.agents/skills, ~/.codex/skills).
"""
import json
import pathlib
import re
import subprocess
import threading
import time
from typing import IO, Any

_cache: dict[str, Any] = {}
_lock = threading.Lock()
TTL = 600
HOME = pathlib.Path.home()
ROOTS = [HOME / ".agents" / "skills", HOME / ".codex" / "skills", HOME / ".codex" / "skills" / ".system"]


def _from_app_server(codex, cwd, timeout=40):
    p = subprocess.Popen([codex, "app-server"], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    p_in: IO[str] = p.stdin  # type: ignore[assignment]   # both are pipes (PIPE above)
    p_out: IO[str] = p.stdout  # type: ignore[assignment]
    killer = threading.Timer(timeout, p.kill)
    killer.start()
    try:
        def send(o):
            p_in.write(json.dumps(o) + "\n")
            p_in.flush()

        def wait(i):
            for line in p_out:
                try:
                    m = json.loads(line)
                except Exception:
                    continue
                if m.get("id") == i and "method" not in m:
                    return m
            raise RuntimeError("codex app-server ended")
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "board", "title": "the board", "version": "1"}}})
        wait(1)
        send({"jsonrpc": "2.0", "method": "initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "skills/list", "params": {"cwds": [cwd]}})
        r = wait(2)
        out = []
        for entry in (r.get("result") or {}).get("data") or []:
            for s in entry.get("skills") or []:
                if s.get("enabled", True) and s.get("name") and s.get("path"):
                    out.append({"name": s["name"], "description": s.get("description") or "", "path": s["path"]})
        if not out:
            raise RuntimeError("no skills")
        return out
    finally:
        killer.cancel()
        try:
            p.kill()
        except Exception:
            pass


def _from_folders(cwd):
    out, seen = [], set()
    for root in [pathlib.Path(cwd) / ".agents" / "skills", *ROOTS]:
        if not root.is_dir():
            continue
        for f in sorted(root.glob("*/SKILL.md")):
            try:
                head = f.read_text(encoding="utf-8", errors="replace")[:4000]
            except Exception:
                continue
            fm = re.match(r"(?s)^---\s*\n(.*?)\n---", head)
            meta = dict(re.findall(r"(?m)^(name|description):\s*(.+)$", fm.group(1))) if fm else {}
            name = (meta.get("name") or f.parent.name).strip().strip("'\"")
            if name in seen:
                continue
            seen.add(name)
            out.append({"name": name, "description": (meta.get("description") or "").strip().strip("'\""),
                        "path": str(f)})
    return out


def list_skills(codex, cwd):
    key = str(cwd)
    with _lock:
        hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    try:
        skills = _from_app_server(codex, key)
    except Exception:
        skills = _from_folders(key)
    skills.sort(key=lambda s: s["name"])
    with _lock:
        _cache[key] = (time.time(), skills)
    return skills


REF = re.compile(r"(?<![\w/\\:.$-])[/$]((?:[a-z0-9][\w-]*:)?[a-z0-9][\w.-]*)", re.I)


def find_refs(text, skills):
    """Skills named in the text as /name or $name (a plugin prefix like core:name also matches name)."""
    by = {s["name"].lower(): s for s in skills}
    out, seen = [], set()
    for m in REF.finditer(text or ""):
        name = m.group(1).rstrip(".").lower()
        s = by.get(name) or by.get(name.split(":", 1)[-1])
        if s and s["name"] not in seen:
            seen.add(s["name"])
            out.append({"name": s["name"], "path": s["path"]})
    return out
