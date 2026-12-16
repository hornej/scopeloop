"""ScopeLoop SLH1 USB fixture protocol. Board GPIO and CAN routing live in firmware."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Literal, Self

import serial
from pydantic import BaseModel, ConfigDict, Field, model_validator

from scopeloop.config import Config
from scopeloop.devices import DeviceInfo, DeviceManager, DeviceMatch
from scopeloop.resources import HostLease, ResourceManager
from scopeloop.saleae_labels import sha256
from scopeloop.session import Session, TimelineEvent

BOARD = "portal-hub-v2.0.1"
# Shared pid.codes test identity, for private testing only. Never unique or for production.
TEST_USB = DeviceMatch(vid="1209", pid="0001")
LENGTHS = (*range(9), 12, 16, 20, 24, 32, 48, 64)


class Status(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class BusRead(Status):
    """Drain one FIFO batch from a stream already opened by the bench owner."""


class Confirmed(Status):
    confirm: Literal[True]

    @model_validator(mode="before")
    @classmethod
    def explicit_confirmation(cls, data):
        if isinstance(data, dict) and data.get("confirm") is not True:
            raise ValueError("Explicit confirmation required for a pulse or CAN transmission")
        return data


class Pulse(Confirmed):
    channel: int = Field(ge=1, le=3)
    duration_ms: int = Field(ge=1, le=2000)


class Bus(Status):
    bitrate: int = Field(ge=125000, le=1000000)
    data_bitrate: int = Field(default=2000000, ge=125000, le=5000000)

    @model_validator(mode="after")
    def check_rates(self) -> Self:
        if self.data_bitrate < self.bitrate:
            raise ValueError("Data bitrate must be at least the nominal bitrate")
        return self


class Listen(Bus):
    duration_ms: int = Field(default=1000, ge=1, le=30000)
    limit: int = Field(default=128, ge=1, le=512)


class Send(Bus, Confirmed):
    can_id: int = Field(ge=0, le=0x1FFFFFFF)
    data: str = Field(max_length=128, pattern=r"^([0-9a-fA-F]{2})*$")
    extended: bool = False
    fd: bool = False
    brs: bool = False

    @model_validator(mode="after")
    def check_frame(self) -> Self:
        if not self.extended and self.can_id > 0x7FF:
            raise ValueError("Standard CAN ID exceeds 11 bits")
        if self.brs and not self.fd:
            raise ValueError("BRS requires CAN FD")
        if len(self.data) // 2 not in (LENGTHS if self.fd else LENGTHS[:9]):
            raise ValueError("Invalid CAN payload length for this frame format")
        return self


ACTIONS = {"status": Status, "pulse": Pulse, "listen": Listen, "send": Send, "bus_read": BusRead}
ACTION_NAMES = {model: name for name, model in ACTIONS.items()}


def configured_hub(config: Config | None) -> DeviceMatch:
    device = config.devices.get("portal_hub") if config else None
    if not device or device.type != BOARD:
        raise ValueError(f"Configure devices.portal_hub with type {BOARD}")
    match = DeviceMatch(**device.match.model_dump())
    if not (match.serial or match.by_id):
        raise ValueError("Pin the hub by USB serial or by_id before opening any port")
    if not match.vid or not match.pid:
        raise ValueError("Configure the hub USB vid and pid")
    return match


def _uint(value: str, maximum: int = 0xFFFFFFFF) -> int:
    if not value.isdecimal() or int(value) > maximum:
        raise ValueError("Invalid SLH1 numeric field")
    return int(value)


def _frame(parts: list[str]) -> dict:
    _, stamp, identifier, flags, dlc, data = parts
    bits = _uint(flags, 15)
    extended, rtr, fd, brs = (bool(bits & mask) for mask in (1, 2, 4, 8))
    if (rtr and fd) or (brs and not fd):
        raise ValueError("Invalid CAN frame flags")
    code = _uint(dlc, 15 if fd else 8)
    length = 0 if rtr else LENGTHS[code]
    if not re.fullmatch(r"[0-9a-fA-F]{2}" * length if length else "-", data):
        raise ValueError("CAN data disagrees with DLC")
    return {
        "uptime_ms": _uint(stamp),
        "can_id": _uint(identifier, 0x1FFFFFFF if extended else 0x7FF),
        "extended": extended,
        "rtr": rtr,
        "fd": fd,
        "brs": brs,
        "dlc": code,
        "data": data.upper() if length else "",
    }


class Link:
    """One non-retrying connection. Every command has a new correlation token."""

    def __init__(self, port, raw, events):
        self.port, self.raw, self.events = port, raw, events
        self.pending = bytearray()

    def record(self, direction, line):
        event = TimelineEvent(time.time(), "serial", direction, {"line": line})
        self.events.write(event.to_json_line() + "\n")

    def _receive(self, prefix: str, deadline: float) -> list[str]:
        while time.monotonic() < deadline:
            if b"\n" not in self.pending:
                chunk = self.port.read(max(1, min(4096, self.port.in_waiting)))
                self.raw.write(chunk)
                self.pending.extend(chunk)
                if time.monotonic() >= deadline:
                    break
            end = self.pending.find(b"\n")
            if end > 224 or (end == -1 and len(self.pending) > 224):
                raise ValueError("Oversize hub response")
            if end == -1:
                continue
            line = self.pending[:end].decode("ascii")
            del self.pending[: end + 1]
            self.record("rx", line)
            if not line.startswith(prefix):
                raise ValueError("Unexpected hub protocol or stale reply")
            parts = line[len(prefix) :].split(" ")
            if parts[0] == "ERR":
                raise RuntimeError("Hub error: " + " ".join(parts[1:]))
            return parts
        raise TimeoutError("No complete hub response, outcome unknown. Do not retry automatically.")

    def _check_empty(self):
        # Include bytes already queued by the driver, even on a chunk boundary.
        queued = self.port.in_waiting
        if queued:
            extra = self.port.read(min(4096, queued))
            self.raw.write(extra)
            self.pending.extend(extra)
        if self.pending or queued:
            raise ValueError("Residual Portal response")

    def request(self, command: str, timeout: float):
        if not math.isfinite(timeout) or timeout <= 0 or "\n" in command or "\r" in command:
            raise ValueError("Invalid Portal request")
        if command == "BUS_READ" or command.startswith("RX "):
            yield from self._paired_read(command, timeout)
            return
        prefix = f"SLH1 {secrets.token_hex(8)} "
        message = prefix + command
        data = (message + "\n").encode("ascii")
        self.record("tx", message)
        if self.port.write(data) != len(data):
            raise OSError("Short hub write, outcome unknown")
        deadline = time.monotonic() + timeout
        while True:
            yield self._receive(prefix, deadline)

    def _paired_read(self, command: str, timeout: float) -> list[list[str]]:
        """Only expose records after END and a separately correlated INFO."""
        streaming = command == "BUS_READ"
        limit = 32 if streaming else _uint(command.split()[-1], 512)
        self._check_empty()
        first, second = (f"SLH1 {secrets.token_hex(8)} " for _ in range(2))
        messages = (first + command, second + "INFO")
        data = ("\n".join(messages) + "\n").encode("ascii")
        if first == second or (streaming and len(data) > 64):
            raise ValueError("Invalid Portal batch request")
        for message in messages:
            self.record("tx", message)
        deadline = time.monotonic() + timeout
        if self.port.write(data) != len(data):
            raise OSError("Short Portal read request, batch outcome unknown")
        records = []
        while True:
            parts = self._receive(first, deadline)
            if parts[0] == "END":
                if len(parts) != 4 or parts[1] != str(len(records)):
                    raise ValueError("Inconsistent Portal CAN count")
                _uint(parts[2])
                _uint(parts[3])
                if streaming and parts[2:] != ["0", "0"]:
                    raise ValueError("Portal CAN queue drop or controller overrun")
                break
            if parts[0] != "FRAME" or len(records) >= limit:
                raise ValueError("Unexpected Portal CAN record")
            _frame(parts)
            records.append(parts)
        info = self._receive(second, deadline)
        if info != ["INFO", BOARD, "1", "1"] and (streaming or info != ["INFO", BOARD, "0", "1"]):
            raise ValueError("Unexpected Portal identity or readiness after CAN batch")
        self._check_empty()
        return [*records, parts]

    def read_batch(self, timeout: float = 0.55) -> list[dict]:
        """Read up to 32 frames without opening, closing or transmitting on the bus."""
        return [_frame(p) for p in self.request("BUS_READ", timeout) if p[0] == "FRAME"]

    def execute(self, action: Status) -> dict:
        if isinstance(action, BusRead):
            frames = self.read_batch()
            return {
                "board": BOARD,
                "relay_ready": True,
                "can_ready": True,
                "frames": frames,
                "frame_count": len(frames),
                "limit_reached": len(frames) == 32,
                "queue_drops": 0,
                "controller_overruns": 0,
            }
        info = next(self.request("INFO", 2))
        if len(info) != 4 or info[:2] != ["INFO", BOARD]:
            raise ValueError("Unexpected Portal Hub identity")
        result = {
            "board": BOARD,
            "relay_ready": bool(_uint(info[2], 1)),
            "can_ready": bool(_uint(info[3], 1)),
        }
        if isinstance(action, Bus) and not result["can_ready"]:
            raise RuntimeError("Hub CAN controller unavailable")
        if isinstance(action, Pulse):
            if not result["relay_ready"]:
                raise RuntimeError("Hub dry outputs unavailable")
            fields = [str(action.channel), str(action.duration_ms)]
            reply = next(self.request("PULSE " + " ".join(fields), 2 + action.duration_ms / 1000))
            if reply != ["RELEASED", *fields]:
                raise ValueError("Dry output release unconfirmed")
            result.update(commanded="released", contact_measured=False)
        elif isinstance(action, Send):
            flags = int(action.extended) | (action.fd << 2) | (action.brs << 3)
            fields = [str(action.can_id), str(flags), action.data.upper() or "-"]
            cmd = f"TX {action.bitrate} {action.data_bitrate} " + " ".join(fields)
            if next(self.request(cmd, 2)) != ["SENT", *fields]:
                raise ValueError("CAN transmission unconfirmed")
            result["controller_tx_complete"] = True
        elif isinstance(action, Listen):
            frames = []
            cmd = f"RX {action.bitrate} {action.data_bitrate} {action.duration_ms} {action.limit}"
            for parts in self.request(cmd, 4 + action.duration_ms / 1000):
                if parts[0] == "END" and len(parts) == 4 and _uint(parts[1]) == len(frames):
                    result.update(
                        frames=frames,
                        frame_count=len(frames),
                        limit_reached=len(frames) == action.limit,
                        queue_drops=_uint(parts[2]),
                        controller_overruns=_uint(parts[3]),
                    )
                    break
                if parts[0] != "FRAME" or len(frames) >= action.limit:
                    raise ValueError("Unexpected CAN record or inconsistent frame count")
                frames.append(_frame(parts))
        return result


def _exchange(device: DeviceInfo, action: Status, output: Path) -> dict:
    """Own the actual tty and by-id alias until all files and the port close."""
    with ExitStack() as stack:
        for path in sorted({device.port, os.path.realpath(device.port)}):
            lease = HostLease("serial:" + path)
            lease.acquire()
            stack.callback(lease.release)
        output.mkdir(parents=True, exist_ok=False)
        raw = stack.enter_context((output / "serial.bin").open("xb"))
        events = stack.enter_context((output / "timeline.jsonl").open("x", encoding="utf8"))
        port = serial.Serial(port=None, baudrate=115200, timeout=0.05, write_timeout=1)
        port.dtr = port.rts = False
        if os.name != "nt":
            port.exclusive = True
        port.port = device.port
        port.open()
        stack.callback(port.close)
        if not isinstance(action, BusRead):
            port.reset_input_buffer()
        result = Link(port, raw, events).execute(action)
        raw.flush()
        events.flush()
        (output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf8")
        manifest = {
            "status": "complete",
            "protocol": "SLH1",
            "serial": device.serial,
            "by_id": device.by_id,
            "action": ACTION_NAMES[type(action)],
            "parameters": action.model_dump(),
            "files": {
                name: sha256(output / name)
                for name in ("serial.bin", "timeline.jsonl", "result.json")
            },
        }
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
        return result


async def run_hub(
    config: Config,
    action: Status,
    output: Path,
    manager: ResourceManager,
    client_id: str,
) -> dict:
    device = await DeviceManager().find_device(configured_hub(config))
    if device is None:
        raise RuntimeError("Configured Portal Hub USB identity absent")
    key = "serial:" + os.path.realpath(device.port)

    async def lock_only(*args):
        raise RuntimeError("Hub connections belong to a single workflow")

    if manager.get_resource_info(key) is None:
        await manager.register(key, BOARD, lock_only, lock_only)
    async with manager.lock(key, client_id, timeout=0.1):
        # Never release ownership while the blocking serial worker is still active.
        worker = asyncio.create_task(asyncio.to_thread(_exchange, device, action, output))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await worker
            raise


async def local_run(
    config: Config | None,
    action: Status,
    manager: ResourceManager,
    client_id: str,
    session: Session | None = None,
) -> dict:
    configured_hub(config)
    assert config is not None
    own_session = session is None
    if session is None:
        session = await Session.create(Path("sessions"), project_name=config.project.name)
        await session.start()
    name = ACTION_NAMES[type(action)]
    output = session.session_dir / ("portal-" + secrets.token_hex(6))
    await session.log_event("serial", "portal_start", {"action": name, "bundle": output.name})
    try:
        result = await run_hub(config, action, output, manager, client_id)
    except BaseException as exc:
        await session.log_event("serial", "portal_failed", {"error": str(exc)})
        if own_session:
            await session.end("failure")
        raise
    await session.log_event("serial", "portal_complete", {"bundle": output.name})
    if own_session:
        await session.end()
    return {**result, "bundle": str(output)}
