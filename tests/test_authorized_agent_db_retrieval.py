"""Scoped context reads over a real loopback connection."""
from contextlib import closing
import http.client
import json
import os
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

DATA = Path(tempfile.mkdtemp())
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, result_cards, store, web

assert config.DATA == DATA


def test_scoped_context():
    with store.lock:
        kept = {k: store.state[k] for k in ("threads", "messages") if k in store.state}
    try:
        _scoped_context()
    finally:                              # later test modules share this store: leave it as it was found
        with store.lock:
            for k in ("threads", "messages"):
                store.state.pop(k, None)
            store.state.update(kept)


def _scoped_context():
    with store.lock:
        store.state.update(threads={"T1": {"id": "T1", "engine": "code", "secret": "hidden"},
                                    "T2": {"id": "T2"}},
                           messages=[{"thread": "T1", "text": "hello"},
                                     {"thread": "T2", "text": "hidden"}])
    for tid, number in (("T1", 1), ("T2", 2)):
        card = result_cards.build_from_turn(tid, {"pr": {"repo": "org/project", "number": number}},
                                            {"id": tid, "state": "answered", "answer": "done"})
        result_cards.persist_card(card)
    token = web.issue_agent_read_token("T1")
    with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()

        def read(path, credential=token):
            headers = {"Host": next(iter(web.HOSTS))}
            if credential:
                headers[web.AGENT_HEADER] = credential
            with closing(http.client.HTTPConnection(*server.server_address, timeout=5)) as conn:
                conn.request("GET", path, headers=headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())

        try:
            context = "/api/agent/context"
            status, data = read(context)
            assert status == 200
            assert data["messages"] == [{"text": "hello"}]
            assert data["artifacts"] == [{"card": data["artifacts"][0]["card"], "kind": "pr", "label": "PR #1 (org/project)"}]
            assert data["route"] == {"engine": "code"}
            assert "hidden" not in json.dumps(data)
            for path in (context + "?thread=T2", "/api/messages?thread=T2", "/api/settings",
                         "/api/secrets", "/api/keyhole/credentials", "/api/admin"):
                assert read(path)[0] == 403
            assert read(context, "")[0] == 401
            logged = len(store.recent_decisions("BOARD", 50))
            for i in range(20):                 # a local process guessing tokens never grows the decision log
                assert read(context, f"{token}x{i}")[0] == 401
            assert len(store.recent_decisions("BOARD", 50)) == logged
            assert any(d.get("decision") == "agent-context" for d in store.recent_decisions("T1", 50))
            with store.lock:
                store.state["threads"]["T1"]["capability_profile"] = "review"
            assert read(context)[0] == 403
        finally:
            server.shutdown()
            worker.join()
