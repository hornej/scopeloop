"""Local Portal Hub bench commands."""

import asyncio
import json

import typer

from scopeloop.config import load_config
from scopeloop.devices import DeviceManager
from scopeloop.portal_hub import ACTIONS, TEST_USB, local_run
from scopeloop.resources import ResourceManager

app = typer.Typer(help="Portal Entryways Hub v2.0.1 debug firmware.", no_args_is_help=True)


@app.command()
def discover():
    """List private-test USB candidates without opening ports. VID/PID is shared."""
    report = asyncio.run(DeviceManager().diagnose(TEST_USB))
    typer.echo(json.dumps(report, indent=2))
    if report["status"] == "enumeration_failed":
        raise typer.Exit(1)


def _run(name: str, idle: bool, **fields):
    if not idle:
        raise typer.BadParameter("Use --idle only after an explicit idle handoff")
    try:
        action = ACTIONS[name].model_validate(fields)
        result = asyncio.run(local_run(load_config(), action, ResourceManager(), "cli"))
    except Exception as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result, indent=2))


@app.command()
def status(idle: bool = False):
    """Check debug protocol and driver readiness. Does not read contacts."""
    _run("status", idle)


@app.command()
def pulse(channel: int, duration_ms: int, idle: bool = False, confirm: bool = False):
    """Pulse one dry output for 1 to 2000 ms with --confirm."""
    _run("pulse", idle, channel=channel, duration_ms=duration_ms, confirm=confirm)


@app.command()
def bus_read(idle: bool = False):
    """Consume up to 32 frames from an existing SLH1 CAN stream. Never opens the bus."""
    _run("bus_read", idle)


@app.command()
def listen(
    bitrate: int,
    duration_ms: int = 1000,
    limit: int = 128,
    data_bitrate: int = 2000000,
    idle: bool = False,
):
    """Listen without CAN ACK or transmission. BITRATE is in bits per second."""
    _run(
        "listen",
        idle,
        bitrate=bitrate,
        duration_ms=duration_ms,
        limit=limit,
        data_bitrate=data_bitrate,
    )


@app.command()
def send(
    bitrate: int,
    can_id: str,
    data: str,
    extended: bool = False,
    fd: bool = False,
    brs: bool = False,
    data_bitrate: int = 2000000,
    idle: bool = False,
    confirm: bool = False,
):
    """Submit one CAN data frame with --confirm. Use 0x-prefixed IDs or decimal, hex DATA."""
    try:
        identifier = int(can_id, 0)
    except ValueError as exc:
        raise typer.BadParameter("Use a decimal or 0x-prefixed CAN ID") from exc
    _run(
        "send",
        idle,
        bitrate=bitrate,
        can_id=identifier,
        data=data,
        extended=extended,
        fd=fd,
        brs=brs,
        data_bitrate=data_bitrate,
        confirm=confirm,
    )
