import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer

from .. import sso_handoff

app = typer.Typer(help="Hand off verified AWS SSO credentials from macOS to Docker.", no_args_is_help=True)


def _run(action, *args):
    if sys.platform != "darwin":
        typer.echo("sso-handoff requires macOS.", err=True)
        raise typer.Exit(1)
    try:
        return action(sso_handoff.HandoffPaths(Path.home()), *args)
    except sso_handoff.HandoffError as error:
        typer.echo(str(error), err=True)
    except (OSError, subprocess.TimeoutExpired):
        typer.echo("Could not complete the local handoff operation. Check the files and LaunchAgent state.", err=True)
    raise typer.Exit(1)


@app.command()
def login():
    """Set up the handoff on first use and open AWS IAM Identity Center login."""
    _run(_login)
    typer.echo("SSO login completed. Install the LaunchAgent or run refresh.")


def _login(paths):
    if not paths.settings.exists() and not paths.settings.is_symlink():
        if not sys.stdin.isatty():
            raise sso_handoff.HandoffError("Run sso-handoff login in a terminal to complete first-time setup.")
        typer.echo(
            "Configure handoff for an existing read-only AWS SSO profile.\n"
            "If you need to create a profile first, run aws configure sso --profile <name>."
        )
        profile = typer.prompt("AWS SSO profile name")
        account_id = typer.prompt("Expected AWS account ID (12 digits)")
        permission_set = typer.prompt("Expected read-only permission set name")
        aws_cli = typer.prompt("Absolute path to AWS CLI", default=shutil.which("aws"))
        sso_handoff.save_initial_settings(
            paths, profile=profile, account_id=account_id, permission_set=permission_set, aws_cli=aws_cli,
        )
        typer.echo(f"Saved handoff settings to {paths.settings}")
    sso_handoff.login(paths)


@app.command()
def install(
    interval: Annotated[int, typer.Option("--interval", min=60, help="Refresh interval in seconds.")] = sso_handoff.DEFAULT_INTERVAL,
):
    """Install a user LaunchAgent and start its first refresh."""
    executable = Path(sys.executable).absolute().with_name("aws-cli-tools")
    if sys.platform == "darwin" and not executable.is_file():
        typer.echo("Install the CLI with uv sync or uv tool install before installing the LaunchAgent.", err=True)
        raise typer.Exit(1)
    _run(sso_handoff.install, executable, interval)
    typer.echo("LaunchAgent installed. Run status to check the first refresh.")


@app.command()
def refresh():
    """Verify and publish fresh temporary credentials immediately."""
    _run(sso_handoff.refresh)
    typer.echo("Verified temporary credentials published.")


@app.command()
def status():
    """Show LaunchAgent status and credential expiration."""
    for line in _run(sso_handoff.status):
        typer.echo(line)


@app.command()
def remove():
    """Unload the LaunchAgent and remove files from the handoff mount."""
    _run(sso_handoff.remove)
    typer.echo("LaunchAgent and handoff files removed.")
