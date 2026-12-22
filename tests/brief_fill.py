"""A test's /api/threads/new body as a full brief (board/brief.py): the fields a test leaves out because it is about
something else get the values an orchestrator would give for ordinary work (a title from the first line, the board's
default engine, size small, this PC). A test about one of these fields gives it itself."""
from typing import Any


def fill(body: dict[str, Any]) -> dict[str, Any]:
    from board import agents, threads              # the board the calling test file loaded, on its own BOARD_DATA
    out = dict(body)
    out.setdefault("title", threads.title_from(str(out.get("first_message") or "")) or "a test thread")
    out.setdefault("engine", agents.threads_engine())
    out.setdefault("size", "small")
    out.setdefault("cloud", False)
    return out


def fill_if_new(path: str, body: Any) -> Any:
    """fill() for a POST to /api/threads/new; any other body as it is."""
    return fill(body) if path == "/api/threads/new" and isinstance(body, dict) else body
