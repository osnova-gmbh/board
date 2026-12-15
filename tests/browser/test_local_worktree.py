"""The offline buttons go through real HTTP and Git before any agent can launch."""
import os
import subprocess
import sys

from playwright.sync_api import expect, sync_playwright
from test_ui_e2e import server

from board import config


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
    with server(data, {"local_worktree": True}, {"BOARD_CLAUDE": sys.executable}) as (url, _log):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            page = browser.new_page(base_url=url)
            page.goto(url)
            response = page.request.post("/api/threads/new", headers={"Origin": url}, data={
                "cwd": str(repo), "first_message": "Implement a small change", "cloud": False, "engine": "claude"})
            assert response.ok, response.text()
            state = page.request.get("/api/state").json()
            tid = next(k for k in state["threads"] if k != "ORCH")
            row = page.locator(f'#rows tr[data-t="{tid}"]')
            for label in ("Use local main", "Defer until online / later", "Stop"):
                expect(row.get_by_role("button", name=label, exact=True)).to_be_visible()
            row.get_by_role("button", name="Defer until online / later", exact=True).click()
            expect(row).to_contain_text("Deferred until you resume")
            assert not (repo / ".worktrees" / tid).exists()
            row.get_by_role("button", name="Use local main", exact=True).click()
            # Python stands in for the CLI and exits on Claude flags without contacting a model.
            # The real launch path must already have isolated the run.
            page.wait_for_function("""async tid => {
                const s = await (await fetch('/api/state')).json();
                return !!s.threads[tid].localWorktree;
            }""", arg=tid)
            path = repo / ".worktrees" / tid
            assert git(path, "rev-parse", "HEAD") == git(repo, "rev-parse", "main")
            assert (path / "file").read_text() == "local base"
            browser.close()
