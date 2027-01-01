"""Deep app links: the page's clean hash routes, ``#app/<app>/<tab>``, and the buttons that carry one.

The page (static/board.js, "app router") opens the app and tab a link names, so a button on a thread can drop the user
straight into a view (``#app/stats/morning-report``) with no pop-up. ROUTES here must name the same apps and tabs as
the router's table in the page; tests/test_deeplinks.py compares the two. Pure functions on plain values, no state, no
locks and no I/O, so any thread may call them.
"""
import re
from typing import Any

# app -> its tabs, the first being the default when a link names only the app.
ROUTES: dict[str, tuple[str, ...]] = {
    "boards": ("all",),
    "threads": ("needs", "working", "paused", "waiting", "done", "all"),
    "stats": ("overview", "morning-report"),
    "settings": ("runs", "reviews", "limits", "decisions", "plugins", "appearance"),
}
PREFIX = "#app/"
_PART = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

MORNING_REPORT = PREFIX + "stats/morning-report"


def parse(link: Any) -> tuple[str, str] | None:
    """(app, tab) of a deep link, or None when it is not one the page can open. A link with only an app opens its first tab."""
    if not isinstance(link, str) or len(link) > 80 or not link.startswith(PREFIX):
        return None
    parts = link[len(PREFIX):].strip("/").split("/")
    if not 1 <= len(parts) <= 2 or not all(_PART.match(p) for p in parts):
        return None
    app = parts[0]
    tabs = ROUTES.get(app)
    if not tabs:
        return None
    tab = parts[1] if len(parts) == 2 else tabs[0]
    return (app, tab) if tab in tabs else None


def link(app: str, tab: str = "") -> str:
    """The canonical deep link of an app and tab; ValueError for a route the page does not have."""
    tabs = ROUTES.get(app)
    if not tabs or (tab and tab not in tabs):
        raise ValueError(f"no such app route: {app}/{tab}")
    return f"{PREFIX}{app}/{tab or tabs[0]}"


def clean(option: dict[str, Any]) -> dict[str, Any]:
    """A copy of a button with its ``deep_link`` made canonical, or removed when it names no route the page has."""
    out = dict(option)
    if "deep_link" in out:
        route = parse(out["deep_link"])
        if route:
            out["deep_link"] = link(*route)
        else:
            del out["deep_link"]
    return out


def option(label: str, target: str, *, rec: bool = True) -> dict[str, Any]:
    """A button that opens a route in the page instead of sending a message. ``text`` stays the button's tooltip and the
    fallback for a client that cannot navigate; the page never sends it for a deep link."""
    route = parse(target)
    if not route:
        raise ValueError(f"not a deep link: {target!r}")
    return {"label": label, "text": f"Open {route[0]} / {route[1]}", "rec": rec, "_board": True, "deep_link": link(*route)}
