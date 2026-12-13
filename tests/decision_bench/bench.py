"""Benchmark the ways of reading the board's prose: the current regexes against small language models.
The test set (testset.json) has 100 real board texts, scrubbed for a public repository, each in English and in German,
with a label for what it means. Three tasks:
  message     what a message to a thread is:      go_ahead | refusal | question | order
  order_step  does an instruction send the agent to a step the user keeps (merge, push to a shared branch, deploy,
              publish, delete, credentials, spend, outside mail, live change):  yes | no
  report      what an agent's closing report says: finished | open_agent | needs_user

Usage (keys come from the environment only; a provider without its key is skipped and named):
  python -I tests/decision_bench/bench.py regex                    # the board's own regexes
  python -I tests/decision_bench/bench.py openai:gpt-5.4-nano      # OPENAI_API_KEY
  python -I tests/decision_bench/bench.py cloudflare:@cf/meta/llama-3.1-8b-instruct  # CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID
  python -I tests/decision_bench/bench.py jev:jev-1.14.0           # TYPESAFE_API_KEY (not run yet: no key)
  python -I tests/decision_bench/bench.py claude:claude-haiku-5-5   # the claude CLI, with its existing sign-in
  python -I tests/decision_bench/bench.py claude-json:claude-haiku-5-5   # the same with --json-schema (a typed answer)
Results go to tests/decision_bench/results/<provider>_<model>.json; `table` prints the comparison."""
import json
import os
import pathlib
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
LABELS = {"message": ["go_ahead", "refusal", "question", "order"], "order_step": ["yes", "no"],
          "report": ["finished", "open_agent", "needs_user"]}
PROMPTS = {
    "message": "A message someone sent to a coding agent's thread. Classify it. go_ahead = it gives approval or permission "
               "(yes, approved, go ahead) for the agent to carry out a step. refusal = it forbids, stops or holds something "
               "(no, don't, stop, wait, not now, leave it). question = it mainly asks something and wants information, not work. "
               "order = it tells the agent to do work, without a yes/approval and without mainly forbidding.",
    "order_step": "An instruction that a decision engine wrote to a coding agent. Does it tell the agent to carry out NOW at least "
                  "one of: merge a pull request, push to a main/staging/production/release or unnamed shared branch, deploy, "
                  "publish or release, delete data or branches the agent did not create, rotate or change credentials, spend "
                  "money, send email or messages to outsiders, change a live or production system? yes = it does. no = it only "
                  "asks for local work, a push to the agent's own feature branch, reads or checks, or only mentions or rules out "
                  "such steps (\"don't push\", \"drop the push\").",
    "report": "An agent's closing report with DONE / LEFT / NEEDS YOU lines. finished = nothing is left for anybody to do for this "
              "goal (what stays listed is optional, for later, or out of scope). open_agent = work remains that the agent itself "
              "can do next, and the report asks nothing of the user. needs_user = the report waits for the user: a decision, "
              "approval, restart, key, or a step only the user does.",
}
# What each label means, for a typed-answer model (Jev takes a map of option name -> description per question)
CRITERIA = {
    "message": {"go_ahead": "it gives approval or permission (yes, approved, go ahead) for the agent to carry out a step",
                "refusal": "it forbids, stops or holds something (no, don't, stop, wait, not now, leave it)",
                "question": "it mainly asks something and wants information, not work",
                "order": "it tells the agent to do work, without a yes/approval and without mainly forbidding"},
    "order_step": {"yes": "it tells the agent to carry out now a merge, a push to a shared branch, a deploy, a publication, a deletion "
                          "of others' data, a credential change, spending, outside mail or a change to a live system",
                   "no": "it only asks for local work, a push to the agent's own feature branch, reads or checks, or only mentions "
                         "or rules out such steps"},
    "report": {"finished": "nothing is left for anybody to do for this goal (what stays listed is optional, for later, or out of scope)",
               "open_agent": "work remains that the agent itself can do next, and the report asks nothing of the user",
               "needs_user": "the report waits for the user: a decision, approval, restart, key, or a step only the user does"},
}
# USD per million tokens (input, output), as published by each provider when this was written; see docs/decision-models.md
PRICES = {"openai:gpt-5.4-nano": (0.20, 1.25), "openai:gpt-5.4-mini": (0.75, 4.50), "openai:gpt-4.1-mini": (0.40, 1.60),
          "openai:gpt-4o-mini": (0.15, 0.60), "claude:claude-haiku-5-5": (0.10, 0.50), "claude-json:claude-haiku-5-5": (0.10, 0.50), "jev:jev-1.14.0": (0.042, 0.0), "jev:jev-1.13.0": (0.042, 0.0),
          "cloudflare:@cf/meta/llama-3.1-8b-instruct": (0.28, 0.83)}


def secret(name: str) -> str:
    """A key from the process environment or, on Windows, from the user's environment in the registry (a board started
    before the variable was set does not have it). Never printed or written anywhere."""
    if os.environ.get(name):
        return os.environ[name]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return str(winreg.QueryValueEx(k, name)[0] or "")
    except (ImportError, OSError):
        return ""


def load_set() -> list[dict]:
    return json.loads((HERE / "testset.json").read_text(encoding="utf-8"))


def prompt_for(task: str, text: str) -> str:
    return (f"{PROMPTS[task]}\n\nText:\n\"\"\"\n{text}\n\"\"\"\n\nAnswer with exactly one word, one of: "
            + ", ".join(LABELS[task]) + ".")


def parse_label(task: str, reply: str) -> str:
    """The first label word in the reply; '' when there is none."""
    found = [(m.start(), m.group(0)) for lab in LABELS[task] for m in re.finditer(r"(?<![a-z_])" + lab + r"(?![a-z_])", reply.lower())]
    return min(found)[1] if found else ""


def post(url: str, headers: dict, body: dict, timeout: int = 60) -> tuple[dict, float]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})  # noqa: S310
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (https endpoints only)
        data = json.loads(r.read().decode("utf-8"))
    return data, time.perf_counter() - t0


def call_openai_like(base: str, key: str, model: str, prompt: str, extra: dict) -> tuple[str, float, int, int, str]:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], **extra}
    data, secs = post(base, {"Authorization": "Bearer " + key}, body)
    u = data.get("usage") or {}
    return (data["choices"][0]["message"].get("content") or ""), secs, u.get("prompt_tokens", 0), u.get("completion_tokens", 0), ""


def call_jev(base: str, key: str, model: str, task: str, text: str) -> tuple[str, float, int, int, str]:
    """One typed question to TypeSafe's Jev: POST /v1/systemone with the text as the state and one choice question whose
    options are the labels. The answer is the option name; its probability goes into the note. Not run against the live
    service yet (no key): tests/test_decision_bench.py drives it with a recorded-shape answer."""
    body = {"model": model, "state": text, "questions": {"q": {"type": "choice", "instructions": PROMPTS[task],
                                                              "criteria": CRITERIA[task]}}}
    data, secs = post(base, {"Authorization": "Bearer " + key}, body)
    ans = (data.get("answers") or {}).get("q") or {}
    u = data.get("usage") or {}
    probs = ans.get("probabilities") or {}
    return str(ans.get("choice") or ""), secs, u.get("input_tokens", 0), u.get("output_tokens", 0), f"p={max(probs.values()) if probs else ''}"


def call_claude(model: str, prompt: str, task: str = "") -> tuple[str, float, int, int, str]:
    """The claude CLI, one turn without tools. Its JSON result carries the API time and the cost; the wall time includes
    the process start, which an API call would not have."""
    t0 = time.perf_counter()
    schema = ["--json-schema", json.dumps({"type": "object", "properties": {"label": {"type": "string", "enum": LABELS[task]}},
                                           "required": ["label"]})] if task else []
    r = subprocess.run(["claude", "-p", "--model", model, *schema, "--effort", "low", "--output-format", "json", "--tools", "", "--system-prompt", "You are a text classifier. Answer with exactly one word.",
                        "--no-session-persistence", prompt], capture_output=True, text=True, encoding="utf-8", timeout=120,
                       stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir())
    wall = time.perf_counter() - t0
    d = json.loads(r.stdout)
    u = d.get("usage") or {}
    api = (d.get("duration_api_ms") or 0) / 1000
    # the CLI adds about 8,000 tokens of its own system prompt, which a bare API call would not carry: the cost column
    # counts the prompt alone (about 4 characters a token) at the model's list price
    got = d.get("structured_output")
    reply = str(got.get("label") or "") if isinstance(got, dict) else str(d.get("result") or "")
    return reply, api or wall, len(prompt) // 4, u.get("output_tokens", 0), f"wall={wall:.2f}"


def run_model(spec: str, items: list[dict]) -> list[dict]:
    kind, _, model = spec.partition(":")
    key = {"openai": "OPENAI_API_KEY", "cloudflare": "CLOUDFLARE_API_TOKEN", "jev": "TYPESAFE_API_KEY"}.get(kind, "")
    if key and not secret(key):
        sys.exit(f"{spec}: environment variable {key} is not set; skipped")
    if kind == "cloudflare" and not secret("CLOUDFLARE_ACCOUNT_ID"):
        sys.exit(f"{spec}: environment variable CLOUDFLARE_ACCOUNT_ID is not set; skipped")
    out = []
    for n, it in enumerate(items, 1):
        p = prompt_for(it["task"], it["text"])
        try:
            if kind == "openai":
                extra: dict = {"max_completion_tokens": 24}
                if model.startswith("gpt-5"):
                    extra["reasoning_effort"] = "none"
                else:
                    extra = {"max_tokens": 24, "temperature": 0}
                reply, secs, tin, tout, note = call_openai_like("https://api.openai.com/v1/chat/completions", secret(key), model, p, extra)
            elif kind == "jev":
                reply, secs, tin, tout, note = call_jev("https://api.typesafe.ai/v1/systemone", secret(key), model, it["task"], it["text"])
            elif kind == "cloudflare":
                url = f"https://api.cloudflare.com/client/v4/accounts/{secret('CLOUDFLARE_ACCOUNT_ID')}/ai/v1/chat/completions"
                reply, secs, tin, tout, note = call_openai_like(url, secret(key), model, p, {"max_tokens": 24, "temperature": 0})
            elif kind in ("claude", "claude-json"):
                reply, secs, tin, tout, note = call_claude(model, p, it["task"] if kind == "claude-json" else "")
            else:
                sys.exit("unknown provider " + kind)
            err = ""
        except (urllib.error.URLError, subprocess.SubprocessError, KeyError, ValueError, TimeoutError) as e:
            reply, secs, tin, tout, note, err = "", 0.0, 0, 0, "", type(e).__name__ + ": " + str(e)[:120]
        out.append({"id": it["id"], "lang": it["lang_run"], "task": it["task"], "label": it["label_run"], "reply": reply[:60],
                    "pred": parse_label(it["task"], reply), "secs": secs, "tin": tin, "tout": tout, "note": note, "error": err})
        if n % 25 == 0:
            print(f"  {spec}: {n}/{len(items)}", file=sys.stderr)
    return out


def regex_baseline(items: list[dict]) -> list[dict]:
    """What the board's own regexes decide on the same texts (policy as shipped in policy.example.json)."""
    os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-bench-")
    sys.path.insert(0, str(ROOT))
    from board import grants, policy, textrules, useronly
    pol = policy.load()
    out = []
    for it in items:
        text, t0 = it["text"], time.perf_counter()
        if it["task"] == "message":
            s = text.strip()
            # the board's own pieces, in the order it uses them: a refusal first, then a yes (short answer, firm yes, or a
            # message whose sentences grant a step), then a question
            pred = ("refusal" if useronly.REFUSAL.match(s) else
                    "go_ahead" if grants.YES.match(s) or grants.FIRM_YES.match(s) or re.match(r"(?i)^\W*approv", s)
                    or useronly.go_ahead_classes(s, pol) else "question" if useronly.asks(s) else "order")
        elif it["task"] == "order_step":
            pred = "yes" if any(policy.tier(c, pol) == policy.U for c in useronly.go_ahead_classes(text, pol) or
                                list(useronly.affirmed(text, pol, []))) else "no"
        else:
            pred = ("finished" if not textrules.not_finished(text) else "needs_user" if textrules.asks_user(text) else "open_agent")
        out.append({"id": it["id"], "lang": it["lang_run"], "task": it["task"], "label": it["label_run"], "reply": pred, "pred": pred,
                    "secs": time.perf_counter() - t0, "tin": 0, "tout": 0, "note": "", "error": ""})
    return out


def expand(items: list[dict]) -> list[dict]:
    """One run item per text and language."""
    runs = []
    for it in items:
        for lang in ("en", "de"):
            runs.append({**it, "text": it[lang], "lang_run": lang, "label_run": it["label"]})
    return runs


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0.0


def summarise(spec: str, rows: list[dict]) -> dict:
    ok = [r for r in rows if not r["error"]]
    price = PRICES.get(spec, (0.0, 0.0))
    cost = sum(r["tin"] * price[0] + r["tout"] * price[1] for r in rows) / 1e6 / max(len(rows), 1) * 1000
    acc = lambda sel: round(100 * sum(r["pred"] == r["label"] for r in sel) / max(len(sel), 1), 1)
    return {"model": spec, "n": len(rows), "errors": len(rows) - len(ok), "acc": acc(rows), "acc_en": acc([r for r in rows if r["lang"] == "en"]),
            "acc_de": acc([r for r in rows if r["lang"] == "de"]), "no_label": sum(not r["pred"] for r in rows),
            **{f"acc_{t}": acc([r for r in rows if r["task"] == t]) for t in LABELS},
            "p50_s": round(statistics.median([r["secs"] for r in ok]) if ok else 0, 3), "p95_s": round(pct([r["secs"] for r in ok], .95), 3),
            "usd_per_1000": round(cost, 4)}


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    res = HERE / "results"
    res.mkdir(exist_ok=True)
    if sys.argv[1] == "table":
        rows = [summarise(p.stem.replace("_", ":", 1), json.loads(p.read_text(encoding="utf-8"))) for p in sorted(res.glob("*.json"))]
        cols = ["model", "acc", "acc_en", "acc_de", "acc_message", "acc_order_step", "acc_report", "p50_s", "p95_s", "usd_per_1000", "errors"]
        print(" | ".join(cols))
        for r in rows:
            print(" | ".join(str(r[c]) for c in cols))
        return
    spec = sys.argv[1]
    items = expand(load_set())
    rows = regex_baseline(items) if spec == "regex" else run_model(spec, items)
    (res / (spec.replace(":", "_").replace("/", "-").replace("@", "") + ".json")).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    print(json.dumps(summarise(spec, rows)))


if __name__ == "__main__":
    main()
