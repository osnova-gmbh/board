"""Owner-operated recurring checklists. Each trigger snapshots the next run's plan."""
import json
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Any

from . import config


def _text(value: object, limit: int = 120) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Enter between 1 and {limit} characters")
    return value.strip()


def _change(db: sqlite3.Connection, body: dict[str, Any]) -> str | None:
    action = body.get("action")
    if action == "create":
        stations = body.get("stations")
        if not isinstance(stations, list) or not 1 <= len(stations) <= 50:
            raise ValueError("Provide 1 to 50 ordered stations")
        route = dict(id=uuid.uuid4().hex, name=_text(body.get("name")),
                     stations=[_text(s) for s in stations], paused=False, feedback="", runs=[])
        db.execute("INSERT INTO routes VALUES (?, ?)", (route["id"], json.dumps(route)))
        return str(route["id"])

    key = _text(body.get("id"))
    row = db.execute("SELECT payload FROM routes WHERE id=?", (key,)).fetchone()
    if not row:
        raise KeyError(key)
    route = json.loads(row[0])
    runs = route["runs"]
    current = runs[0] if runs and not runs[0].get("finished") else None
    if action in ("pause", "resume"):
        route["paused"] = action == "pause"
    elif action == "adapt":
        route["feedback"] = _text(body.get("feedback"), 2000)
    elif action == "trigger":
        if current or route["paused"]:
            raise ValueError("Route is paused or already running")
        runs.insert(0, dict(id=uuid.uuid4().hex, started=time.time(), completed=0,
                            feedback=route["feedback"]))
        route["feedback"] = ""
        del runs[50:]
    elif action == "advance":
        if (route["paused"] or not current or body.get("run") != current["id"]
                or body.get("station") != current["completed"]):
            raise ValueError("Refresh before advancing this station")
        current["completed"] += 1
        if current["completed"] == len(route["stations"]):
            current["finished"] = time.time()
    else:
        raise ValueError("Unknown route action")
    db.execute("UPDATE routes SET payload=? WHERE id=?", (json.dumps(route), key))
    return None


def view(body: dict[str, Any] | None = None) -> dict[str, Any]:
    with closing(sqlite3.connect(config.DATA / "routes.sqlite", timeout=0.25)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS routes (id TEXT PRIMARY KEY, payload TEXT)")
        created_id = None
        if body is not None:
            db.execute("BEGIN IMMEDIATE")
            created_id = _change(db, body)
        rows = db.execute("SELECT payload FROM routes ORDER BY rowid")
        result: dict[str, Any] = {"routes": [json.loads(row[0]) for row in rows]}
        if created_id:
            result["createdId"] = created_id
        return result
