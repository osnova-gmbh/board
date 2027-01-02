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
