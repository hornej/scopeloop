"""Off-only SCPI path for a supervised run. No dependence on the worker's sockets."""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import asynccontextmanager
from ipaddress import IPv4Address
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Endpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    address: IPv4Address
    port: int = Field(strict=True, ge=1, le=65535)
    serial: str = Field(pattern=r"^[A-Za-z0-9_.-]+$", max_length=80)

    def key(self, kind: str) -> str:
        return f"{kind}:{self.address}:{self.port}"


Positive = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class Plan(BaseModel):
    """Private configuration. Tolerances are absolute instrument readback limits."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    hmp4040: Endpoint
    dl3021a: Endpoint
    zero_current_a: Positive
    discharged_v: Positive
    heartbeat_s: Positive = Field(default=3.0, ge=0.5, le=10)
    maximum_s: Positive = Field(le=86400)
    io_timeout_s: Positive = Field(default=1.0, ge=0.1, le=3)
    settle_s: Positive = Field(default=5.0, le=30)
    worker: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def check_plan(self):
        if self.hmp4040.key("scpi") == self.dl3021a.key("scpi"):
            raise ValueError("Supply and load require separate endpoints")
        if not self.worker[0].startswith("/") or any("\0" in arg for arg in self.worker):
            raise ValueError("Specify an absolute Linux worker executable and arguments")
        return self

    def resource_keys(self):
        return sorted(
            [
                self.hmp4040.key("power_supply"),
                self.dl3021a.key("load"),
                self.hmp4040.key("scpi"),
                self.dl3021a.key("scpi"),
            ]
        )


@asynccontextmanager
async def connection(device: Endpoint, model: str, trace: list):
    reader, writer = await asyncio.open_connection(str(device.address), device.port, limit=512)

    async def scpi(command):
        entry = {"at": time.time(), "model": model, "command": command}
        trace.append(entry)
        writer.write((command + "\n").encode("ascii"))
        await writer.drain()
        if command.endswith("?"):
            reply = (await reader.readuntil(b"\n")).decode("ascii").strip()
            entry["reply"] = reply
            return reply

    try:
        identity = [x.strip() for x in (await scpi("*IDN?")).split(",")]
        if (
            len(identity) != 4
            or not all(identity)
            or identity[1].upper() != model
            or identity[2] != device.serial
        ):
            raise ValueError(f"Unexpected {model} identity")
        yield scpi
    finally:
        writer.close()


async def preflight(plan, trace):
    """Refuse to adopt an energized bench. Only query state before worker launch."""
    async with asyncio.timeout(plan.io_timeout_s):
        async with connection(plan.dl3021a, "DL3021A", trace) as load:
            if await load(":SOUR:INP:STAT?") not in ("0", "OFF"):
                raise ValueError("Load input must already be off")
        async with connection(plan.hmp4040, "HMP4040", trace) as supply:
            if await supply("OUTP:GEN?") != "0":
                raise ValueError("Supply master must already be off")


async def _cut(plan, trace, load):
    device, model, command = (
        (plan.dl3021a, "DL3021A", ":SOUR:INP:STAT 0")
        if load
        else (plan.hmp4040, "HMP4040", "OUTP:GEN 0")
    )
    async with asyncio.timeout(plan.io_timeout_s):
        async with connection(device, model, trace) as query:
            await query(command)
            # Read back on this connection before closing it. No command replay.
            return await query(command.split()[0] + "?")


def _number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Invalid SCPI measurement")
    return result


async def _load(plan, trace):
    async with connection(plan.dl3021a, "DL3021A", trace) as q:
        return [
            {
                "off": await q(":SOUR:INP:STAT?") in ("0", "OFF"),
                "current_a": _number(await q(":MEAS:CURR?")),
                "voltage_v": _number(await q(":MEAS:VOLT?")),
            }
        ]


async def _supply(plan, trace):
    async with connection(plan.hmp4040, "HMP4040", trace) as q:
        original = await q("INST:NSEL?")
        if original not in ("1", "2", "3", "4"):
            raise ValueError("Invalid supply channel")
        rows = []
        for ch in range(1, 5):
            await q(f"INST:NSEL {ch}")
            if await q("INST:NSEL?") != str(ch):
                raise ValueError("Supply channel selection failed")
            selected = await q("OUTP:SEL?")
            if selected not in ("0", "1"):
                raise ValueError("Invalid channel selection")
            rows.append(
                {
                    "channel": ch,
                    "selected": selected == "1",
                    "off": await q("OUTP?") == "0",
                    "current_a": _number(await q("MEAS:CURR?")),
                    "voltage_v": _number(await q("MEAS:VOLT?")),
                }
            )
        await q(f"INST:NSEL {original}")
        if await q("OUTP:GEN?") != "0":
            raise ValueError("Master off unconfirmed")
        return rows


async def _verify(plan, trace, read):
    result = {"verified": False}
    try:
        async with asyncio.timeout(plan.settle_s):
            while True:
                async with asyncio.timeout(plan.io_timeout_s):
                    rows = await read(plan, trace)
                result["readbacks"] = rows
                if all(
                    r["off"]
                    and abs(r["current_a"]) <= plan.zero_current_a
                    and abs(r["voltage_v"]) <= plan.discharged_v
                    for r in rows
                ):
                    result["verified"] = True
                    break
                await asyncio.sleep(0.2)
    except Exception as exc:
        result["error"] = repr(exc)
    return result


async def shutdown(plan: Plan) -> dict:
    """Attempt both cuts before polling for discharge or doing any file/terminal I/O."""
    trace = []
    result = {"trace": trace, "cuts": {}}
    for name in ("load", "supply"):
        try:
            result["cuts"][name] = await _cut(plan, trace, name == "load")
        except Exception as exc:
            result["cuts"][name] = {"error": repr(exc)}
    load, supply = await asyncio.gather(_verify(plan, trace, _load), _verify(plan, trace, _supply))
    result.update(
        load=load,
        supply=supply,
        verified=load["verified"]
        and supply["verified"]
        and result["cuts"]["load"] in ("0", "OFF")
        and result["cuts"]["supply"] == "0",
    )
    return result
