"""Real Git preflight: stale clones, dirty files, offline choices and conservative cleanup, and the checkout a board
runs from, which no thread works in."""
import os
import pathlib
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock

import pytest

_DATA = tempfile.TemporaryDirectory(prefix="board-local-worktree-")
TMP = pathlib.Path(_DATA.name)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
with mock.patch.dict(os.environ, BOARD_DATA=str(TMP)):
    for name in list(sys.modules):
        if name == "board" or name.startswith("board."):
            del sys.modules[name]
    from board import cleanup, config, local_worktree as wt, runs, status, store, web

_SAVE_AND_PUSH = store.save_and_push


@pytest.fixture(scope="module", autouse=True)
def isolated_board_data():
    try:
        yield
    finally:
        _DATA.cleanup()


def git(cwd, *args):
    return subprocess.run(["git", *config.GIT_SAFE, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                           *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    origin, source, local = (tmp_path / n for n in ("origin.git", "source", "local"))
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(source))
    (source / "file").write_text("old")
    git(source, "add", ".")
    git(source, "commit", "-m", "old")
    git(source, "push", "origin", "main")
    git(tmp_path, "clone", str(origin), str(local))
    (source / "file").write_text("fresh")
    git(source, "commit", "-am", "fresh")
    git(source, "push", "origin", "main")
    settings = tmp_path / "settings.json"
    settings.write_text('{"local_worktree": true}')
    monkeypatch.setattr(config, "SETTINGS_FILE", settings)
    t = {"cwd": str(local), "run": "idle", "status": "working"}
    msg = {"id": "m1", "thread": "T648", "text": "Implement the task", "state": "pending", "principal": "user"}
    monkeypatch.setattr(store, "state", {"threads": {"T648": t}, "messages": [msg]})
    monkeypatch.setattr(store, "save_and_push", lambda *a, **k: None)
    return t, msg, local, source


def test_fresh_worktree_preserves_dirty_checkout(repo):
    t, msg, local, source = repo
    (local / "file").write_text("user edits")
    (local / "untracked").write_text("keep")
    old = git(local, "rev-parse", "HEAD")
    assert wt.prepare("T648", t, msg)
    path = pathlib.Path(t["cwd"])
    assert path == local / ".worktrees" / "T648"
    assert git(path, "rev-parse", "HEAD") == git(source, "rev-parse", "HEAD")
    assert git(path, "branch", "--show-current") == "board/T648"
    assert (path / "file").read_text() == "fresh"
    assert git(local, "rev-parse", "HEAD") == old
    assert (local / "file").read_text() == "user edits"
    assert (local / "untracked").read_text() == "keep"
    # Subsequent turns reuse it even if origin goes away.
    git(local, "remote", "remove", "origin")
    assert wt.prepare("T648", t, msg)
    t["status"] = "done"
    wt.cleanup("T648")
    assert not path.exists()
    assert t["cwd"] == str(local)


def offline(repo):
    t, msg, local, _ = repo
    git(local, "remote", "set-url", "origin", str(local / "missing-origin.git"))
    assert not wt.prepare("T648", t, msg)
    assert t["status"] == "need" and msg["state"] == "held"
    assert [o["label"] for o in t["options"]] == ["Use local main", "Defer until online / later", "Stop"]
    assert status.asks_user("T648")
    assert t["cwd"] == str(local)
    return t, msg, local


def test_offline_use_local_main_resumes_original(repo):
    t, msg, local = offline(repo)
    old = git(local, "rev-parse", "main")
    with mock.patch.object(runs, "start_run", side_effect=lambda tid, m: wt.prepare(tid, t, m)) as launch:
        assert wt.answer("T648", wt.USE)
    launch.assert_called_once_with("T648", msg)
    assert git(t["cwd"], "rev-parse", "HEAD") == old
    assert not t.get("localWorktreePending")


def test_defer_and_stop_never_launch(repo):
    t, msg, _ = offline(repo)
    with mock.patch.object(runs, "start_run") as launch:
        assert wt.answer("T648", wt.DEFER)
        assert msg["state"] == "held" and t["localWorktreePending"]
        assert wt.answer("T648", wt.STOP)
        assert t["status"] == "done" and msg["state"] == "deleted"
        launch.assert_not_called()


@pytest.mark.parametrize("flags", [{"cloud": True}, {"kind": "probe"}, {"kind": "review"}])
def test_excluded_threads(repo, flags):
    t, msg, local, _ = repo
    t.update(flags)
    assert wt.prepare("T648", t, msg)
    assert t["cwd"] == str(local) and not t.get("localWorktree")


def test_non_git_or_orchestrator_or_disabled(repo, tmp_path):
    t, msg, local, _ = repo
    assert wt.prepare("ORCH", t, msg)
    t["cwd"] = str(tmp_path)
    assert wt.prepare("T648", t, msg)
    t["cwd"] = str(local)
    config.SETTINGS_FILE.write_text('{}')
    assert wt.prepare("T648", t, msg)
    assert not t.get("localWorktree")


def test_cleanup_preserves_dirty_and_unpublished(repo):
    t, msg, _, _ = repo
    assert wt.prepare("T648", t, msg)
    path = pathlib.Path(t["cwd"])
    t["status"] = "done"
    (path / "file").write_text("unpublished")
    wt.cleanup("T648")
    assert path.exists()
    git(path, "commit", "-am", "unpublished")
    wt.cleanup("T648")
    assert path.exists()
    git(path, "push", "origin", "HEAD:refs/heads/published")
    wt.cleanup("T648")
    assert not path.exists()


def test_missing_remote_and_timeout_pause_without_launch(repo):
    t, msg, local, _ = repo
    git(local, "remote", "remove", "origin")
    assert not wt.prepare("T648", t, msg)
    assert len(t["options"]) == 3
    # A real Git repo still gets the same pause when the bounded fetch times out.
    t.pop("localWorktreePending")
    original_git = wt.git

    def timed(cwd, *args):
        if args == ("fetch", "origin"):
            raise subprocess.TimeoutExpired("git fetch origin", 30)
        return original_git(cwd, *args)

    with mock.patch.object(wt, "git", side_effect=timed):
        assert not wt.prepare("T648", t, msg)
    assert msg["state"] == "held"


def test_deferred_message_retries_original_task(repo):
    t, msg, local = offline(repo)
    wt.answer("T648", wt.DEFER)
    git(local, "remote", "set-url", "origin", str(repo[3].parent / "origin.git"))
    new = {"id": "m2", "thread": "T648", "text": "Try again now", "state": "pending"}
    store.state["messages"].append(new)
    assert wt.prepare("T648", t, new)
    assert "Implement the task" in new["text"] and "Try again now" in new["text"]
    assert msg["state"] == "deleted"


def test_board_cannot_answer_or_restart_preflight(repo):
    from board import threads
    t, msg, _ = offline(repo)
    with mock.patch.object(runs, "start_run") as launch:
        assert threads.enqueue("T648", wt.USE, by_orch=True, orch_kind="continue") is None
        launch.assert_not_called()
    assert t["localWorktreePending"] == msg["id"]


def test_cleanup_preserves_ignored_files(repo):
    t, msg, _, _ = repo
    assert wt.prepare("T648", t, msg)
    path = pathlib.Path(t["cwd"])
    (path / ".gitignore").write_text("private.txt\n")
    git(path, "add", ".gitignore")
    git(path, "commit", "-m", "ignore private output")
    git(path, "push", "origin", "HEAD:refs/heads/ignore-output")
    (path / "private.txt").write_text("user data")
    t["status"] = "done"
    wt.cleanup("T648")
    assert (path / "private.txt").read_text() == "user data"


def test_pending_preflight_cannot_be_retried_by_scheduler(repo):
    t, msg, _ = offline(repo)
    with mock.patch.object(wt, "git", side_effect=AssertionError("must wait for user")):
        assert not wt.prepare("T648", t, msg)
        automated = {"id": "auto", "text": "continue", "state": "queued", "by_orch": True}
        assert not wt.prepare("T648", t, automated)
        assert automated["state"] == "held"


def test_remote_default_branch_change_and_narrow_refspec(repo):
    t, msg, local, source = repo
    # The clone still caches origin/HEAD -> main, while the remote now defaults to trunk.
    git(source, "checkout", "-b", "trunk")
    (source / "file").write_text("new default")
    git(source, "commit", "-am", "new default")
    git(source, "push", "origin", "trunk")
    git(source.parent / "origin.git", "symbolic-ref", "HEAD", "refs/heads/trunk")
    git(local, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    assert wt.prepare("T648", t, msg)
    assert git(t["cwd"], "rev-parse", "HEAD") == git(source, "rev-parse", "trunk")
    assert (pathlib.Path(t["cwd"]) / "file").read_text() == "new default"


def test_unicode_repository_path(repo):
    t, msg, local, _ = repo
    moved = local.with_name("local-\u00e4-\u0431")
    local.rename(moved)
    t["cwd"] = str(moved)
    assert wt.prepare("T648", t, msg)
    assert pathlib.Path(t["cwd"]) == moved / ".worktrees" / "T648"
    assert (pathlib.Path(t["cwd"]) / "file").read_text() == "fresh"


@pytest.mark.parametrize("caller", ["status", "periodic"])
def test_removed_worktree_state_survives_reload(repo, tmp_path, monkeypatch, caller):
    t, msg, local, _ = repo
    assert wt.prepare("T648", t, msg)
    path = pathlib.Path(t["cwd"])
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(store, "save_and_push", _SAVE_AND_PUSH)
    store.save_and_push()
    assert store.load()["threads"]["T648"]["cwd"] == str(path)
    if caller == "status":
        handler = SimpleNamespace(_json=lambda code, body: (code, body))
        assert web.H._set_status(handler, "T648", "done", "test") == (409, {"error": "user message pending"})
        assert path.exists()
        msg.update(state="answered", answer="Implemented")
        assert web.H._set_status(handler, "T648", "done", "test") == (200, {"ok": True})
    else:
        t["status"] = "done"
        store.save_and_push()
        # Confine periodic housekeeping to the worktree and an empty disposable root.
        root = tmp_path / "empty-temp"
        root.mkdir()
        monkeypatch.setattr(cleanup, "test_boards", lambda state, root: [])
        cleanup.run_once(root=root)
    assert not path.exists()
    restored = store.load()["threads"]["T648"]
    assert restored["cwd"] == str(local)
    assert "localWorktree" not in restored


@pytest.fixture
def boards(tmp_path, monkeypatch):
    """A board's own checkout (config.HERE) on main, its Staging checkout next to it on staging, and their origin.
    The setting local_worktree is off: what happens here happens because of the folder."""
    origin, source = tmp_path / "origin.git", tmp_path / "source"
    main_dir, staging_dir = tmp_path / "board", tmp_path / "board-staging"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(source))
    (source / "file").write_text("released")
    (source / ".gitignore").write_text(".worktrees/\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "released")
    git(source, "push", "origin", "main")
    git(source, "checkout", "-b", "staging")
    (source / "file").write_text("unreleased")
    git(source, "commit", "-am", "unreleased")
    git(source, "push", "origin", "staging")
    git(tmp_path, "clone", "-b", "main", str(origin), str(main_dir))
    git(tmp_path, "clone", "-b", "staging", str(origin), str(staging_dir))
    settings = tmp_path / "settings.json"
    settings.write_text('{"target_branch": "staging"}')
    monkeypatch.setattr(config, "SETTINGS_FILE", settings)
    monkeypatch.setattr(config, "HERE", main_dir)
    for name in ("BOARD_STAGING_DIR", "BOARD_TARGET_BRANCH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(wt, "_staging", (0.0, "", ""))
    t = {"cwd": str(main_dir), "run": "idle", "status": "working"}
    msg = {"id": "m1", "thread": "T648", "text": "Fix the board", "state": "pending", "principal": "board"}
    monkeypatch.setattr(store, "state", {"threads": {"T648": t}, "messages": [msg]})
    monkeypatch.setattr(store, "save_and_push", lambda *a, **k: None)
    return t, msg, main_dir, staging_dir, source


def untouched(folder, branch):
    """A checkout a board runs from, after a thread was sent to it: still on its branch, at origin's commit, no changed file."""
    return (git(folder, "branch", "--show-current") == branch
            and git(folder, "status", "--porcelain", "--untracked-files=all") == ""
            and git(folder, "rev-parse", "HEAD") == git(folder, "rev-parse", "origin/" + branch))


@pytest.mark.parametrize("sent_to", ["main", "staging"])
def test_thread_sent_to_a_checkout_a_board_runs_from_works_under_staging(boards, sent_to):
    t, msg, main_dir, staging_dir, source = boards
    t["cwd"] = str(main_dir if sent_to == "main" else staging_dir)
    assert wt.prepare("T648", t, msg)
    path = pathlib.Path(t["cwd"])
    assert path == staging_dir / ".worktrees" / "T648"
    assert git(path, "branch", "--show-current") == "board/T648"
    assert git(path, "rev-parse", "HEAD") == git(source, "rev-parse", "staging")    # where its pull request goes
    assert (path / "file").read_text() == "unreleased"
    assert untouched(main_dir, "main") and untouched(staging_dir, "staging")
    assert not (main_dir / ".worktrees").exists()
    assert len(git(main_dir, "worktree", "list").splitlines()) == 1                 # nothing registered in Main's git
    told = wt.prompt_rule(t)
    assert str(path) in told and "board/T648" in told and "origin/staging" in told
    assert t["localWorktree"]["cwd"] in told and "a folder a board runs from" in told
    # the agent's next turns stay in that checkout, and a finished thread gives the folder back
    assert wt.prepare("T648", t, msg) and pathlib.Path(t["cwd"]) == path
    git(path, "push", "origin", "board/T648")
    t["status"] = "done"
    wt.cleanup("T648")
    assert not path.exists() and untouched(main_dir, "main") and untouched(staging_dir, "staging")


def test_board_with_no_staging_checkout_still_keeps_its_folder(boards, tmp_path):
    t, msg, main_dir, staging_dir, source = boards
    staging_dir.rename(tmp_path / "moved-away")
    assert wt.staging_folder() == ""
    assert wt.prepare("T648", t, msg)
    path = pathlib.Path(t["cwd"])
    assert path == main_dir / ".worktrees" / "T648"
    assert git(path, "rev-parse", "HEAD") == git(source, "rev-parse", "staging")
    assert untouched(main_dir, "main")


def test_staging_is_only_a_separate_checkout_of_the_same_repository(boards, tmp_path, monkeypatch):
    _, _, main_dir, staging_dir, _ = boards
    assert wt.staging_folder() == str(staging_dir)
    staging_dir.rename(tmp_path / "moved-away")
    # a worktree of Main under that name shares Main's git storage: work there would land in Main's git
    git(main_dir, "worktree", "add", "-b", "side", str(staging_dir))
    monkeypatch.setattr(wt, "_staging", (0.0, "", ""))      # the answer is remembered for a minute: look again
    assert wt.staging_folder() == ""
    git(main_dir, "worktree", "remove", str(staging_dir))
    # a clone of another repository under that name is somebody else's folder
    other = tmp_path / "other.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(other))
    git(tmp_path, "clone", str(other), str(staging_dir))
    monkeypatch.setattr(wt, "_staging", (0.0, "", ""))
    assert wt.staging_folder() == ""


@pytest.mark.parametrize("history", ["ccid", "codex_sid", "pi_sid", "agy_sid", "answered", "stopped"])
@pytest.mark.parametrize("target", ["main", "staging"])
def test_resumed_work_leaves_live_branch_and_dirty_index_intact(boards, history, target):
    t, msg, main_dir, staging_dir, _ = boards
    live = main_dir if target == "main" else staging_dir
    t["cwd"] = str(live)
    if history in ("answered", "stopped"):
        store.state["messages"].insert(0, {"id": "m0", "thread": "T648", "text": "earlier", "state": history})
    else:
        t[history] = "existing-conversation"
    (live / "file").write_text("staged work")
    git(live, "add", "file")
    (live / "file").write_text("unstaged work")
    assert wt.prepare("T648", t, msg)
    isolated = pathlib.Path(t["cwd"])
    assert isolated == staging_dir / ".worktrees" / "T648"
    assert git(isolated, "branch", "--show-current") == "board/T648"
    git(isolated, "switch", "-c", "separate-task")
    assert wt.prepare("T648", t, msg)
    assert t["cwd"] == str(isolated)
    assert git(live, "branch", "--show-current") == target
    assert git(live, "show", ":file") == "staged work"
    assert (live / "file").read_text() == "unstaged work"


def test_folders_that_are_not_a_boards_checkout_are_left_alone(boards, tmp_path):
    t, msg, main_dir, _, source = boards
    side = main_dir / ".worktrees" / "side"
    git(main_dir, "worktree", "add", "-b", "side", str(side))
    for folder in (source, side, config.DATA):
        t["cwd"] = str(folder)
        assert wt.board_checkout(str(folder)) == ""
        assert wt.prepare("T648", t, msg)
        assert t["cwd"] == str(folder) and not t.get("localWorktree")


def test_offline_board_thread_starts_from_the_last_known_target(boards, monkeypatch):
    t, msg, main_dir, staging_dir, _ = boards
    known = git(staging_dir, "rev-parse", "origin/staging")
    for folder in (main_dir, staging_dir):               # both checkouts lose their origin, as with no network
        git(folder, "remote", "set-url", "origin", str(staging_dir / "missing-origin.git"))
    monkeypatch.setattr(wt, "_staging", (0.0, "", ""))
    assert not wt.prepare("T648", t, msg)
    assert t["status"] == "need" and msg["state"] == "held" and t["cwd"] == str(main_dir)
    with mock.patch.object(runs, "start_run", side_effect=lambda tid, m: wt.prepare(tid, t, m)) as launch:
        assert wt.answer("T648", wt.USE)
    launch.assert_called_once_with("T648", msg)
    assert pathlib.Path(t["cwd"]) == staging_dir / ".worktrees" / "T648"
    assert git(t["cwd"], "rev-parse", "HEAD") == known
    assert git(main_dir, "branch", "--show-current") == "main"


def test_mismatch_wording_differs_between_the_start_and_a_running_board():
    from board import selfupdate
    start = selfupdate.mismatch_text("work/x", "abcdef1234", "staging")
    running = selfupdate.mismatch_text("work/x", "abcdef1234", "staging", running=True)
    for text in (start, running):                       # both name the folder's branch and commit and the branch to run
        assert "work/x (abcdef1)" in text and "set to run staging" in text and "switch staging" in text
    assert "Nothing was started" in start
    assert "Nothing was started" not in running
    assert "keeps serving the code it started with" in running
    assert "detached commit (abcdef1)" in selfupdate.mismatch_text("HEAD", "abcdef1234", "staging", running=True)
