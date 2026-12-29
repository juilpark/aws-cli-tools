"""Publish verified Identity Center credentials from a macOS user session."""

import json
import os
import plistlib
import re
import stat
import subprocess
import tempfile
import tomllib
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from botocore.configloader import load_config
from botocore.exceptions import ConfigNotFound, ConfigParseError

from . import handoff_reader
from .handoff_reader import CREDENTIAL_FIELDS, CREDENTIALS_NAME, CredentialError, parse_credentials

LABEL = "io.github.juilpark.aws-cli-tools.sso-handoff"
MOUNT_PATH = "/run/aws-handoff"
READER_NAME = "handoff_reader.py"
DEFAULT_INTERVAL = 600


class HandoffError(RuntimeError):
    pass


@dataclass(frozen=True)
class HandoffPaths:
    home: Path

    @property
    def root(self):
        return self.home / ".config/aws-cli-tools/sso-handoff"

    @property
    def handoff(self):
        return self.root / "handoff"

    @property
    def credentials(self):
        return self.handoff / CREDENTIALS_NAME

    @property
    def plist(self):
        return self.home / "Library/LaunchAgents" / f"{LABEL}.plist"

    @property
    def aws_config(self):
        return self.home / ".aws/config"

    @property
    def settings(self):
        return self.root / "settings.toml"

    @property
    def last_result(self):
        return self.root / "last-result.txt"


@dataclass(frozen=True)
class Settings:
    profile: str
    account_id: str
    permission_set: str
    aws_cli: str
    region: str


def load_settings(paths):
    try:
        local = tomllib.loads(paths.settings.read_text())
    except FileNotFoundError:
        raise HandoffError("Run aws-cli-tools sso-handoff login in a terminal to create settings.toml.") from None
    except (OSError, ValueError):
        raise HandoffError("Could not read sso-handoff settings.toml.") from None
    return _validate_settings(paths, local)


def _validate_settings(paths, local):
    try:
        profile, account, permission, aws_cli = (
            local[key] for key in ("profile", "account_id", "permission_set", "aws_cli")
        )
        if not all(isinstance(value, str) and value.strip() for value in (profile, account, permission, aws_cli)):
            raise ValueError
        if not re.fullmatch(r"[0-9]{12}", account) or not re.fullmatch(r"[\w+=,.@-]{1,32}", permission, re.ASCII):
            raise ValueError
        if not Path(aws_cli).is_absolute() or not Path(aws_cli).is_file() or not os.access(aws_cli, os.X_OK):
            raise ValueError
    except (OSError, ValueError, KeyError):
        raise HandoffError("Check profile, account_id, permission_set and absolute aws_cli in settings.toml.") from None

    try:
        config = load_config(str(paths.aws_config))
        section = config["profiles"][profile]
        if section.get("sso_account_id") != account or section.get("sso_role_name") != permission:
            raise HandoffError("AWS SSO profile does not match the configured account and permission set.")
        if section.keys() & {
            "role_arn", "source_profile", "credential_source", "credential_process",
            "web_identity_token_file", "aws_access_key_id", "aws_secret_access_key",
            "aws_session_token", "aws_security_token", "login_session",
        }:
            raise ValueError
        if any(item.get("cli_history") == "enabled" for item in (section, config["profiles"].get("default", {}))):
            raise HandoffError("Disable AWS CLI history for the selected and default profiles before handoff.")
        session_name = section.get("sso_session")
        session = config["sso_sessions"][session_name] if session_name else section
        sso_region = session["sso_region"]
        if not isinstance(session["sso_start_url"], str) or not session["sso_start_url"].startswith("https://"):
            raise ValueError
        region = section.get("region") or sso_region
        if not all(isinstance(value, str) and re.fullmatch(r"[a-z0-9-]+", value) for value in (region, sso_region)):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError, ConfigNotFound, ConfigParseError):
        raise HandoffError("Configure a direct AWS IAM Identity Center profile in ~/.aws/config.") from None
    return Settings(profile, account, permission, aws_cli, region)


def save_initial_settings(paths, *, profile, account_id, permission_set, aws_cli):
    local = {
        "profile": profile,
        "account_id": account_id,
        "permission_set": permission_set,
        "aws_cli": aws_cli,
    }
    _validate_settings(paths, local)
    content = "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in local.items())
    with _locked(paths):
        if paths.settings.exists() or paths.settings.is_symlink():
            raise HandoffError("settings.toml already exists. Run login again to use it.")
        _atomic_write(paths.settings, content.encode())


def _aws_env(paths, *, use_profile):
    return {
        "HOME": str(paths.home),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "AWS_CONFIG_FILE": str(paths.aws_config) if use_profile else os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true",
        "AWS_CLI_AUTO_PROMPT": "off",
        "AWS_PAGER": "",
    }


def login(paths):
    settings = load_settings(paths)
    try:
        result = subprocess.run(
            [settings.aws_cli, "sso", "login", "--profile", settings.profile],
            env=_aws_env(paths, use_profile=True),
            check=False,
        )
    except OSError:
        raise HandoffError("Could not start AWS CLI SSO login.") from None
    if result.returncode:
        raise HandoffError("AWS SSO login failed on the Mac.")


def _aws_json(command, env, failure, *, sso_export=False):
    try:
        result = subprocess.run(command, env=env, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise HandoffError(failure) from None
    if result.returncode:
        stderr = result.stderr.lower()
        expired_session = any(
            marker in stderr
            for marker in (
                b"token has expired", b"token is expired", b"session has expired",
                b"expired or is otherwise invalid",
            )
        )
        missing_token = b"token" in stderr and b"does not exist" in stderr
        if sso_export and (expired_session or missing_token):
            raise HandoffError("AWS SSO session is unavailable or expired. Run aws-cli-tools sso-handoff login on the Mac.")
        raise HandoffError(failure)
    return result.stdout


def _verified_credentials(paths):
    settings = load_settings(paths)
    raw = _aws_json(
        [settings.aws_cli, "configure", "export-credentials", "--profile", settings.profile, "--format", "process"],
        _aws_env(paths, use_profile=True),
        "AWS credential export failed. Check the SSO session and network on the Mac.",
        sso_export=True,
    )
    credentials, _ = parse_credentials(raw)
    env = _aws_env(paths, use_profile=False)
    env.update(dict(zip(
        ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"),
        (credentials[key] for key in CREDENTIAL_FIELDS),
        strict=True,
    )))
    identity_raw = _aws_json(
        [settings.aws_cli, "sts", "get-caller-identity", "--region", settings.region, "--output", "json"],
        env, "STS could not verify the exported temporary credentials.",
    )
    try:
        identity = json.loads(identity_raw)
        arn = identity["Arn"]
        account = identity["Account"]
        if not isinstance(arn, str) or not isinstance(account, str):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise HandoffError("Invalid STS identity response.") from None

    role = re.escape(settings.permission_set)
    expected = rf"arn:aws(?:-[a-z0-9-]+)?:sts::{settings.account_id}:assumed-role/AWSReservedSSO_{role}_[0-9a-fA-F]{{16}}/[^/\s]+"
    if account != settings.account_id or not re.fullmatch(expected, arn):
        raise HandoffError("Exported credentials do not match the configured AWS account and Identity Center role.")
    # STS verification can take time. Check expiration again before publishing.
    return parse_credentials(json.dumps(credentials))[0]


def _atomic_write(path, content, *, staging_directory=None):
    with tempfile.NamedTemporaryFile(dir=staging_directory or path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise HandoffError("The handoff directory must be owned by the current macOS user.")
    path.chmod(0o700)


@contextmanager
def _locked(paths):
    import fcntl

    _private_directory(paths.root)
    fd = os.open(paths.root / "lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def refresh(paths):
    with _locked(paths):
        if not paths.plist.is_file():
            raise HandoffError("Install the LaunchAgent before refreshing credentials.")
        _private_directory(paths.handoff)
        try:
            credentials = _verified_credentials(paths)
            _atomic_write(paths.credentials, json.dumps(credentials).encode(), staging_directory=paths.root)
        except (HandoffError, CredentialError, OSError) as error:
            message = str(error) if isinstance(error, (HandoffError, CredentialError)) else "Could not publish credentials."
            _record_result(paths, message)
            raise HandoffError(message) from None
        _record_result(paths, "Credential refresh succeeded.")


def _record_result(paths, message):
    timestamp = datetime.now(UTC).isoformat(timespec="seconds")
    with suppress(OSError):
        _atomic_write(paths.last_result, f"{timestamp} {message}\n".encode())


def _launchctl(*args):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, timeout=30, check=False).returncode


def _domain():
    return f"gui/{os.getuid()}"


def install(paths, executable, interval=DEFAULT_INTERVAL):
    settings = load_settings(paths)
    with _locked(paths):
        if paths.plist.exists() or _launchctl("print", f"{_domain()}/{LABEL}") == 0:
            raise HandoffError("LaunchAgent already installed. Remove it before reinstalling.")
        _private_directory(paths.handoff)
        _atomic_write(paths.handoff / READER_NAME, Path(handoff_reader.__file__).read_bytes())
        config = (
            f"[profile hermes-handoff]\nregion = {settings.region}\n"
            f"credential_process = /usr/bin/env python3 {MOUNT_PATH}/{READER_NAME}\n"
        )
        _atomic_write(paths.handoff / "config", config.encode())
        paths.plist.parent.mkdir(parents=True, exist_ok=True)
        job = {
            "Label": LABEL,
            "ProgramArguments": [str(executable), "sso-handoff", "refresh"],
            "WorkingDirectory": str(paths.root),
            "EnvironmentVariables": {"HOME": str(paths.home), "PYTHON_DOTENV_DISABLED": "1"},
            "StartInterval": interval,
            "RunAtLoad": True,
            "StandardOutPath": os.devnull,
            "StandardErrorPath": os.devnull,
        }
        _atomic_write(paths.plist, plistlib.dumps(job))
        try:
            if _launchctl("bootstrap", _domain(), str(paths.plist)):
                raise HandoffError("Could not register the LaunchAgent. Install from a logged-in macOS desktop session.")
        except (OSError, subprocess.TimeoutExpired, HandoffError):
            paths.plist.unlink(missing_ok=True)
            raise


def status(paths):
    registered = _launchctl("print", f"{_domain()}/{LABEL}") == 0
    lines = [f"LaunchAgent registered: {'yes' if registered else 'no'}", f"Handoff directory: {paths.handoff}"]
    try:
        _, expires = parse_credentials(paths.credentials.read_bytes())
        lines.append(f"Temporary credentials expire at {expires.isoformat()}.")
    except (OSError, CredentialError):
        lines.append("No usable temporary credentials.")
    if paths.last_result.is_file():
        lines.append(f"Last refresh: {paths.last_result.read_text().strip()}")
    return lines


def remove(paths):
    with _locked(paths):
        target = f"{_domain()}/{LABEL}"
        if _launchctl("print", target) == 0 and _launchctl("bootout", target):
            raise HandoffError("Could not unload the LaunchAgent.")
        paths.plist.unlink(missing_ok=True)
        paths.credentials.unlink(missing_ok=True)
        paths.last_result.unlink(missing_ok=True)
        (paths.handoff / READER_NAME).unlink(missing_ok=True)
        (paths.handoff / "config").unlink(missing_ok=True)
