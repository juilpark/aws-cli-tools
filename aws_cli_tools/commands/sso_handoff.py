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
    """Open AWS IAM Identity Center login on the Mac."""
    _run(sso_handoff.login)
    typer.echo("SSO login completed. Install the LaunchAgent or run refresh.")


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
