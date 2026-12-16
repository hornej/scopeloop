"""Leased MAX31856 telemetry, diagnostics and explicitly acknowledged recovery."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Annotated

import serial
import typer

from scopeloop.resources import HostLease
from scopeloop.session import TimelineEvent

PROTOCOL = "scopeloop-max31856-v1"
app = typer.Typer(help="Capture and diagnose a dedicated CircuitPython MAX31856 logger.")


def strict_json(text):
    def reject(value):
        raise ValueError("Nonfinite JSON constant: " + value)

    return json.loads(text, parse_constant=reject)


class TemperatureGuard:
    """Strict validation for clients explicitly requiring valid temperature data."""

    def __init__(self, device, high_c, stale_s=3.0):
        if isinstance(high_c, bool) or not math.isfinite(high_c) or not 0 < stale_s <= 3:
            raise ValueError("Finite limit and freshness in (0, 3] seconds required")
        self.device, self.high_c, self.stale_s = device, high_c, stale_s
        self.last = None
        self.received_at = None

    def accept(self, sample, now, *, resync=False):
        if sample.get("protocol") != PROTOCOL or sample.get("device") != self.device:
            raise ValueError("Unexpected logger protocol/device")
        if sample.get("valid") is not True or sample.get("latched") is not False:
            raise ValueError(
                "Logger fault: " + str(sample.get("error", sample.get("fault_detail")))
            )
        if sample.get("fault_mask") != 0 or sample.get("high_limit_c") != self.high_c:
            raise ValueError("Hardware fault or unexpected configured cutoff")
        if not isinstance(sample.get("faults", {}), dict):
            raise ValueError("Invalid hardware fault flags")
        if any(sample.get("faults", {}).values()):
            raise ValueError("Hardware fault flags set")
        for key in ("tc_c", "cj_c", "uptime_s"):
            value = sample.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("Invalid numeric field: " + key)
            if not math.isfinite(value):
                raise ValueError("Nonfinite field: " + key)
        if sample["tc_c"] >= self.high_c:
            raise ValueError("Temperature cutoff reached")
        if not isinstance(sample.get("boot"), str) or not sample["boot"]:
            raise ValueError("Missing boot identity")
        if type(sample.get("seq")) is not int or sample["seq"] < 1:
            raise ValueError("Invalid sequence")
        if self.last is not None:
            rebooted = sample["boot"] != self.last["boot"]
            elapsed = sample["uptime_s"] - self.last["uptime_s"]
            try:
                self.check_fresh(now)
                if rebooted:
                    raise ValueError("Logger rebooted during capture")
                if sample["seq"] != self.last["seq"] + 1:
                    raise ValueError("Missing/duplicate/out-of-order temperature sample")
                if elapsed <= 0:
                    raise ValueError("Logger monotonic time did not advance")
                if elapsed > self.stale_s:
                    raise ValueError("Source sample gap exceeds freshness limit")
            except ValueError:
                # A gap is still invalid. Only a structurally valid, advancing
                # record can establish a baseline for the next observation.
                if resync and (rebooted or (sample["seq"] > self.last["seq"] and elapsed > 0)):
                    self.last, self.received_at = sample, now
                raise
        self.last, self.received_at = sample, now
        return sample

    def check_fresh(self, now):
        if self.received_at is None or not 0 <= now - self.received_at <= self.stale_s:
            raise ValueError("Temperature data stale/unavailable")


class TemperatureMonitor:
    """Observe faults without interrupting a test; strict stopping is opt-in.

    Raw records and the device latch are never changed. Recovery requires
    an advancing sequence and logger clock after a continuity fault. Identity and
    configured-limit mismatches remain errors regardless of the fault policy.
    """

    def __init__(self, device, high_c, stale_s=3.0, *, stop_on_fault=False):
        self.guard = TemperatureGuard(device, high_c, stale_s)
        self.stop_on_fault = stop_on_fault
        self.last = self.received_at = None
        self.valid = False
        self.error = "Temperature data unavailable"
        self.last_issue = None
        self.samples = self.invalid_samples = self.issue_events = 0

    def _fault(self, error):
        if self.valid or self.error != error or self.issue_events == 0:
            self.issue_events += 1
        self.valid, self.error, self.last_issue = False, error, error
        if self.stop_on_fault:
            raise ValueError(error)

    def accept(self, sample, now):
        if sample.get("protocol") != PROTOCOL or sample.get("device") != self.guard.device:
            raise ValueError("Unexpected logger protocol/device")
        if sample.get("high_limit_c") != self.guard.high_c:
            raise ValueError("Unexpected configured cutoff")
        self.last, self.received_at = sample, now
        self.samples += 1
        try:
            self.guard.accept(sample, now, resync=not self.stop_on_fault)
        except ValueError as error:
            self.invalid_samples += 1
            self._fault(str(error))
        else:
            self.valid, self.error = True, None
        return sample

    def check_fresh(self, now):
        if self.received_at is None or not 0 <= now - self.received_at <= self.guard.stale_s:
            self._fault("Temperature data stale/unavailable")
        return self.valid

    @property
    def temperature_c(self):
        return self.last["tc_c"] if self.valid else None

    def summary(self):
        return {
            "fault_policy": "stop" if self.stop_on_fault else "record",
            "valid": self.valid,
            "error": self.error,
            "last_issue": self.last_issue,
            "samples": self.samples,
            "invalid_samples": self.invalid_samples,
            "issue_events": self.issue_events,
        }


class ThermocoupleConnection:
    """Keep one lease for the complete workflow, including recovery verification."""

    def __init__(self, port, device, output):
        self.port, self.device = port, device
        self.output = Path(output)
        self.lease = HostLease("serial:" + port)
        self.serial = None
        self.raw = self.events = None
        self.pending = b""
        self.temperature_monitor = None

    def __enter__(self):
        self.lease.acquire()
        try:
            self.output.mkdir(parents=True, exist_ok=False)
            self.raw = (self.output / "serial.bin").open("xb")
            self.events = (self.output / "timeline.jsonl").open("x", encoding="utf-8")
            self.serial = serial.Serial(port=None, baudrate=115200, timeout=0.1, write_timeout=3)
            # CircuitPython CDC gates console connection/output on host DTR.
            self.serial.dtr = True
            self.serial.rts = False
            if os.name != "nt":
                self.serial.exclusive = True
            self.serial.port = self.port
            self.serial.open()
            self.serial.reset_input_buffer()
            self.event("connected", {"port": self.port, "expected_device": self.device})
            return self
        except BaseException:
            self.__exit__(*__import__("sys").exc_info())
            raise

    def event(self, name, data):
        event = TimelineEvent(time.time(), "serial", name, data)
        self.events.write(event.to_json_line() + "\n")
        self.events.flush()

    def read(self, deadline):
        while time.monotonic() < deadline:
            if b"\n" in self.pending:
                line, self.pending = self.pending.split(b"\n", 1)
                start = line.find(b"{")
                if start < 0:
                    continue  # CircuitPython banners are preserved in raw evidence.
                row = strict_json(line[start:].decode("utf-8"))
                if not isinstance(row, dict):
                    raise ValueError("Expected JSON object")
                self.event("rx", {"monotonic": time.monotonic(), "record": row})
                if (
                    row.get("kind") == "thermocouple"
                    and row.get("ok") is False
                    and "device" not in row
                    and "id" not in row
                ):
                    # A truncated prior console command may emit an uncorrelated
                    # parser error. Preserve it, but never accept it as telemetry
                    # or as an acknowledgement of this client's request.
                    return {"kind": "console_error", "unidentified_record": row}
                if row.get("kind") in ("identity", "temperature", "thermocouple"):
                    if row.get("device") != self.device or row.get("protocol") != PROTOCOL:
                        raise ValueError("Unexpected logger identity/protocol")
                    return row
                continue
            chunk = self.serial.read(1024)
            if chunk:
                self.raw.write(chunk)
                self.raw.flush()
                self.pending += chunk
                if len(self.pending) > 16384:
                    raise ValueError("Unterminated/oversized serial record")
        raise TimeoutError("Logger response deadline expired")

    def request(self, action, **kwargs):
        request_id = uuid.uuid4().hex
        request = {"thermocouple": action, "id": request_id, **kwargs}
        # Invalidate an abandoned command even if only its final newline is missing.
        # Older firmware rejects the resulting line as malformed JSON.
        encoded = (
            "#\n" + json.dumps(request, allow_nan=False, separators=(",", ":")) + "\n"
        ).encode()
        self.event("tx", request)
        if self.serial.write(encoded) != len(encoded):
            raise OSError("Incomplete command write")
        deadline = time.monotonic() + 3
        while True:
            row = self.read(deadline)
            if row.get("kind") == "thermocouple" and row.get("id") == request_id:
                if row.get("ok") is not True:
                    raise ValueError("Command rejected: " + str(row.get("error")))
                return row

    def recover(self, boot, fault_id, high_c, dut_idle):
        if dut_idle is not True:
            raise ValueError("Explicit idle handoff required; never recover during active heating")
        status = self.request("status")
        if status.get("boot") != boot or status.get("fault_id") != fault_id:
            raise ValueError("Recovery token is stale")
        ack = self.request("recover", boot=boot, fault_id=fault_id, dut_idle=True)
        deadline = time.monotonic() + 8
        while True:
            row = self.read(min(deadline, time.monotonic() + 3))
            if row.get("kind") != "temperature":
                continue
            if row.get("boot") != boot:
                raise ValueError("Unexpected reboot during recovery")
            recovery = row.get("recovery", {})
            if recovery.get("id") != ack["id"]:
                raise ValueError("Unexpected recovery identity")
            if recovery.get("state") == "failed":
                raise ValueError("Recovery failed: " + str(row.get("error")))
            if recovery.get("state") == "verified":
                if recovery.get("good_samples", 0) < 3:
                    raise ValueError("Insufficient recovery conversions")
                TemperatureGuard(self.device, high_c).accept(row, time.monotonic())
                return row
            if time.monotonic() >= deadline:
                raise TimeoutError("Recovery verification deadline expired")

    def __exit__(self, kind, error, traceback):
        cleanup_error = None
        actions = []
        if self.events:
            actions.append(lambda: self.event("closed", {"error": str(error) if error else None}))
        actions.extend(
            handle.close for handle in (self.serial, self.raw, self.events) if handle is not None
        )
        actions.append(self.lease.release)
        for action in actions:
            try:
                action()
            except Exception as failure:
                cleanup_error = cleanup_error or failure
        if self.output.exists() and self.raw:
            files = {}
            for name in ("serial.bin", "timeline.jsonl"):
                path = self.output / name
                if path.exists():
                    files[name] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            manifest = {
                "status": "failed" if error or cleanup_error else "complete",
                "kind": "thermocouple",
                "port": self.port,
                "expected_device": self.device,
                "temperature": (
                    self.temperature_monitor.summary() if self.temperature_monitor else None
                ),
                "files": files,
                "limitations": "No calibrated accuracy or DUT power cutoff is provided.",
            }
            (self.output / "manifest.json").write_text(json.dumps(manifest, indent=2))
        if cleanup_error is not None and error is None:
            raise cleanup_error


@app.command()
def capture(
    port: str, device: str, output: Path, high_c: float, seconds: float = 10,
    stop_on_fault: Annotated[bool, typer.Option("--stop-on-fault")] = False,
):
    """Record through sensor faults; --stop-on-fault requires valid temperatures."""
    if not math.isfinite(seconds) or not 0 < seconds <= 3600:
        raise typer.BadParameter("seconds must be in (0, 3600]")
    monitor = TemperatureMonitor(device, high_c, stop_on_fault=stop_on_fault)
    with ThermocoupleConnection(port, device, output) as connection:
        connection.temperature_monitor = monitor
        started = time.monotonic()
        end = started + seconds
        reported = None

        def report():
            nonlocal reported
            condition = (monitor.valid, monitor.error)
            if condition != reported:
                connection.event("temperature_status", monitor.summary())
                typer.echo(monitor.error or "Temperature data valid", err=True)
                reported = condition

        while (now := time.monotonic()) < end:
            last = started if monitor.received_at is None else monitor.received_at
            expires = last + monitor.guard.stale_s
            deadline = min(end, now + 1)
            if now < expires:
                deadline = min(deadline, expires)
            try:
                row = connection.read(deadline)
            except TimeoutError:
                pass
            else:
                if row.get("kind") == "temperature":
                    received = time.monotonic()
                    if monitor.received_at is None and received > expires:
                        monitor.check_fresh(received)
                        report()
                    monitor.accept(row, received)
                    # Preserve raw evidence in serial.bin and rx events. A logger
                    # may claim valid even after a host-detected sequence gap.
                    if not monitor.valid:
                        row = {
                            **row,
                            "valid": False,
                            "tc_c": None,
                            "cj_c": None,
                            "host_error": monitor.error,
                        }
                    typer.echo(json.dumps(row, allow_nan=False))
            now = time.monotonic()
            if monitor.received_at is not None or now - started >= monitor.guard.stale_s:
                monitor.check_fresh(now)
                report()
        monitor.check_fresh(time.monotonic())
        report()


@app.command()
def diagnose(port: str, device: str, output: Path):
    """Read in-band status/registers. Does not enter REPL or restart the logger."""
    with ThermocoupleConnection(port, device, output) as connection:
        typer.echo(json.dumps(connection.request("status"), allow_nan=False))


@app.command()
def recover(
    port: str,
    device: str,
    output: Path,
    boot: str,
    fault_id: str,
    high_c: float,
    dut_idle: bool = False,
):
    """One explicit reinitialization, followed by three healthy conversions."""
    if not dut_idle:
        raise typer.BadParameter("--dut-idle requires an actual idle handoff")
    with ThermocoupleConnection(port, device, output) as connection:
        typer.echo(json.dumps(connection.recover(boot, fault_id, high_c, dut_idle)))


if __name__ == "__main__":
    app()
