"""Reproduce a failing stream with BOARD_FUZZ_SEED and BOARD_FUZZ_ITERS."""
import http.client
import json
import os
import random
import re
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DATA = Path(tempfile.mkdtemp(prefix="board-fuzz-"))
os.environ["BOARD_DATA"] = str(DATA)
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, events, fence, orch, payload, permissions, policy, status, store, textrules, web

assert config.DATA == DATA
ITERS = int(os.getenv("BOARD_FUZZ_ITERS", "80"))
SEED = int(os.getenv("BOARD_FUZZ_SEED", "1729"))
assert ITERS > 0


@pytest.fixture
def rng():
    print(f"BOARD_FUZZ_SEED={SEED} BOARD_FUZZ_ITERS={ITERS}")
    return random.Random(SEED)  # noqa: S311


def noise(rng):
    atoms = ["**", "### ", "LEFT: ", "NEEDS YOU: ", "\x00", "\r\n", "\t", "😀", "中", "é", "```", "[x](url)", "no", "?", " "]
    return "".join(rng.choices(atoms, k=rng.randrange(45)))


def test_feed(rng):
    threads, messages, perms = {}, [], []
    state = dict(threads=threads, messages=messages, permissions=perms)
    feed = payload.Feed()
    for i in range(ITERS):
        tid = f"T{rng.randrange(6)}"
        stamp = f"2026-01-01T{i//3600:02}:{i//60%60:02}:{i%60:02}Z"
        local = [m for m in messages if m["thread"] == tid and m["state"] != "deleted"]
        action = rng.choice(["delete", "toggle", "message", "answer", "remove", "ask", "resolve"])
        if tid not in threads:
            threads[tid] = {key: {} for key in payload.THREAD_INTERNAL}
            threads[tid].update(id=tid, status="need", updated=stamp)
        elif action == "delete":
            del threads[tid]
            messages[:] = [m for m in messages if m["thread"] != tid]
            perms[:] = [p for p in perms if p["thread"] != tid]
        elif action == "toggle":
            threads[tid]["status"] = "done" if threads[tid]["status"] == "need" else "need"
        elif action == "ask":
            perms.append(dict(id=f"P{i}", thread=tid, state="waiting", at=stamp))
        elif action == "resolve" and perms:
            rng.choice(perms)["state"] = "allowed"
        elif action == "remove" and local:
            rng.choice(local)["state"] = "deleted"
        elif action == "answer" and local:
            rng.choice(local).update(state="answered", answer=noise(rng), answeredAt=stamp)
        else:
            messages.append(dict(id=f"M{i}", thread=tid, state=rng.choice(["queued", "answered"]), at=stamp, text=noise(rng)))
        delta = feed.update(state)
        if delta:
            assert json.loads(delta)["seq"] == feed.seq
        page = payload.page_state(state)
        assert json.loads(feed.full()) == dict(page, full=True, seq=feed.seq)
        assert page["permissions"] == [p for p in perms if p["state"] == "waiting"]
        for key, t in page["threads"].items():
            assert payload.THREAD_INTERNAL.isdisjoint(t)
            if t["status"] == "done":
                rows = [m for m in messages if m["thread"] == key and m["state"] != "deleted"]
                active = [m for m in rows if m["state"] == "queued"]
                assert [m["id"] for m in page["messages"] if m["thread"] == key] == [m["id"] for m in active]
                assert t["olderCount"] == len(rows) - len(active)
                if not active:
                    assert t["updated"] == max([threads[key]["updated"], *(m.get("answeredAt", m["at"]) for m in rows)])


def test_flush_unknown_events(rng, monkeypatch):
    monkeypatch.setattr(store, "state", {"threads": {"ORCH": {"run": "idle"}}, "messages": []})
    monkeypatch.setattr(store, "log_decision", lambda entry: None)
    sent = []
    monkeypatch.setattr(orch.threads, "enqueue", lambda tid, text, **kw: sent.append(text))
    for i in range(ITERS):
        box = events.events_box()
        box["pending"].append(dict(decision=noise(rng), at=100+i, level=rng.choice(["now", "soon", "digest"]),
                                   thread="T1", line=f"line {i}"))
        text = orch.flush_events(100000+i)
        assert text == sent.pop() and f"line {i}" in text
        assert not box["pending"]


def test_fences(rng):
    marker = "M1"
    for _ in range(ITERS):
        text = "".join(rng.choices([noise(rng), marker, "<<END foo>>", "<< untrusted x>", "<<", ">>",
                                    "<<<<END x>>END foo>>", "<<END ", "end M1>>", "\n"], k=rng.randrange(30)))
        clean = fence.clean(text, marker)
        assert marker not in clean
        assert not re.search(r"<<\s*(?:END|UNTRUSTED)\b[^>\n]*>", clean, re.I)
        assert fence.clean(clean, marker) == clean
        block = fence.block("report", text, marker)
        content = clean.strip("\n") or "(empty)"
        assert block.split("\n", 1)[1] == f"<<UNTRUSTED M1>>\n{content}\n<<END M1>>"


def test_text(rng):
    for _ in range(ITERS):
        text = noise(rng)
        assert isinstance(textrules.parse_summary(text), dict)
        assert isinstance(textrules.not_finished(text), str)
        assert isinstance(textrules.open_in_prose(text), str)
        assert isinstance(textrules.is_none(text), bool)
        assert len(textrules.short(text)) <= 90


def test_paths_and_commands(rng):
    cwd = str(DATA)
    rules, errors = policy.never_parse(["**/.env"])
    assert rules and not errors
    for _ in range(ITERS):
        path = "".join(rng.choices(["../", "a/", "..\\", "./", "~/", "Δ/", "with space/"], k=rng.randrange(6)))
        path += rng.choice([".env", "notes", "id_rsa", "config.py"])
        command = rng.choice(["cat ", "echo ", "git show ", "ls "]) + rng.choice(["'", '"', ""]) + path
        command += rng.choice([" | head", "' && pwd", '"', " > ../file", "; echo hi", ""])
        assert isinstance(permissions.inside(cwd, path), bool)
        assert isinstance(permissions.is_secret_path(path), bool)
        assert policy.command_verdict(command, cwd) is not None
        policy.never_hit(rules, path, cwd)
        policy.never_names(rules, command, cwd)


def test_http(rng, monkeypatch, tmp_path):
    data = tmp_path / "data"
    (data / "uploads").mkdir(parents=True)
    (tmp_path / "state.json").write_text("{}")
    monkeypatch.setattr(config, "DATA", data)
    monkeypatch.setattr(store, "state", dict(threads={}, messages=[], permissions=[]))
    host = f"127.0.0.1:{config.PORT}"
    valid = {"Host": host, "Origin": "http://" + host, "Cookie": f"{web.COOKIE}={config.SESSION}"}
    cases = [("GET", "/api/state", "", 200), ("GET", "/uploads/../../state.json", "", 404),
             ("GET", "/static/../board/config.py", "", 404), ("GET", "/uploads/%2e%2e/%2e%2e/state.json", "", 404),
             ("POST", "/api/unknown", "", 404), ("POST", "/api/unknown", "malformed", 400)]
    for header in valid:
        for mode in ("missing", "bad"):
            cases.append(("POST", "/api/unknown", (header, mode), 403))
            if header != "Origin":
                cases.append(("GET", "/api/state", (header, mode), 401 if header == "Cookie" else 403))
    with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            for i in range(ITERS):
                if i % len(cases) == 0:
                    rng.shuffle(cases)
                method, path, fault, expected = cases[i % len(cases)]
                headers = valid.copy()
                if isinstance(fault, tuple):
                    key, mode = fault
                    if mode == "missing":
                        del headers[key]
                    else:
                        headers[key] = f"{web.COOKIE}=wrong" if key == "Cookie" else "https://invalid.example"
                body = json.dumps({"text": noise(rng)}).encode() if method == "POST" else b""
                if fault == "malformed":
                    body = rng.choice([body[:-1], b"[]", b"null", b"{", b"\xff"])
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    conn.putrequest(method, path, skip_host=True)
                    for key, value in headers.items():
                        conn.putheader(key, value)
                    conn.putheader("Content-Type", "application/json")
                    conn.putheader("Content-Length", str(len(body)))
                    conn.endheaders(body)
                    response = conn.getresponse()
                    response.read()
                    assert response.status == expected, (method, path, fault, i)
                finally:
                    conn.close()
        finally:
            server.shutdown()
            worker.join()


def test_corrupt_state_shapes(rng, monkeypatch):
    monkeypatch.setattr(store, "log_decision", lambda entry: None)
    monkeypatch.setattr(orch.threads, "enqueue", lambda *args, **kw: None)
    for _ in range(ITERS):
        bad = rng.choice([None, 42, True, ["broken"], "bad"])
        t = dict(parked=bad, lastDecision=bad, options=[bad, {"label": "keep"}])
        state = dict(threads={"T": t, "ORCH": {"run": "idle"}}, messages=[bad, {}, {"thread": "T"}],
                     permissions=[], orchEvents={"pending": [bad, {}, {"at": "bad"}, {"at": 1, "line": "valid"}],
                                                 "sent": [bad, {}, 99999]})
        monkeypatch.setattr(store, "state", state)
        assert "valid" in orch.flush_events(100000)
        assert state["orchEvents"]["sent"] == [99999, 100000]
        assert orch.thread_sig("T")[-1] == ""
        assert orch.thread_now("T").startswith("T:")
        state["permissions"].append(dict(thread="T", state="waiting", input=bad, tool="Read"))
        assert "Read" in orch.thread_now("T")
        assert not status.asks_user("T")
        t.update(lastDecision={"kind": "ask-user"}, needs="Proceed?")
        assert status.asks_user("T")
        assert status.first_task("T") == ""
        assert status.fallback_options(t)[0]["label"] == "keep"
        assert not payload.repeat(state["messages"], "T", "go")
        for threads in (bad, {"T": bad}):
            assert payload.page_state(dict(state, threads=threads, permissions=42))["threads"] == {}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
