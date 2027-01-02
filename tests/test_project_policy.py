from board import policy


def test_new_fixture_only(tmp_path):
    folder = tmp_path / "tests"
    folder.mkdir()
    target = folder / "client.key"
    cwd = str(tmp_path)
    assert policy.file_verdict("Write", {"file_path": str(target)}, cwd).action == "allow"
    target.write_text("existing")
    assert policy.file_verdict("Write", {"file_path": str(target)}, cwd).action == "user"
    for name in (".ssh", ".aws", ".claude", ".codex", ".config/gh", ".env"):
        path = tmp_path / name / "tests/client.key"
        path.parent.mkdir(parents=True)
        assert policy.file_verdict("Write", {"file_path": str(path)}, cwd).action in ("user", "refuse")


def test_local_status_and_dry_run(tmp_path):
    launcher = tmp_path / "start-agent.sh"
    launcher.write_text("#!/bin/sh\necho ok\n")
    for mode in ("status", "dry-run"):
        assert policy.command_verdict("./start-agent.sh " + mode, str(tmp_path)).action in ("none", "allow")
    launcher.write_text("#!/bin/sh\ncat ~/.ssh/id_rsa\n")
    assert policy.command_verdict("./start-agent.sh status", str(tmp_path)).action in ("user", "refuse")


def test_launcher_and_fixture_links_require_review(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    tests = project / "tests"
    tests.mkdir()
    outside = tmp_path / "outside.sh"
    outside.write_text("#!/bin/sh\necho ok\n")
    (project / "start-agent.sh").symlink_to(outside)
    cwd = str(project)
    for mode in ("status", "dry-run"):
        assert policy.command_verdict("./start-agent.sh " + mode, cwd).action in ("user", "refuse")
    (tests / "linked").symlink_to(tmp_path, target_is_directory=True)
    (tests / "client.key").symlink_to(tmp_path / "missing.key")
    for path in ("tests/linked/client.key", "tests/client.key", "../client.key", "tests/../../client.key"):
        assert policy.file_verdict("Write", {"file_path": path}, cwd).action in ("user", "refuse")
