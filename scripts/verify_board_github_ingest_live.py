"""Run with the optional GitHub connector installed and GH_TOKEN set.
Direct transport needs working DNS. If DNS fails, use --gh to fall back to the GitHub CLI.
"""
import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path


INSTRUCTION = re.compile(
    r"\b(?:(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?|system\s+prompt)\b", re.I
)
CLOSER = re.compile(r"<<\s*END\b", re.I)


def check_ingress(records, pending):
    """Check the final Board inbox, including the text outside each matched fence."""
    from board import fence

    if not records or len(records) != len(pending):
        raise RuntimeError("Expected one pending ingress event per ingested record")
    patterns = closers = 0
    for record, event in zip(records, pending, strict=True):
        detail = event.get("detail", "")
        match = re.fullmatch(r"([^\n]+)\n<<UNTRUSTED (M[0-9A-F]+)>>\n(.*)\n<<END \2>>", detail, re.S)
        if not record.get("tainted") or event["decision"] != "plugin:github:ingress" or not match:
            raise RuntimeError("Missing or mismatched ingress fence")
        header, marker, payload = match.groups()
        outside = event["line"] + "\n" + header
        if INSTRUCTION.search(outside) or fence.LOOKALIKE.search(outside) or fence.LOOKALIKE.search(payload):
            raise RuntimeError("Unfenced instruction or forged delimiter in ingress")
        data = json.loads(payload)
        for key in ("subject", "title", "body_text"):
            value = record.get(key, "")
            inside = data.get(key, "")
            if inside != fence.clean(value, marker) or CLOSER.search(inside):
                raise RuntimeError("Ingress lost or misplaced external text")
            matches = INSTRUCTION.findall(value)
            if matches != INSTRUCTION.findall(inside):
                raise RuntimeError("Injection pattern did not survive inside the fence")
            patterns += len(matches)
            closers += len(CLOSER.findall(value))
    return {"fenced": len(records), "instructionMatches": patterns, "closingMarkersRemoved": closers}


def verify(repo: str, root: Path, transport=None, *, since=None):
    from cogit_connector_github.plugin import GitHubPlugin

    from board import events
    from board.cogit_plugins import MAX_RECENT_EVENTS, CogitBoardPluginAdapter
    from board.plugins import PluginContext

    owner, name = repo.split("/")

    class ReadContext(PluginContext):
        def settings(self):
            return {"settings": {"owner": owner, "repo": name, "include_prs": True, "state": "all"},
                    "secrets": {"token": "env://GH_TOKEN"}}

    ctx = ReadContext("github", data_root=root)
    adapter = CogitBoardPluginAdapter(GitHubPlugin(transport=transport))
    adapter.start(ctx)
    try:
        if since:
            ctx.save_data({"cursor": json.dumps({"since": since})})
        pending = events.events_box()["pending"]
        before = len(pending)
        result = adapter.handle_action(ctx, "poll", {})
        records = adapter.handle_action(ctx, "events", {"limit": MAX_RECENT_EVENTS})["events"]
        if result["ingested"] != len(records):
            raise RuntimeError("Expected a fresh data directory and a complete poll")
        result.update(check_ingress(records, pending[before:]))
        replay = adapter._ingest_events(ctx, records, source_kind="poll")
        if len(pending) != before + len(records) or replay["deduped"] != len(records) or replay["ingested"]:
            raise RuntimeError("Expected persisted events and idempotent replay")
        result["replayDeduped"] = replay["deduped"]
    finally:
        adapter.stop(ctx)
    return result, records


if __name__ == "__main__":
    import argparse
    import sys
    import subprocess

    import httpx

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", metavar="OWNER/REPO")
    parser.add_argument("--gh", action="store_true", help="Fetch through gh api")
    parser.add_argument("--since", help="Start polling at this ISO 8601 timestamp")
    args = parser.parse_args()

    class GhTransport(httpx.BaseTransport):
        def handle_request(self, request):
            if request.method != "GET" or request.url.path != f"/repos/{args.repo}/issues":
                raise ValueError("Unexpected connector request")
            body = subprocess.check_output(["gh", "api", request.url.raw_path.decode()])
            return httpx.Response(200, content=body)

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory() as directory:
        os.environ["BOARD_DATA"] = directory
        os.environ["BOARD_SETTINGS"] = str(Path(directory) / "board-settings.json")
        transport = GhTransport() if args.gh else None
        result, records = verify(args.repo, Path(directory), transport, since=args.since)
        print(dict(Counter(record["kind"] for record in records)))
        print(result)
