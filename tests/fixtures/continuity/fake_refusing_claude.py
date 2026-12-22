"""fake_claude.py for an account that refuses some models. Two more controls:
  refuse_models   {"<model>": "<what Claude Code or the API says>"}
  refuse_in_turn  true: the cloud makes the session, and its turn on the task ends with the refusal; without it the
                  cloud answers the creation itself with HTTP 400
A local run on such a model ends as Claude Code does: an error result with the notice."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fake_claude as fake

answer, turn = fake.trigger_answer, fake.plan_turn


def refusals():
    return fake.ctl().get("refuse_models") or {}


def session_context(inp):
    return inp["body"]["job_config"]["ccr"]["session_context"]


def trigger_answer(c, inp, direct=False):
    if inp.get("action") != "create":
        return answer(c, inp, direct)
    model = session_context(inp)["model"]
    fake.record(c, "cloud-create", "", model=model)
    if model in refusals() and not c.get("refuse_in_turn"):
        return 400, json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                                                           "message": refusals()[model]}}), None
    status, body, lines = answer(c, inp, direct)
    sid = "session_" + json.loads(body)["trigger"]["id"].split("_", 1)[1]
    fake.save_session(c, sid, dict(fake.load_session(c, sid), model=model))
    return status, body, lines


def plan_turn(c, sid, text, start):
    s = fake.load_session(c, sid)
    if s.get("model") not in refusals():
        turn(c, sid, text, start)
        return
    s["events"] += [[start, "user", text],
                    [start + 1, "result", "success is_error=true — " + refusals()[s["model"]]]]
    fake.save_session(c, sid, s)


def refused_run(notice):
    first = sys.stdin.readline() if "--input-format" in sys.argv else sys.stdin.read()
    asked = json.loads(first) if "--input-format" in sys.argv else {}
    fake.record(fake.ctl(), "run", first[:2000], model=fake.arg("--model"))
    fake.out({"type": "system", "subtype": "init", "session_id": "fake-refused", "model": fake.arg("--model")})
    fake.out({"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "result": notice,
              "session_id": "fake-refused", "total_cost_usd": 0.0, "user_message_uuids": [asked.get("uuid")]})
    for _ in sys.stdin:                  # like Claude Code: it waits until the runner closes its input
        pass


def refused_call(notice):
    fake.record(fake.ctl(), "json", sys.stdin.read()[:4000], model=fake.arg("--model"))
    fake.out({"type": "result", "subtype": "success", "is_error": True, "result": notice, "total_cost_usd": 0.0})


fake.trigger_answer, fake.plan_turn = trigger_answer, plan_turn
said = refusals().get(fake.arg("--model") or "")
if said and "stream-json" in sys.argv:
    refused_run(said)
elif said and "json" in sys.argv:
    refused_call(said)
else:
    fake.main()
