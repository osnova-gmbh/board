"""Pure text helpers the engine code shares: a short line, a tool call in plain words, Codex's "try again at" time.
No board imports. board/textrules.py re-exports these under their old names."""
import pathlib

from . import wording

__all__ = ["describe_tool", "short", "usage_limit_at"]


def short(x, n=90):
    x = " ".join(str(x or "").split())
    return x if len(x) <= n else x[:n - 1] + "…"


def describe_tool(c):
    """What the agent is doing, in plain words, for the live view."""
    name, i = c.get("name") or "", c.get("input") or {}
    fn = lambda k="file_path": pathlib.Path(str(i.get(k) or i.get("notebook_path") or "")).name or "a file"
    if name in ("Bash", "PowerShell", "BashOutput"):
        return "running: " + short(i.get("description") or i.get("command") or "a command")
    if name in ("Read", "NotebookRead"):
        return "reading " + fn()
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return "changing " + fn()
    if name == "Write":
        return "writing " + fn()
    if name in ("Grep", "Glob"):
        return "searching for " + short(i.get("pattern"), 60)
    if name == "WebSearch":
        return "searching the web for " + short(i.get("query"), 60)
    if name == "WebFetch":
        return "reading " + short(i.get("url"), 70)
    if name in ("Task", "Agent"):
        return "handing off: " + short(i.get("description") or "a sub-task", 60)
    if name == "TodoWrite":
        return "updating its to-do list"
    return "thinking…"


def usage_limit_at(text: str) -> str:
    """The 'try again at ...' time from Codex's usage-limit error in text, else ''."""
    m = wording.CODEX_TRY_AGAIN.findall(text or "")
    return m[-1] if m else ""
