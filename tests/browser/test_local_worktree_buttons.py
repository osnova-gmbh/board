"""The offline buttons go through real HTTP and Git before any agent can launch."""
import json
import os
import subprocess
import time

from playwright.sync_api import expect, sync_playwright
from test_ui_e2e import server

from board import config
from continuity.stand_in import make_claude


def git(cwd, *args):
    return subprocess.run(["git", *config.GIT_SAFE, "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_offline_buttons(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "file").write_text("local base")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    git(repo, "remote", "add", "origin", str(tmp_path / "unreachable.git"))
    data = tmp_path / "data"
    data.mkdir()
    calls = tmp_path / "provider"
    ctl = tmp_path / "provider.json"
    ctl.write_text(json.dumps({"dir": str(calls)}), encoding="utf-8")
    with server(data, settings={"local_worktree": True}, claude=make_claude(tmp_path / "bin"),
                overrides={"FAKE_CLAUDE_CTL": str(ctl)}) as (url, _log):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            page = browser.new_page(base_url=url)
            page.goto(url)
            response = page.request.post("/api/threads/new", headers={"Origin": url}, data={
                "title": "small change", "cwd": str(repo), "first_message": "Implement a small change. FAKE-SLOW 60",
                "cloud": False, "engine": "claude", "size": "small"})
            assert response.ok, response.text()
            state = page.request.get("/api/state").json()
            tid = next(k for k in state["threads"] if k not in ("ORCH", "SUPER"))
            row = page.locator(f'#rows tr[data-t="{tid}"]')
            for label in ("Use local main", "Defer until online / later", "Stop"):
                expect(row.get_by_role("button", name=label, exact=True)).to_be_visible()
            row.get_by_role("button", name="Defer until online / later", exact=True).click()
            expect(row).to_contain_text("Deferred until you resume")
            assert not (repo / ".worktrees" / tid).exists()
            # The response is sent after the click's preflight and launch have completed.
            with page.expect_response(lambda r: r.request.method == "POST" and r.url == url + "/api/send") as sent:
                row.get_by_role("button", name="Use local main", exact=True).click()
            assert sent.value.ok, sent.value.text()
            # Keep the external provider busy: an immediately exiting CLI can finish
            # and legitimately clean up the unchanged worktree before this observation.
            deadline = time.monotonic() + 30
            while True:
                records = calls / "calls.jsonl"
                launches = [json.loads(line) for line in records.read_text(encoding="utf-8").splitlines()] if records.exists() else []
                if any(record.get("cwd") == str(repo / ".worktrees" / tid) for record in launches):
                    break
                assert time.monotonic() < deadline, "provider did not launch in the real worktree"
                page.wait_for_timeout(50)
            current = page.request.get("/api/state").json()["threads"][tid]
            path = repo / ".worktrees" / tid
            assert current["localWorktree"]["path"] == str(path)
            assert current["cwd"] == str(path)
            assert current.get("runId"), current
            assert git(path, "rev-parse", "HEAD") == git(repo, "rev-parse", "main")
            assert (path / "file").read_text() == "local base"
            stopped = page.request.post("/api/stop", headers={"Origin": url}, data={"thread": tid})
            assert stopped.ok, stopped.text()
            browser.close()
