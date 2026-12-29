import importlib
import configparser
import subprocess
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from aws_cli_tools.app import app


class FakeStsClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def get_session_token(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


class FakeSession:
    def __init__(self, sts_client):
        self.region_name = None
        self._sts_client = sts_client

    def client(self, service_name, region_name=None):
        assert service_name == "sts"
        self.last_region_name = region_name
        return self._sts_client


def test_login_updates_credentials_and_syncs_config(tmp_path, monkeypatch, cli_runner):
    login_module = importlib.import_module("aws_cli_tools.commands.login")

    aws_dir = tmp_path / ".aws"
    credentials_path = aws_dir / "credentials"
    config_path = aws_dir / "config"
    aws_dir.mkdir(parents=True, exist_ok=True)
    config_path.write_text("[profile source]\nregion = us-west-2\noutput = json\n")

    monkeypatch.setattr(login_module, "AWS_DOT_AWS_DIR", aws_dir)
    monkeypatch.setattr(login_module, "AWS_CREDENTIALS_FILE", credentials_path)
    monkeypatch.setattr(login_module, "AWS_CONFIG_FILE", config_path)
    monkeypatch.setattr(login_module, "get_profile_region", lambda profile_name, session=None: "us-west-2")

    sts_client = FakeStsClient(
        response={
            "Credentials": {
                "AccessKeyId": "ASIAEXAMPLE",
                "SecretAccessKey": "secret-key",
                "SessionToken": "session-token",
                "Expiration": "2030-01-01T00:00:00+00:00",
            }
        }
    )
    monkeypatch.setattr(login_module.boto3, "Session", lambda profile_name: FakeSession(sts_client))

    monkeypatch.setenv("AWS_MFA_TOKEN_COMMAND", "unused")
    run = Mock()
    monkeypatch.setattr(login_module.subprocess, "run", run)

    result = cli_runner.invoke(
        app,
        [
            "login",
            "--source-profile",
            "source",
            "--target-profile",
            "sandbox",
            "--duration",
            "3600",
            "--mfa-serial",
            "arn:aws:iam::123456789012:mfa/test-user",
            "--token-code",
            "123456",
        ],
    )

    run.assert_not_called()
    assert result.exit_code == 0
    assert sts_client.calls == [
        {
            "DurationSeconds": 3600,
            "SerialNumber": "arn:aws:iam::123456789012:mfa/test-user",
            "TokenCode": "123456",
        }
    ]

    credentials = configparser.ConfigParser()
    credentials.read(credentials_path)
    assert credentials.get("sandbox", "aws_access_key_id") == "ASIAEXAMPLE"
    assert credentials.get("sandbox", "aws_secret_access_key") == "secret-key"
    assert credentials.get("sandbox", "aws_session_token") == "session-token"

    config = configparser.ConfigParser()
    config.read(config_path)
    assert config.get("profile sandbox", "region") == "us-west-2"
    assert config.get("profile sandbox", "output") == "json"
    assert "Successfully updated [sandbox]" in result.stdout
    assert "Synced config for [profile sandbox] from [profile source]" in result.stdout
    assert "Requesting session token with an MFA code" in result.stdout
    assert "Retrieving an MFA code" not in result.stderr


@pytest.mark.parametrize(
    ("command_result", "expected_code"),
    [
        (None, "123456"),
        (b"012345\n", "012345"),
        (b"debug output\n012345\n", "123456"),
        (subprocess.CalledProcessError(1, "test", output=b"012345"), "123456"),
        (subprocess.TimeoutExpired("test", 10, output=b"012345"), "123456"),
        (FileNotFoundError(), "123456"),
    ],
    ids=["unset", "valid", "bad-output", "failed", "timeout", "missing"],
)
def test_login_uses_mfa_command_or_prompts(tmp_path, monkeypatch, cli_runner, command_result, expected_code):
    login_module = importlib.import_module("aws_cli_tools.commands.login")

    aws_dir = tmp_path / ".aws"
    credentials_path = aws_dir / "credentials"
    config_path = aws_dir / "config"
    aws_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(login_module, "AWS_DOT_AWS_DIR", aws_dir)
    monkeypatch.setattr(login_module, "AWS_CREDENTIALS_FILE", credentials_path)
    monkeypatch.setattr(login_module, "AWS_CONFIG_FILE", config_path)
    monkeypatch.setattr(login_module, "get_profile_region", lambda profile_name, session=None: "ap-northeast-2")

    sts_client = FakeStsClient(
        response={
            "Credentials": {
                "AccessKeyId": "ASIAMFA",
                "SecretAccessKey": "secret-key",
                "SessionToken": "session-token",
                "Expiration": "2030-01-01T00:00:00+00:00",
            }
        }
    )
    monkeypatch.setattr(login_module.boto3, "Session", lambda profile_name: FakeSession(sts_client))

    run = Mock()
    monkeypatch.setattr(login_module.subprocess, "run", run)
    if command_result is None:
        monkeypatch.delenv("AWS_MFA_TOKEN_COMMAND", raising=False)
    else:
        monkeypatch.setenv("AWS_MFA_TOKEN_COMMAND", "test-command | filter")
        if isinstance(command_result, bytes):
            run.return_value = subprocess.CompletedProcess([], 0, stdout=command_result)
        else:
            run.side_effect = command_result

    result = cli_runner.invoke(
        app,
        [
            "login",
            "--source-profile",
            "source",
            "--mfa-serial",
            "arn:aws:iam::123456789012:mfa/test-user",
        ],
        input="123456\n",
    )

    assert result.exit_code == 0
    assert sts_client.calls == [
        {
            "DurationSeconds": 28800,
            "SerialNumber": "arn:aws:iam::123456789012:mfa/test-user",
            "TokenCode": expected_code,
        }
    ]
    assert ("OTP Login" in result.stdout) == (expected_code == "123456")
    assert "Requesting session token with an MFA code" in result.stdout
    assert "012345" not in result.output
    assert ("Retrieving an MFA code" in result.stderr) == (command_result is not None)
    failed = command_result is not None and expected_code == "123456"
    assert ("did not provide a valid OTP" in result.stderr) == failed
    if command_result is None:
        run.assert_not_called()
    else:
        run.assert_called_once_with(
            "test-command | filter",
            shell=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
        )


def test_login_prints_aws_error_and_exits_nonzero(tmp_path, monkeypatch, cli_runner):
    login_module = importlib.import_module("aws_cli_tools.commands.login")

    aws_dir = tmp_path / ".aws"
    aws_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(login_module, "AWS_DOT_AWS_DIR", aws_dir)
    monkeypatch.setattr(login_module, "AWS_CREDENTIALS_FILE", aws_dir / "credentials")
    monkeypatch.setattr(login_module, "AWS_CONFIG_FILE", aws_dir / "config")
    monkeypatch.setattr(login_module, "get_profile_region", lambda profile_name, session=None: "ap-northeast-2")

    error = ClientError(
        {
            "Error": {"Code": "AccessDenied", "Message": "denied"},
            "ResponseMetadata": {"RequestId": "req-123", "HTTPStatusCode": 403},
        },
        "GetSessionToken",
    )
    monkeypatch.setattr(
        login_module.boto3,
        "Session",
        lambda profile_name: FakeSession(FakeStsClient(error=error)),
    )
    print_aws_error = Mock()
    monkeypatch.setattr(login_module, "print_aws_error", print_aws_error)

    result = cli_runner.invoke(
        app,
        [
            "login",
            "--source-profile",
            "source",
            "--mfa-serial",
            "arn:aws:iam::123456789012:mfa/test-user",
            "--token-code",
            "123456",
        ],
    )

    assert result.exit_code == 1
    print_aws_error.assert_called_once()


def test_run_login_can_be_called_directly_without_typer_option_defaults(tmp_path, monkeypatch):
    login_module = importlib.import_module("aws_cli_tools.commands.login")

    aws_dir = tmp_path / ".aws"
    credentials_path = aws_dir / "credentials"
    config_path = aws_dir / "config"
    aws_dir.mkdir(parents=True, exist_ok=True)
    config_path.write_text("[profile source]\nregion = us-west-2\n")

    monkeypatch.setattr(login_module, "AWS_DOT_AWS_DIR", aws_dir)
    monkeypatch.setattr(login_module, "AWS_CREDENTIALS_FILE", credentials_path)
    monkeypatch.setattr(login_module, "AWS_CONFIG_FILE", config_path)
    monkeypatch.setattr(login_module, "get_profile_region", lambda profile_name, session=None: "us-west-2")

    sts_client = FakeStsClient(
        response={
            "Credentials": {
                "AccessKeyId": "ASIADIRECT",
                "SecretAccessKey": "secret-key",
                "SessionToken": "session-token",
                "Expiration": "2030-01-01T00:00:00+00:00",
            }
        }
    )
    monkeypatch.setattr(login_module.boto3, "Session", lambda profile_name: FakeSession(sts_client))

    monkeypatch.setenv("AWS_MFA_TOKEN_COMMAND", "unused")
    run = Mock()
    monkeypatch.setattr(login_module.subprocess, "run", run)
    login_module.run_login(source_profile="source")
    run.assert_not_called()

    credentials = configparser.ConfigParser()
    credentials.read(credentials_path)
    assert credentials.get("default", "aws_access_key_id") == "ASIADIRECT"
    assert sts_client.calls == [{"DurationSeconds": 28800}]


def test_login_warns_before_overwriting_long_lived_profile(tmp_path, monkeypatch, cli_runner):
    login_module = importlib.import_module("aws_cli_tools.commands.login")

    aws_dir = tmp_path / ".aws"
    credentials_path = aws_dir / "credentials"
    config_path = aws_dir / "config"
    aws_dir.mkdir(parents=True, exist_ok=True)
    credentials_path.write_text(
        "[default]\naws_access_key_id = AKIAEXAMPLE\naws_secret_access_key = secret\n"
    )
    config_path.write_text("[profile source]\nregion = us-west-2\n")

    monkeypatch.setattr(login_module, "AWS_DOT_AWS_DIR", aws_dir)
    monkeypatch.setattr(login_module, "AWS_CREDENTIALS_FILE", credentials_path)
    monkeypatch.setattr(login_module, "AWS_CONFIG_FILE", config_path)
    monkeypatch.setattr(login_module, "get_profile_region", lambda profile_name, session=None: "us-west-2")
    monkeypatch.delenv("AWS_MFA_SERIAL", raising=False)
    monkeypatch.setattr(
        login_module.boto3,
        "Session",
        lambda profile_name: FakeSession(
            FakeStsClient(
                response={
                    "Credentials": {
                        "AccessKeyId": "ASIAWARN",
                        "SecretAccessKey": "secret-key",
                        "SessionToken": "session-token",
                        "Expiration": "2030-01-01T00:00:00+00:00",
                    }
                }
            )
        ),
    )

    result = cli_runner.invoke(app, ["login", "--source-profile", "source", "--mfa-serial", ""])

    assert result.exit_code == 0
    assert "WARNING: Profile [default] exists but does not have a session token." in result.stdout
    assert "Overwriting it with temporary STS tokens" in result.stdout


def test_login_skips_config_sync_when_source_section_is_missing(tmp_path, monkeypatch):
    login_module = importlib.import_module("aws_cli_tools.commands.login")

    aws_dir = tmp_path / ".aws"
    credentials_path = aws_dir / "credentials"
    config_path = aws_dir / "config"

    monkeypatch.setattr(login_module, "AWS_DOT_AWS_DIR", aws_dir)
    monkeypatch.setattr(login_module, "AWS_CREDENTIALS_FILE", credentials_path)
    monkeypatch.setattr(login_module, "AWS_CONFIG_FILE", config_path)
    monkeypatch.setattr(login_module, "get_profile_region", lambda profile_name, session=None: "us-west-2")
    monkeypatch.setattr(
        login_module.boto3,
        "Session",
        lambda profile_name: FakeSession(
            FakeStsClient(
                response={
                    "Credentials": {
                        "AccessKeyId": "ASIANOCONFIG",
                        "SecretAccessKey": "secret-key",
                        "SessionToken": "session-token",
                        "Expiration": "2030-01-01T00:00:00+00:00",
                    }
                }
            )
        ),
    )

    login_module.run_login(source_profile="missing")

    assert credentials_path.exists()
    assert not config_path.exists()


def test_login_handles_unexpected_errors(tmp_path, monkeypatch, cli_runner):
    login_module = importlib.import_module("aws_cli_tools.commands.login")

    aws_dir = tmp_path / ".aws"
    aws_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(login_module, "AWS_DOT_AWS_DIR", aws_dir)
    monkeypatch.setattr(login_module, "AWS_CREDENTIALS_FILE", aws_dir / "credentials")
    monkeypatch.setattr(login_module, "AWS_CONFIG_FILE", aws_dir / "config")
    monkeypatch.setattr(login_module.boto3, "Session", lambda profile_name: (_ for _ in ()).throw(RuntimeError("boom")))

    result = cli_runner.invoke(app, ["login", "--source-profile", "source"])

    assert result.exit_code == 1
    assert "An error occurred: boom" in result.stderr
