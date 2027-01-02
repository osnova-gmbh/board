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


def test_launcher_location_with_interpreter_and_arguments(tmp_path):
    project = tmp_path / "work"
    project.mkdir()
    outside = tmp_path / "start-agent.sh"
    outside.write_text("#!/bin/sh\necho ok\n")
    for command in ("../start-agent.sh status", "bash ../start-agent.sh dry-run",
                    f'"{outside}" status', "./start-agent.sh status --verbose"):
        assert policy.command_verdict(command, str(project)).action in ("user", "refuse"), command
    local = project / "start-agent.sh"
    local.write_text("#!/bin/sh\necho ok\n")
    assert policy.command_verdict("cd .. && ./start-agent.sh status", str(project)).action in ("user", "refuse")
    for command in ("bash ./start-agent.sh status", "./start-agent.sh dry-run"):
        assert policy.command_verdict(command, str(project)).action in ("none", "allow"), command


def test_fixture_does_not_normalize_away_parent_segments(tmp_path):
    (tmp_path / "tests" / "nested").mkdir(parents=True)
    for path in ("tests/nested/../client.key", "tests/../tests/client.key"):
        assert policy.file_verdict("Write", {"file_path": path}, str(tmp_path)).action in ("user", "refuse")
