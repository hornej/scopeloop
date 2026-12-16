"""Loopback-only SCPI replay and real supervisor process loss tests."""

import asyncio
import json
import signal
import sys
from contextlib import AsyncExitStack

import pytest
from typer.testing import CliRunner

from scopeloop.cli import app
from scopeloop.resources import HostLease, ResourceError
from scopeloop.shutdown import Plan, preflight, shutdown


class Bench:
    def __init__(self):
        self.load = self.master = False
        self.selected = 3
        self.history = []
        self.bad = {}

    async def serve(self, model, reader, writer):
        try:
            while data := await reader.readline():
                cmd = data.decode().strip()
                self.history.append(cmd)
                if (model, cmd) in self.bad:
                    reply = self.bad[model, cmd]
                    if reply is None:
                        await reader.read()
                        return
                elif cmd == "*IDN?":
                    reply = f"Vendor,{model},TEST,1.0"
                elif cmd == ":SOUR:INP:STAT 0":
                    self.load = False
                    continue
                elif cmd == "OUTP:GEN 0":
                    self.master = False
                    continue
                elif cmd.startswith("INST:NSEL "):
                    self.selected = int(cmd[-1])
                    continue
                else:
                    reply = {
                        ":SOUR:INP:STAT?": str(int(self.load)),
                        ":MEAS:CURR?": "0.000000",
                        ":MEAS:VOLT?": "0.009248",
                        "OUTP:GEN?": str(int(self.master)),
                        "INST:NSEL?": str(self.selected),
                        "OUTP?": str(int(self.master)),
                        "OUTP:SEL?": "1",
                        "MEAS:VOLT?": "0.000",
                        "MEAS:CURR?": "0.0000",
                    }[cmd]
                writer.write((reply + "\n").encode())
                await writer.drain()
        finally:
            writer.close()


@pytest.fixture
async def bench(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOPELOOP_LOCK_DIR", str(tmp_path / "locks"))
    sim = Bench()
    cfg = {
        "zero_current_a": 0.01,
        "discharged_v": 0.05,
        "heartbeat_s": 1.0,
        "maximum_s": 10.0,
        "io_timeout_s": 0.4,
        "settle_s": 0.5,
        "worker": ["/bin/false"],
    }
    async with AsyncExitStack() as stack:
        for model in ("HMP4040", "DL3021A"):

            def handler(reader, writer, model=model):
                return sim.serve(model, reader, writer)

            server = await asyncio.start_server(handler, "127.0.0.1", 0)
            await stack.enter_async_context(server)
            cfg[model.lower()] = {
                "address": "127.0.0.1",
                "serial": "TEST",
                "port": server.sockets[0].getsockname()[1],
            }
        yield sim, Plan.model_validate(cfg)


async def test_cuts_precede_discharge_checks(bench):
    sim, plan = bench
    await preflight(plan, [])
    sim.load = sim.master = True
    result = await shutdown(plan)
    assert result["verified"] and not sim.load and not sim.master
    assert len(result["supply"]["readbacks"]) == 4 and sim.selected == 3
    assert sim.history.index(":SOUR:INP:STAT 0") < sim.history.index("OUTP:GEN 0")
    assert sim.history.index("OUTP:GEN 0") < sim.history.index(":MEAS:CURR?")


@pytest.mark.parametrize(
    "model,cmd,value",
    [
        ("DL3021A", "*IDN?", "Vendor,DL3021A,WRONG,1.0"),
        ("DL3021A", ":SOUR:INP:STAT?", None),
        ("HMP4040", "*IDN?", None),
        ("HMP4040", "OUTP?", "1"),
        ("HMP4040", "MEAS:VOLT?", "nan"),
        ("HMP4040", "MEAS:VOLT?", "12.1"),
        ("DL3021A", ":MEAS:CURR?", "-0.8"),
        ("DL3021A", ":MEAS:VOLT?", "14.1"),
    ],
)
async def test_unverified(bench, model, cmd, value):
    sim, plan = bench
    sim.master = sim.load = True
    sim.bad[model, cmd] = value
    result = await asyncio.wait_for(shutdown(plan), 2)
    assert not result["verified"]
    assert sim.master == (cmd == "*IDN?" and model == "HMP4040")
    assert sim.load == (cmd == "*IDN?" and model == "DL3021A")
    assert sim.history.count("OUTP:GEN 0") <= 1
    assert sim.history.count(":SOUR:INP:STAT 0") <= 1


async def test_no_adoption_or_missing_consent(bench):
    sim, plan = bench
    sim.master = True
    with pytest.raises(ValueError, match="already be off"):
        await preflight(plan, [])
    assert sim.master and all(cmd.endswith("?") for cmd in sim.history)
    for flag in ("--confirm", "--idle"):
        result = CliRunner().invoke(app, ["supervise", "host", "absent", flag])
        assert result.exit_code and "handoff" in result.output


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux host process")
@pytest.mark.parametrize(
    "case",
    ["eof", "silence", "stale", "hangup", "term", "pipe", "archive", "timeout", "exit", "normal"],
)
async def test_real_controller_loss(bench, tmp_path, case):
    sim, plan = bench
    key = plan.hmp4040.key("power_supply")
    script = f"""
from pathlib import Path
from scopeloop.resources import HostLease
import time
lease = HostLease({key!r})
lease.acquire()
lease.release()
Path('started').touch()
while not Path('exit').exists():
    time.sleep(.02)
raise SystemExit({int(case == "exit")})
"""
    plan.worker[:] = [sys.executable, "-c", script]
    if case == "timeout":
        plan = plan.model_copy(update={"maximum_s": 1.5})
    path = tmp_path / "plan.json"
    path.write_text(plan.model_dump_json())
    p = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "scopeloop.cli",
        "supervise",
        "host",
        str(path),
        "--idle",
        "--confirm",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            ping = await p.stdout.readline()
            assert ping.startswith(b"PING "), await p.stderr.read()
            p.stdin.write(ping)
            next_ping = await p.stdout.readline()
            assert next_ping.startswith(b"PING ")
            while not (tmp_path / "started").exists():
                assert p.returncode is None
                await asyncio.sleep(0.01)
            with pytest.raises(ResourceError):
                HostLease(key).acquire()
            sim.master = sim.load = True
            if case == "archive":
                (session,) = (tmp_path / "sessions").iterdir()
                (session / "shutdown.json").mkdir()
            if case in ("eof", "archive"):
                p.stdin.close()
            elif case == "stale":
                p.stdin.write(ping)
            elif case in ("term", "hangup"):
                p.send_signal(signal.SIGTERM if case == "term" else signal.SIGHUP)
            elif case == "pipe":
                p.stdout._transport.close()
                p.stdin.write(next_ping)
            elif case in ("exit", "normal", "timeout"):
                if case != "timeout":
                    (tmp_path / "exit").touch()
                while next_ping.startswith(b"PING "):
                    p.stdin.write(next_ping)
                    next_ping = await p.stdout.readline()
            rc = await p.wait()
            assert (rc == 0) == (case == "normal")
            assert not sim.master and not sim.load
            assert sim.history.count("OUTP:GEN 0") == 1
            assert sim.history.count(":SOUR:INP:STAT 0") == 1
            if case != "archive":
                (file,) = (tmp_path / "sessions").glob("*/shutdown.json")
                result = json.loads(file.read_text())
                assert result["verified"]
                if case == "silence":
                    assert result["reason"] == "heartbeat expired"
                if case == "timeout":
                    assert result["reason"] == "maximum runtime"
            lease = HostLease(key)
            lease.acquire()
            lease.release()
    finally:
        if p.returncode is None:
            p.terminate()
            await p.wait()
