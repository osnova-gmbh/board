import os

import pytest

from board import permissions, policy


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


ALLOWED_SHELL = ["touch tests/client.key", "echo x > tests/client.key", "printf 'a b' > tests/client.key",
                 ": > tests/client.key", "> tests/client.key", "touch tests/sub/server.key"]


@pytest.mark.parametrize("command", ALLOWED_SHELL)
def test_shell_creates_a_new_fixture_without_a_card(tmp_path, command):
    (tmp_path / "tests/sub").mkdir(parents=True)
    cwd = str(tmp_path)
    assert policy.credential_kinds(command, cwd) == []
    assert policy.command_verdict(command, cwd).action in ("none", "allow")
    assert permissions.keys_read_by_policy("Bash", {"command": command}, cwd) is True


@pytest.mark.parametrize("command", ALLOWED_SHELL[:2])
def test_shell_fixture_needs_the_workdir_and_a_new_file(tmp_path, command):
    (tmp_path / "tests").mkdir()
    cwd = str(tmp_path)
    assert policy.credential_kinds(command)                       # no workdir given: as before
    (tmp_path / "tests/client.key").write_text("existing")
    assert policy.credential_kinds(command, cwd)                  # an existing file stays the user's
    assert policy.command_verdict(command, cwd).action == "user"


DENIED_SHELL = [
    "touch ../tests/client.key", "touch /tmp/tests/client.key", "touch /etc/tests/client.key",
    "touch tests/nodir/client.key", "touch src/client.key", "touch tests/client.key.bak2 ~/.ssh/id_rsa",
    "touch tests/client.key ~/.ssh/id_rsa", "touch tests/client.key; cat ~/.ssh/id_rsa",
    "touch tests/client.key && cat .env", "cat ~/.ssh/id_rsa > tests/client.key",
    "echo $(cat ~/.ssh/id_rsa) > tests/client.key", "cp ~/.ssh/id_rsa tests/client.key",
    "touch ~/.ssh/id_rsa", "echo x > ~/.aws/credentials", "cat ~/.claude/.credentials.json",
    "cat ~/.codex/auth.json", "cat ~/.config/gh/hosts.yml", "cat .env", "echo x > .env", "touch .env",
]


@pytest.mark.parametrize("command", DENIED_SHELL)
def test_shell_secrets_and_other_shapes_stay_the_users(tmp_path, command):
    (tmp_path / "tests").mkdir()
    (tmp_path / "src").mkdir()
    cwd = str(tmp_path)
    assert policy.command_verdict(command, cwd).action in ("user", "refuse")
    assert policy.credential_kinds(command, cwd)


@pytest.mark.parametrize("protected", [".ssh", ".aws", ".claude", ".codex", ".config", ".env", "secrets"])
def test_shell_fixture_in_a_protected_folder_or_symlink_is_not_new(tmp_path, protected):
    cwd = tmp_path / protected / "work"
    (cwd / "tests").mkdir(parents=True)
    assert policy.credential_kinds("touch tests/client.key", str(cwd))


def test_shell_fixture_through_a_symlink_is_not_new(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "tests").symlink_to(outside, target_is_directory=True)
    assert policy.credential_kinds("touch tests/client.key", str(work))
    (work / "tests").unlink()
    (work / "tests").mkdir()
    os.symlink(tmp_path / "elsewhere", work / "tests/client.key")          # a dangling link is no new file
    assert policy.credential_kinds("touch tests/client.key", str(work))


def test_only_the_plain_single_step_is_a_fixture_command(tmp_path):
    (tmp_path / "tests").mkdir()
    cwd = str(tmp_path)
    assert policy.new_fixture_command("touch tests/client.key", cwd)
    for command in ("touch tests/client.key; cat ~/.ssh/id_rsa", "touch ../tests/client.key", "touch tests/client.key ~/.ssh/id_rsa",
                    "cat ~/.ssh/id_rsa > tests/client.key", "touch tests/client.key\ncat .env", ""):
        assert not policy.new_fixture_command(command, cwd), command
    assert not policy.new_fixture_command("touch tests/client.key", "")
