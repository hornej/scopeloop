"""SLH1 transcript replays. No physical ports or USB resets."""

import asyncio
import json
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from scopeloop import mcp_server
from scopeloop import portal_hub as hub
from scopeloop.cli import app
from scopeloop.config import Config
from scopeloop.devices import DeviceInfo, DeviceManager
from scopeloop.evidence import validate_bundle
from scopeloop.resources import HostLease, ResourceError, ResourceManager

INFO = "INFO portal-hub-v2.0.1 1 1"


class CDC:
    """Short reads and coalesced records from the v2.0.1 debug firmware."""

    def __init__(self):
        self.lines = {"INFO": [INFO]}
        self.writes = []
        self.pending = b""
        self.closed = True

    def open(self):
        assert self.closed
        self.closed = False

    def close(self):
        self.closed = True

    def reset_input_buffer(self):
        self.pending = b""

    def write(self, packet):
        assert not self.closed
        for request in packet.decode().splitlines():
            magic, token, command = request.split(" ", 2)
            assert magic == "SLH1" and len(token) == 16
            self.writes.append(command)
            for line in self.lines[command]:
                self.pending += f"SLH1 {token} {line}\n".encode()
        return len(packet)

    @property
    def in_waiting(self):
        return min(47, len(self.pending))

    def read(self, n):
        if not self.pending:
            raise OSError("USB disconnected")
        chunk, self.pending = self.pending[:n], self.pending[n:]
        return chunk


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCOPELOOP_LOCK_DIR", str(tmp_path / "locks"))
    cdc = CDC()
    config = Config.model_validate(
        {
            "project": {"name": "offline"},
            "build": {"system": "none"},
            "hardware": {"mcu": "test"},
            "devices": {
                "portal_hub": {
                    "alias": "hub",
                    "type": hub.BOARD,
                    "match": {"vid": "1209", "pid": "0001", "serial": "TEST"},
                }
            },
        }
    )
    Path("scopeloop.yaml").write_text(config.model_dump_json(), encoding="utf8")
    devices = [DeviceInfo("fakeTTY", "1209", "0001", "TEST")]

    async def inventory(self):
        return devices

    monkeypatch.setattr(DeviceManager, "list_devices", inventory)
    monkeypatch.setattr(hub.serial, "Serial", lambda **kwargs: cdc)
    return config, cdc, devices


async def run(config, action, manager=None):
    return await hub.run_hub(config, action, Path("out"), manager or ResourceManager(), "test")


async def test_receive_fd_classic_rtr_and_evidence(setup):
    config, cdc, _ = setup
    cdc.lines["RX 500000 2000000 1000 3"] = [
        "FRAME 134 291 0 2 abcd",
        "FRAME 135 1752286 13 9 000102030405060708090a0b",
        "FRAME 136 42 2 8 -",
        "END 3 2 1",
    ]
    result = await run(config, hub.Listen(bitrate=500000, limit=3))
    a, b, c = result["frames"]
    assert a["can_id"] == 0x123 and a["data"] == "ABCD" and not a["extended"]
    assert b["extended"] and b["fd"] and b["brs"] and b["dlc"] == 9
    assert c["rtr"] and c["data"] == "" and c["dlc"] == 8
    assert result["limit_reached"] and result["queue_drops"] == 2
    assert result["controller_overruns"] == 1 and cdc.closed
    assert validate_bundle(Path("out"))["protocol"] == "SLH1"
    assert json.loads(Path("out/result.json").read_text()) == result
    Path("out/serial.bin").write_bytes(b"")
    with pytest.raises(ValueError, match="hash"):
        validate_bundle(Path("out"))


async def test_idle_bus_has_complete_zero_frame_window(setup):
    config, cdc, _ = setup
    cdc.lines["RX 250000 2000000 1000 128"] = ["END 0 0 0"]
    result = await run(config, hub.Listen(bitrate=250000))
    assert result["frames"] == [] and not result["limit_reached"]
    assert cdc.writes == ["INFO", "RX 250000 2000000 1000 128", "INFO"]


def test_bus_read_cli_consumes_existing_stream_only(setup):
    _, cdc, _ = setup
    cdc.lines["BUS_READ"] = ["FRAME 601 201 0 1 FF", "END 1 0 0"]
    runner = CliRunner()
    assert runner.invoke(app, ["portal-hub", "bus-read"]).exit_code
    assert not cdc.writes
    result = runner.invoke(app, ["portal-hub", "bus-read", "--idle"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert cdc.writes == ["BUS_READ", "INFO"]
    assert data["frame_count"] == 1 and data["frames"][0]["can_id"] == 201
    assert validate_bundle(Path(data["bundle"]))["action"] == "bus_read"


@pytest.mark.parametrize(
    "line",
    [
        "FRAME 1 1 0 2 00",
        "FRAME 2 2048 0 0 -",
        "FRAME 3 2 6 0 -",
        "FRAME 4 1 0 9 -",
        "FRAME 0 1 0 1 ZZ",
        "END 1 0 0",
        "x" * 250,
        "FRAME 0 1 0 1 01",
        "ERR can_start",
    ],
)
async def test_bad_or_truncated_stream_never_completes(setup, line):
    config, cdc, _ = setup
    cdc.lines["RX 500000 2000000 1000 128"] = [line]
    with pytest.raises((ValueError, OSError, RuntimeError)):
        await run(config, hub.Listen(bitrate=500000))
    assert cdc.closed and not Path("out/manifest.json").exists()
    assert Path("out/serial.bin").read_bytes()


@pytest.mark.parametrize("reply", ["INFO other 1 1", "INFO portal-hub-v2.0.1 0 1", "ERR bad"])
async def test_identity_before_any_pulse(setup, reply):
    config, cdc, _ = setup
    cdc.lines["INFO"] = [reply]
    with pytest.raises((ValueError, RuntimeError)):
        await run(config, hub.Pulse(channel=3, duration_ms=250, confirm=True))
    assert cdc.writes == ["INFO"] and cdc.closed


@pytest.mark.parametrize("channel,ms", [(0, 100), (4, 100), (True, 50), (1, 0), (1, 2001)])
def test_dry_limits(channel, ms):
    with pytest.raises(ValueError):
        hub.Pulse(channel=channel, duration_ms=ms, confirm=True)


async def test_stale_ack_and_release_mismatch(setup, monkeypatch):
    config, cdc, _ = setup
    action = hub.Pulse(channel=1, duration_ms=10, confirm=True)
    cdc.lines["PULSE 1 10"] = ["RELEASED 2 10"]
    with pytest.raises(ValueError, match="release unconfirmed"):
        await run(config, action)
    assert cdc.writes == ["INFO", "PULSE 1 10"]
    monkeypatch.setattr(cdc, "read", lambda n: b"SLH1 previous INFO portal-hub-v2.0.1 1 1\n")
    with pytest.raises(ValueError, match="stale"):
        await hub.run_hub(config, action, Path("other"), ResourceManager(), "test")
    assert cdc.writes[-1] == "INFO"


def test_cli_guards_and_release(setup):
    _, cdc, _ = setup
    cdc.lines["PULSE 3 50"] = ["RELEASED 3 50"]
    runner = CliRunner()
    cmd = ["portal-hub", "pulse", "3", "50"]
    for opts in ([], ["--idle"], ["--confirm"]):
        assert runner.invoke(app, cmd + opts).exit_code != 0
    assert cdc.writes == []
    result = runner.invoke(app, cmd + ["--idle", "--confirm"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert not data["contact_measured"] and data["commanded"] == "released"
    assert cdc.writes == ["INFO", "PULSE 3 50"]
    assert validate_bundle(Path(data["bundle"]))["action"] == "pulse"


@pytest.mark.parametrize(
    "change",
    [
        {"data": "0" * 18, "fd": True},
        {"data": "ff" * 12},
        {"data": "a b"},
        {"data": "A"},
        {"data": "AA\n"},
        {"brs": True},
        {"can_id": 2048},
        {"extended": True, "can_id": 2**29},
        {"bitrate": True},
        {"confirm": 1},
        {"confirm": False},
        {"data_bitrate": 125000},
        {"port": "another"},
    ],
)
def test_invalid_transmit(change):
    with pytest.raises(ValueError):
        hub.Send.model_validate(
            {"bitrate": 500000, "can_id": 0, "data": "ff", "confirm": True} | change
        )


async def test_tx_completed_and_no_retry_on_missing_ack(setup):
    config, cdc, _ = setup
    cmd = "TX 500000 2000000 291 0 FFAA"
    cdc.lines[cmd] = ["SENT 291 0 FFAA"]
    action = hub.Send(bitrate=500000, can_id=0x123, data="ffaa", confirm=True)
    assert (await run(config, action))["controller_tx_complete"]
    cdc.lines[cmd] = []
    with pytest.raises(OSError, match="disconnected"):
        await hub.run_hub(config, action, Path("again"), ResourceManager(), "test")
    assert cdc.writes == ["INFO", cmd, "INFO", cmd] and cdc.closed


async def test_busy_absent_ambiguous_and_unpinned(setup):
    config, cdc, devices = setup
    lease = HostLease("serial:fakeTTY")
    lease.acquire()
    try:
        with pytest.raises(ResourceError, match="busy"):
            await run(config, hub.Status())
    finally:
        lease.release()
    devices.append(devices[0])
    with pytest.raises(ValueError, match="Ambiguous"):
        await run(config, hub.Status())
    devices.clear()
    with pytest.raises(RuntimeError, match="absent"):
        await run(config, hub.Status())
    config.devices["portal_hub"].match.serial = None
    with pytest.raises(ValueError, match="Pin the hub"):
        await run(config, hub.Status())
    assert not cdc.writes


async def test_cancel_holds_lease_until_worker_closes(setup, monkeypatch):
    config, cdc, _ = setup
    waiting, release = threading.Event(), threading.Event()
    read = cdc.read

    def paused(n):
        waiting.set()
        assert release.wait(3)
        return read(n)

    monkeypatch.setattr(cdc, "read", paused)
    manager = ResourceManager()
    task = asyncio.create_task(run(config, hub.Status(), manager))
    assert await asyncio.to_thread(waiting.wait, 2)
    task.cancel()
    try:
        with pytest.raises(ResourceError, match="busy"):
            await run(config, hub.Status())
        assert not cdc.closed and not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cdc.closed and not manager.is_locked("serial:" + str(Path("fakeTTY").resolve()))


async def test_mcp_discover_no_access_then_status(setup, monkeypatch):
    config, cdc, _ = setup
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_resource_manager", ResourceManager())
    monkeypatch.setattr(mcp_server, "_session_manager", None)
    prefix = "scopeloop_portal_hub_"
    tools = {t.name for t in await mcp_server.list_tools()}
    assert {prefix + op for op in ("discover", *hub.ACTIONS)} <= tools
    report = await mcp_server._handle_tool(prefix + "discover", {})
    assert report["application_status"] == "not_probed"
    with pytest.raises(ValueError, match="handoff"):
        await mcp_server._handle_tool(prefix + "status", {})
    assert not cdc.writes
    assert (await mcp_server._handle_tool(prefix + "status", {"idle": True}))["can_ready"]
