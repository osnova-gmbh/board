"""Run with the optional GitHub connector installed and GH_TOKEN set.
Direct transport needs working DNS. If DNS fails, use --gh to fall back to the GitHub CLI.
"""
import os
import tempfile
from pathlib import Path


def verify(repo: str, root: Path, transport=None):
    from cogit_connector_github.plugin import GitHubPlugin

    from board.cogit_plugins import CogitBoardPluginAdapter
    from board.plugins import PluginContext

    owner, name = repo.split("/")

    class ReadContext(PluginContext):
        def settings(self):
            return {"settings": {"owner": owner, "repo": name, "include_prs": True, "state": "all"},
                    "secrets": {"token": "env://GH_TOKEN"}}

    ctx = ReadContext("github", data_root=root)
    adapter = CogitBoardPluginAdapter(GitHubPlugin(transport=transport))
    adapter.start(ctx)
    result = adapter.handle_action(ctx, "poll", {})
    records = adapter.handle_action(ctx, "events", {})["events"]
    replay = adapter._ingest_events(ctx, records, source_kind="poll")
    if not records or replay["deduped"] != len(records) or replay["ingested"]:
        raise RuntimeError("Expected persisted events and idempotent replay")
    return result, records


if __name__ == "__main__":
    import argparse
    import sys
    import subprocess
    import httpx

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", metavar="OWNER/REPO")
    parser.add_argument("--gh", action="store_true", help="Fetch through gh api")
    args = parser.parse_args()

    def read(request):
        if request.method != "GET" or request.url.path != f"/repos/{args.repo}/issues":
            raise ValueError("Unexpected connector request")
        body = subprocess.check_output(["gh", "api", request.url.raw_path.decode()])
        return httpx.Response(200, content=body)

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory() as directory:
        os.environ["BOARD_DATA"] = directory
        result, records = verify(args.repo, Path(directory), httpx.MockTransport(read) if args.gh else None)
        print(result, sorted({event["kind"] for event in records}))
