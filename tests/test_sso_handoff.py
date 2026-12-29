import json
import os
import plistlib
import stat
import subprocess
import sys
from importlib import import_module
from types import SimpleNamespace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from aws_cli_tools import sso_handoff as handoff
from aws_cli_tools.app import app

ACCOUNT = "123456789012"
ROLE = "ReadOnly"
ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/AWSReservedSSO_{ROLE}_0123456789abcdef/test-user"


@pytest.fixture
def paths(tmp_path):
    paths = handoff.HandoffPaths(tmp_path)
    paths.root.mkdir(parents=True)
    paths.aws_config.parent.mkdir()
    paths.plist.parent.mkdir(parents=True)
    paths.plist.touch()
    (paths.root / "settings.toml").write_text(
        f'profile = "chosen"\naccount_id = "{ACCOUNT}"\n'
        f'permission_set = "{ROLE}"\naws_cli = "{sys.executable}"\n'
    )
    paths.aws_config.write_text(
        f"[profile chosen]\nsso_session = test\nsso_account_id = {ACCOUNT}\n"
        f"sso_role_name = {ROLE}\nregion = us-west-2\n"
        "[sso-session test]\nsso_start_url = https://example.awsapps.com/start\nsso_region = us-east-1\n"
    )
    return paths


def credentials(*, expired=False):
    offset = timedelta(hours=-1 if expired else 1)
    return {
        "Version": 1,
        "AccessKeyId": "test-access-key",
        "SecretAccessKey": "test-secret-key",
        "SessionToken": "test-session-token",
        "Expiration": (datetime.now(UTC) + offset).isoformat(),
    }


def response(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data).encode(), b"")


def install_offline(paths, monkeypatch):
    paths.plist.unlink()
    launchctl = Mock(side_effect=[113, 0])
    monkeypatch.setattr(handoff, "_launchctl", launchctl)
    handoff.install(paths, Path("/somewhere/aws-cli-tools"))
    return launchctl


def test_install_and_remove_use_user_launchagent(paths, monkeypatch):
    launchctl = install_offline(paths, monkeypatch)
    job = plistlib.loads(paths.plist.read_bytes())
    assert job["StartInterval"] == 600
    assert job["RunAtLoad"] is True
    assert job["ProgramArguments"] == ["/somewhere/aws-cli-tools", "sso-handoff", "refresh"]
    assert job["StandardOutPath"] == job["StandardErrorPath"] == os.devnull
    launchctl.assert_called_with("bootstrap", f"gui/{os.getuid()}", str(paths.plist))
    assert "credential_process = /usr/bin/env python3 /run/aws-handoff/handoff_reader.py" in (
        paths.handoff / "config"
    ).read_text()
    assert {path.name for path in paths.handoff.iterdir()} == {"config", "handoff_reader.py"}
    paths.credentials.write_text("test")
    launchctl.side_effect = [0, 0]
    handoff.remove(paths)
    launchctl.assert_called_with("bootout", f"gui/{os.getuid()}/{handoff.LABEL}")
    assert not paths.plist.exists()
    assert not list(paths.handoff.iterdir())
    assert (paths.root / "settings.toml").exists()


def test_login_uses_selected_sso_profile(paths, monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(handoff.subprocess, "run", run)
    monkeypatch.setenv("AWS_PROFILE", "admin")
    handoff.login(paths)
    assert run.call_args.args[0] == [sys.executable, "sso", "login", "--profile", "chosen"]
    assert "AWS_PROFILE" not in run.call_args.kwargs["env"]


@pytest.fixture
def wizard_cli(paths, monkeypatch):
    command = import_module("aws_cli_tools.commands.sso_handoff")
    stdin = Mock()
    stdin.isatty.return_value = True
    monkeypatch.setattr(command, "sys", SimpleNamespace(platform="darwin", stdin=stdin))
    monkeypatch.setenv("HOME", str(paths.home))
    monkeypatch.setattr(command.shutil, "which", lambda _: sys.executable)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(handoff.subprocess, "run", run)
    return stdin, run


def test_login_creates_missing_settings_and_continues(paths, wizard_cli):
    _, run = wizard_cli
    paths.settings.unlink()
    result = CliRunner().invoke(app, ["sso-handoff", "login"], input=f"chosen\n{ACCOUNT}\n{ROLE}\n\n")

    assert result.exit_code == 0, result.output
    assert "Saved handoff settings" in result.output
    assert handoff.load_settings(paths) == handoff.Settings("chosen", ACCOUNT, ROLE, sys.executable, "us-west-2")
    assert stat.S_IMODE(paths.settings.stat().st_mode) == 0o600
    assert run.call_args.args[0] == [sys.executable, "sso", "login", "--profile", "chosen"]


def test_login_bypasses_wizard_for_existing_settings(paths, wizard_cli):
    _, run = wizard_cli
    before = paths.settings.read_bytes()
    result = CliRunner().invoke(app, ["sso-handoff", "login"])

    assert result.exit_code == 0, result.output
    assert "AWS SSO profile name" not in result.output
    assert paths.settings.read_bytes() == before
    run.assert_called_once()


def test_login_wizard_does_not_save_mismatched_role(paths, wizard_cli):
    _, run = wizard_cli
    paths.settings.unlink()
    result = CliRunner().invoke(app, ["sso-handoff", "login"], input=f"chosen\n{ACCOUNT}\nOtherRole\n\n")

    assert result.exit_code == 1
    assert "does not match" in result.stderr
    assert not paths.settings.exists()
    run.assert_not_called()


def test_login_without_terminal_explains_first_time_setup(paths, wizard_cli):
    stdin, run = wizard_cli
    stdin.isatty.return_value = False
    paths.settings.unlink()
    result = CliRunner().invoke(app, ["sso-handoff", "login"])

    assert result.exit_code == 1
    assert "in a terminal" in result.stderr
    assert not paths.settings.exists()
    run.assert_not_called()


def test_refresh_verifies_exact_export_and_replaces_atomically(paths, monkeypatch):
    paths.handoff.mkdir()
    paths.credentials.write_text("previous")
    previous_inode = paths.credentials.stat().st_ino
    exported = credentials()
    run = Mock(side_effect=[response({**exported, "Extra": "ignored"}), response({"Account": ACCOUNT, "Arn": ARN})])
    monkeypatch.setattr(handoff.subprocess, "run", run)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "parent-admin")
    monkeypatch.setenv("AWS_PROFILE", "parent-profile")
    monkeypatch.setenv("AWS_ENDPOINT_URL_STS", "https://untrusted.example")
    real_replace = os.replace

    def check_replace(source, destination):
        if destination == paths.credentials:
            assert paths.credentials.read_text() == "previous"
            assert source.parent == paths.root
            assert stat.S_IMODE(source.stat().st_mode) == 0o600
            assert json.loads(source.read_text()) == exported
        real_replace(source, destination)

    monkeypatch.setattr(handoff.os, "replace", check_replace)
    handoff.refresh(paths)

    export_call, sts_call = run.call_args_list
    assert export_call.args[0][1:] == ["configure", "export-credentials", "--profile", "chosen", "--format", "process"]
    assert "AWS_ACCESS_KEY_ID" not in export_call.kwargs["env"]
    assert sts_call.args[0][1:] == ["sts", "get-caller-identity", "--region", "us-west-2", "--output", "json"]
    env = sts_call.kwargs["env"]
    assert env["AWS_ACCESS_KEY_ID"] == exported["AccessKeyId"]
    assert env["AWS_SECRET_ACCESS_KEY"] == exported["SecretAccessKey"]
    assert env["AWS_SESSION_TOKEN"] == exported["SessionToken"]
    assert env["AWS_CONFIG_FILE"] == env["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull
    assert "AWS_PROFILE" not in env and "AWS_ENDPOINT_URL_STS" not in env
    assert json.loads(paths.credentials.read_text()) == exported
    assert stat.S_IMODE(paths.credentials.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.handoff.stat().st_mode) == 0o700
    assert paths.credentials.stat().st_ino != previous_inode
    assert exported["SecretAccessKey"] not in paths.last_result.read_text()


@pytest.mark.parametrize(("outputs", "message"), [
    ([response(credentials()), response({"Account": "999999999999", "Arn": ARN})], "do not match"),
    ([response(credentials()), response({"Account": ACCOUNT, "Arn": ARN.replace(ROLE, "AdministratorAccess")})], "do not match"),
    ([response(credentials()), response({"Account": ACCOUNT, "Arn": ARN.replace(ROLE, "ReadOnly_Extended")})], "do not match"),
    ([response(credentials()), response({"Account": ACCOUNT, "Arn": ARN.replace(ACCOUNT, "999999999999")})], "do not match"),
    ([response(credentials()), response({"Account": ACCOUNT})], "Invalid STS"),
    ([response(credentials(expired=True))], "have expired"),
    ([response({"Version": 1})], "Invalid temporary"),
    ([subprocess.CompletedProcess([], 1, b"", b"Token has expired and refresh failed")], "sso-handoff login"),
    ([subprocess.CompletedProcess([], 1, b"secret-in-output", b"secret-in-error")], "credential export failed"),
    ([response(credentials()), subprocess.TimeoutExpired(["sts"], 60)], "STS could not verify"),
])
def test_failed_refresh_keeps_previous_file(paths, monkeypatch, outputs, message):
    paths.handoff.mkdir()
    paths.credentials.write_text("previous")
    inode = paths.credentials.stat().st_ino
    run = Mock(side_effect=outputs)
    monkeypatch.setattr(handoff.subprocess, "run", run)

    with pytest.raises(handoff.HandoffError, match=message):
        handoff.refresh(paths)

    assert paths.credentials.read_text() == "previous"
    assert paths.credentials.stat().st_ino == inode
    assert run.call_count == len(outputs)
    assert "secret-in-" not in paths.last_result.read_text()


def test_atomic_replace_failure_keeps_previous_file(paths, monkeypatch):
    paths.handoff.mkdir()
    paths.credentials.write_text("previous")
    run = Mock(side_effect=[response(credentials()), response({"Account": ACCOUNT, "Arn": ARN})])
    monkeypatch.setattr(handoff.subprocess, "run", run)
    real_replace = os.replace

    def fail_replace(source, destination):
        if destination == paths.credentials:
            raise OSError("replace failed")
        real_replace(source, destination)

    monkeypatch.setattr(handoff.os, "replace", fail_replace)
    with pytest.raises(handoff.HandoffError, match="Could not publish"):
        handoff.refresh(paths)
    assert paths.credentials.read_text() == "previous"
    assert not list(paths.root.glob(".credentials.json.*"))


def test_aws_profile_mismatch_fails_before_export(paths, monkeypatch):
    paths.aws_config.write_text(paths.aws_config.read_text().replace(ROLE, "AdministratorAccess"))
    run = Mock()
    monkeypatch.setattr(handoff.subprocess, "run", run)
    with pytest.raises(handoff.HandoffError, match="does not match"):
        handoff.refresh(paths)
    run.assert_not_called()


def test_container_reader_emits_only_valid_credentials(paths, monkeypatch):
    install_offline(paths, monkeypatch)
    command = [sys.executable, str(paths.handoff / handoff.READER_NAME)]
    data = credentials()
    paths.credentials.write_text(json.dumps(data))
    current = subprocess.run(command, capture_output=True, check=True)
    assert json.loads(current.stdout) == data
    paths.credentials.write_text(json.dumps(credentials(expired=True)))
    expired = subprocess.run(command, capture_output=True, check=False)
    assert expired.returncode == 1
    assert expired.stdout == b""
    assert b"expired" in expired.stderr
    assert b"test-secret-key" not in expired.stderr


def test_cli_group_is_available():
    result = CliRunner().invoke(app, ["sso-handoff", "--help"])
    assert result.exit_code == 0
    for command in ("login", "install", "refresh", "status", "remove"):
        assert command in result.stdout
