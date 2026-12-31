"""Deterministic legacy replay: the projection must not drive or mutate a thread."""
import copy
import itertools
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
from dataclasses import FrozenInstanceError, asdict

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-stops-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[name]
from board import config, holds, limits, orch, payload, probes, reviewgate, reviews, rounds, runs, startwhen, status, stops, store, waits
assert config.DATA == TMP

NOW = 1797206400  # 2026-12-14T00:00:00Z
PAST = "2026-12-13T00:00:00Z"
FUTURE = "2026-12-15T00:00:00Z"
FLAGS = {
    "hold": {"by": "orchestrator", "at": PAST, "why": "kept for judge"},
    "parked": {"on": "outside", "at": PAST, "note": "external report"},
    "handoff": {"item": "route the unresolved work", "at": PAST},
    "waitFor": {"text": "T1 closes", "at": PAST},
    "startWhen": {"text": "bootstrap passes", "at": PAST},
    "snoozeUntil": FUTURE,
    "pendingAsk": {"q": "Deploy to production?", "at": PAST},
}


def test_all_legacy_flag_combinations_are_read_only():
    for bits in itertools.product((False, True), repeat=len(FLAGS)):
        t = {"status": "need", **{k: copy.deepcopy(v) for (k, v), on in zip(FLAGS.items(), bits, strict=True) if on}}
        before = copy.deepcopy(t)
        # Independent precedence matrix, including the historic four-stop chain.
        for now in (NOW, NOW + 86400, NOW + 3 * 86400):
            expected = next((block for key, block in (("handoff", "needs"), ("hold", "hold"),
                             ("startWhen", "wait"), ("waitFor", "wait"),
                             ("snoozeUntil", "hold"), ("parked", "wait"), ("pendingAsk", "needs"))
                             if t.get(key) and (key != "snoozeUntil" or now < NOW + 86400)), "needs")
            value = stops.effective_state(t, now)
            assert value.blocker == expected
            assert value == stops.effective_state(t, now)
            assert t == before
            assert set(asdict(value)) == {"state", "blocker", "kind", "owner", "until", "since", "why"}


@pytest.mark.parametrize(("t", "blocker", "kind", "owner"), [
    ({"status": "done", **FLAGS}, "", "", ""),
    ({"limit": {"rest": "stuck", "until": PAST}}, "rest", "stuck", "board"),
    ({"limit": {"until": FUTURE}}, "rest", "usage-limit", "board"),
    ({"hold": {"by": "user"}}, "hold", "hold", "user"),
    ({"startWhen": {"text": "T1", "blocked": "T1 discarded"}}, "needs", "start", "user"),
    ({"complete": True}, "needs", "accept", "user"),
    ({"needs": "choose the account"}, "needs", "question", "user"),
    ({"parked": {"on": "you", "note": "answer"}}, "needs", "park", "user"),
    ({"parked": {"on": "report", "note": "review"}}, "needs", "park", "user"),
    ({"waitingReview": "R1"}, "wait", "review", "board"),
    ({"waitingProbe": "P1"}, "wait", "probe", "board"),
    ({"handoff": {"item": "review"}, "reviewLimit": {"count": 3}}, "needs", "review-limit", "orchestrator"),
    ({"hold": True, "waitFor": "invalid", "parked": []}, "needs", "idle", "user"),
])
def test_mapping(t, blocker, kind, owner):
    value = stops.effective_state(t, NOW)
    assert (value.blocker, value.kind, value.owner) == (blocker, kind, owner)


@pytest.mark.parametrize("fact", ["running", "deciding", "summarizing", "queued", "permission"])
def test_activity_and_card_precedence(fact):
    facts = stops.Facts(**{fact: True}, watchdog_at=FUTURE)
    value = stops.effective_state(FLAGS, NOW, facts)
    assert value.kind == ("permission" if fact == "permission" else "activity")
    assert stops.effective_state({"status": "done"}, NOW, facts).state == "done"
    with pytest.raises(FrozenInstanceError):
        value.kind = "changed"


def test_no_new_expiry_policy():
    t = {"hold": FLAGS["hold"]}
    assert stops.effective_state(t, NOW).until == ""
    assert stops.effective_state(t, NOW) == stops.effective_state(t, NOW + 30 * 86400)
    for now, expected in ((NOW, "hold"), (NOW + 86400, "needs"), (NOW + 86401, "needs")):
        assert stops.effective_state({"snoozeUntil": FUTURE}, now).blocker == expected
    assert stops.effective_state({"limit": {"rest": "stuck", "until": PAST}}, NOW).blocker == "rest"


def legacy_read(t, now):
    return {"rounds": rounds.thread_items("T2", t, now), "orch": orch.thread_now("T2")}


def test_replay_preserves_consumers_and_disk(monkeypatch):
    # Golden results were recorded from origin/main aa80bb7, without the projection.
    fixtures = json.loads((pathlib.Path(__file__).parent / "fixtures" / "stop_replay.json").read_text())
    # Apply only the independently recorded T606 handoff-round deltas.
    delta = json.loads((pathlib.Path(__file__).parent / "fixtures" / "stop_replay_t606.json").read_text())
    assert {row["case"] for row in delta["overrides"]} == {24, 25, 26}
    for row in delta["overrides"]:
        assert row["legacy"]["orch"] == fixtures[row["case"]]["legacy"]["orch"]
        assert row["legacy"]["rounds"][0][0] == "handoff"
        fixtures[row["case"]]["legacy"] = row["legacy"]
    # Golden wording was captured on 15 Dec in UTC. Freeze no-argument localtime
    # too: patching time.time does not freeze the C clock used by localtime().
    monkeypatch.setattr(orch.time, "localtime", lambda seconds=None: time.gmtime(
        NOW + 86400 if seconds is None else seconds))
    for case in fixtures:
        t = copy.deepcopy(case["thread"])
        if t.get("held"):
            # Legacy dead `held` flag is normalized on read to a standard user stop-hold; skip raw un-normalized replay.
            stops.normalize_thread(t, now_iso=PAST)
            assert "held" not in t and t["hold"]["legacyProposal"] is True
            assert stops.effective_state(t, case["now"]).blocker == "hold"
            continue
        store.state = {"threads": {"T2": t}, "messages": [], "permissions": []}
        store.procs.clear()
        monkeypatch.setattr(orch.time, "time", lambda at=case["now"]: at)
        before = copy.deepcopy(store.state)
        disk = TMP / "replay.json"
        disk.write_text(json.dumps(before))
        original = disk.read_bytes()
        expected = case["legacy"]
        assert json.loads(json.dumps(legacy_read(t, case["now"]))) == expected
        page = payload.page_state(store.state)
        assert page["threads"]["T2"]["effective"] == asdict(stops.effective_state(t, case["now"]))
        # Even if the observation is handed back to legacy readers, their behavior is unchanged.
        observed = {**t, "effective": page["threads"]["T2"]["effective"]}
        store.state["threads"]["T2"] = observed
        assert json.loads(json.dumps(legacy_read(observed, case["now"]))) == expected
        store.state["threads"]["T2"] = t
        assert store.state == before
        assert disk.read_bytes() == original


@pytest.mark.parametrize(("thread", "messages", "permissions", "kind", "tab"), [
    ({"run": "running"}, [], [], "activity", "working"),
    ({"deciding": True}, [], [], "activity", "working"),
    ({"needAfterSummary": "m1"}, [], [], "activity", "need"),
    ({}, [{"id": "m1", "thread": "T2", "state": "queued"}], [], "activity", "working"),
    ({}, [{"id": "m1", "thread": "T2", "state": "running"}], [], "activity", "working"),
    ({"hold": {"by": "orchestrator", "why": "paused"}},
     [{"id": "m1", "thread": "T2", "state": "queued"}], [], "hold", "paused"),
    ({"pendingAsk": {"q": "Deploy to production?", "at": PAST}}, [], [], "pending-ask", "need"),
    ({"run": "running"}, [], [{"id": "p1", "thread": "T2", "state": "waiting"}], "permission", "need"),
    ({}, [], [{"id": "p1", "thread": "OTHER", "state": "waiting"}], "idle", "need"),
    ({}, [], [{"id": "p1", "thread": "T2", "state": "allowed"}], "idle", "need"),
    ({"status": "done", "run": "running"}, [], [], "", "working"),
])
def test_page_projection_preserves_legacy_payload(thread, messages, permissions, kind, tab):
    state = {"threads": {"T2": {"id": "T2", **thread}}, "messages": messages, "permissions": permissions}
    original = copy.deepcopy(state)
    page = payload.page_state(state)
    effective = page["threads"]["T2"].pop("effective")
    assert effective["kind"] == kind
    assert page == {"threads": {"T2": {**state["threads"]["T2"], "olderCount": 0, "autoAllowed": 0, "tab": tab}},
                    "messages": messages, "permissions": [p for p in permissions if p["state"] == "waiting"],
                    "batches": {}, "alwaysAllowed": {}}
    assert state == original


@pytest.mark.parametrize("setter", ["hold", "wait", "start"])
def test_projection_of_real_setter_records(setter):
    t = {"id": "T2", "status": "need"}
    store.state = {"threads": {"T2": t}, "messages": [], "permissions": []}
    store.procs.clear()
    with store.lock:
        if setter == "hold":
            holds.put("T2", t, "kept for judge", "orchestrator")
            record = t["hold"]
        elif setter == "wait":
            waits.put("T2", t, [{"thread": "T1", "is": "done"}], "continue", "orchestrator")
            record = t["waitFor"]
        else:
            startwhen.put(t, [{"thread": "T1", "is": "done"}], "user")
            record = t["startWhen"]
        original = copy.deepcopy(t)
        value = stops.effective_state(t, NOW)
        assert value.blocker == ("hold" if setter == "hold" else "wait")
        assert value.since == record.get("at", record.get("set"))
        assert value.why == record.get("why", record.get("text"))
        assert value.until == ""
        assert t == original


@pytest.mark.parametrize("stop", ["startWhen", "hold", "none"])
@pytest.mark.parametrize("message_state", ["pending", "queued", "running", "steering", "intake"])
def test_real_messages_respect_dispatch_barriers(stop, message_state):
    t = {"id": "T2", "status": "need"}
    if stop == "startWhen":
        startwhen.put(t, [{"at": "2099-01-01T00:00:00Z"}], "user")
    elif stop == "hold":
        t["hold"] = {"by": "user", "at": PAST}
    message = startwhen.pending_message("T2", "real waiting turn")
    message["state"] = message_state
    state = {"threads": {"T2": t}, "messages": [message], "permissions": []}
    before = copy.deepcopy(state)
    observed = payload.page_state(state)["threads"]["T2"]["effective"]
    active = message_state in ("running", "steering", "intake") or (message_state == "queued" and stop == "none")
    expected = "activity" if active else {"startWhen": "start", "hold": "hold", "none": "idle"}[stop]
    assert observed["kind"] == expected
    assert state == before


def test_legacy_deciding_note_is_activity():
    t = {"id": "T2", "needs": status.DECIDING_NOTE}
    state = {"threads": {"T2": t}, "messages": [], "permissions": []}
    assert payload.page_state(state)["threads"]["T2"]["effective"]["kind"] == "activity"


@pytest.mark.parametrize("ground", [None, {"on": "you"}, {"on": "report"}, {"on": "outside"}])
def test_real_park_retains_ground_and_clock(ground):
    t = {"id": "T2", "status": "need"}
    message = {"id": "m1", "thread": "T2", "state": "answered", "answer": "unfinished", "summary": "unfinished"}
    store.state = {"threads": {"T2": t}, "messages": [message], "permissions": []}
    store.procs.clear()
    with store.lock:
        assert status.park("T2", t, message, "external report", ground=ground, ask=True)
    before = copy.deepcopy(store.state)
    value = payload.page_state(store.state)["threads"]["T2"]["effective"]
    assert value["kind"] == "park"
    assert value["since"] == t["parked"]["at"]
    assert value["owner"] == ("board" if ground and ground["on"] == "outside" else "user")
    assert store.state == before


@pytest.mark.parametrize("child_kind", ["probe", "review"])
@pytest.mark.parametrize("overlap", [{"needs": "old question"}, {"complete": True},
                                    {"parked": {"on": "you", "note": "old park", "at": PAST}},
                                    {"snoozeUntil": "2099-01-01T00:00:00Z"}])
def test_real_child_setters_project_wait_before_stale_parent_fields(tmp_path, monkeypatch, child_kind, overlap):
    t = {"id": "T2", "title": "parent", "status": "need", "cwd": str(tmp_path),
         "run": "idle", "engine": "claude", **copy.deepcopy(overlap)}
    message = {"id": "m1", "thread": "T2", "state": "answered", "answer": "work", "summary": "work"}
    store.state = {"threads": {"T2": t}, "messages": [message], "permissions": []}
    store.procs.clear()
    launched = []
    # Only the external provider launch is intercepted. Parent/child setters,
    # snapshot, payload and persistence all execute their real implementations.
    monkeypatch.setattr(runs, "start_run", lambda tid, msg: launched.append(tid))
    if child_kind == "probe":
        child = probes.start_probe("T2", t, {"title": "check", "question": "inspect only"}, tmp_path, "verify")
        assert t["needs"] == f"waiting for probe {child}"
    else:
        child = reviews.spawn_review("T2", message, "quality")
    assert launched == [child]
    assert child in store.state["threads"]
    assert t["waitingProbe" if child_kind == "probe" else "waitingReview"] == child
    with store.lock:
        store.save_and_push()
    before = copy.deepcopy(store.state)
    assert not (config.DATA / "state.json").exists()

    def saved_database():
        database = sqlite3.connect((config.DATA / "board.db").as_uri() + "?mode=ro", uri=True)
        try:
            return tuple(database.iterdump())
        finally:
            database.close()

    saved = saved_database()
    value = payload.page_state(store.state)["threads"]["T2"]["effective"]
    assert (value["blocker"], value["kind"], value["owner"]) == ("wait", child_kind, "board")
    assert child in value["why"]
    assert store.state == before
    assert not (config.DATA / "state.json").exists()
    assert saved_database() == saved


@pytest.mark.parametrize("setter", ["usage", "rest", "review-limit"])
def test_real_limit_records_explain_reason_and_clock(setter):
    t = {"id": "T2", "status": "need"}
    message = {"id": "m1", "thread": "T2", "state": "answered", "answer": "work"}
    store.state = {"threads": {"T2": t}, "messages": [message], "permissions": []}
    store.procs.clear()
    with store.lock:
        if setter == "usage":
            limits.hold("T2", t, message, "run", "unknown time")
        elif setter == "rest":
            limits.rest("T2", t, message, NOW + 600, "engine", "engine failed", event=False)
        else:
            reviewgate.mark_limit(t, "quality")
    before = copy.deepcopy(store.state)
    value = stops.effective_state(t, NOW)
    record = t["reviewLimit" if setter == "review-limit" else "limit"]
    assert value.since == record["at"]
    assert value.why
    assert value.kind == {"usage": "usage-limit", "rest": "engine", "review-limit": "review-limit"}[setter]
    assert value.owner == ("orchestrator" if setter == "review-limit" else "board")
    assert value.until == record.get("until", "")
    assert store.state == before
