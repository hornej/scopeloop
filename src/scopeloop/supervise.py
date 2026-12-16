"""Local-only supervised launch. The Linux parent survives loss of the controlling SSH channel."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import select
import shlex
import signal
import subprocess
import sys
import time
from contextlib import AsyncExitStack, suppress
from pathlib import Path

import typer

from scopeloop.resources import HostLease, ResourceManager
from scopeloop.session import Session
from scopeloop.shutdown import Plan, preflight, shutdown

app = typer.Typer(help="Run an approved local load-test worker under a Linux disconnect guard.")


class Controller:
    """One unpredictable challenge outstanding. Old or queued heartbeats cannot renew it."""

    def __init__(self, rx: int, tx: int):
        self.rx = rx
        self.tx = tx
        self.stop = None

    def interrupted(self, sig, _frame):
        self.stop = signal.Signals(sig).name

    def monitor(self, plan, worker=None):
        start = time.monotonic()
        end = start + plan.maximum_s
        deadline = start + plan.heartbeat_s
        due = start
        expected = b""
        while True:
            now = time.monotonic()
            if self.stop:
                return self.stop
            if now >= end:
                return "maximum runtime"
            if now >= deadline:
                return "heartbeat expired"
            if worker is not None and worker.poll() is not None:
                return "completed" if worker.returncode == 0 else "worker failure"
            if not expected and now >= due:
                expected = b"PING " + secrets.token_hex(16).encode() + b"\n"
                if os.write(self.tx, expected) != len(expected):
                    raise BrokenPipeError("Incomplete challenge")
            wait = min(0.05, deadline - now, end - now)
            if not select.select([self.rx], [], [], wait)[0]:
                continue
            data = os.read(self.rx, 128)
            if not data:
                return "controller disconnected"
            if not expected.startswith(data):
                return "unexpected heartbeat"
            expected = expected[len(data) :]
            if not expected:
                now = time.monotonic()
                if now >= deadline or now >= end or self.stop:
                    return "late heartbeat"
                if worker is None:
                    return "ready"
                deadline = now + plan.heartbeat_s
                due = now + plan.heartbeat_s / 3


async def _claim(stack, manager, owner, plan):
    async def unused(*args):
        raise RuntimeError("Endpoint owned by supervised worker")

    descriptors = {}
    for key in plan.resource_keys():
        if manager.get_resource_info(key) is None:
            await manager.register(key, "scpi", unused, unused)
        await stack.enter_async_context(manager.lock(key, owner, timeout=0.1))
        lease = HostLease(key)
        lease.acquire()
        stack.callback(lease.release)
        name, fd = lease.worker_descriptor()
        descriptors[name] = fd
    return descriptors


def _stop_group(worker):
    # A worker blocked on USB, disk, stdout or a stale socket must not re-enable
    # a supply after cutoff. All descendants must stay in this process group.
    with suppress(ProcessLookupError):
        os.killpg(worker.pid, signal.SIGKILL)
    worker.wait(timeout=0.5)


async def _run(plan, session, controller, manager):
    async with AsyncExitStack() as stack:
        descriptors = await _claim(stack, manager, session.session_id, plan)
        trace = []
        await preflight(plan, trace)
        output = session.session_dir / "shutdown.json"
        log = stack.enter_context((session.session_dir / "worker.log").open("xb"))
        await session.log_event("supervisor", "preflight", {"trace": trace})
        # Do not wait for the client or write evidence between loss and cutoff.
        ready = controller.monitor(plan)
        if ready != "ready" or controller.stop:
            raise RuntimeError(f"Worker not launched: {ready}")
        worker = None
        reason = "launch failed"
        errors = []
        try:
            worker = subprocess.Popen(
                plan.worker,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                pass_fds=tuple(descriptors.values()),
                env={**os.environ, **{k: str(v) for k, v in descriptors.items()}},
            )
            reason = controller.monitor(plan, worker)
        except BaseException as exc:
            reason = repr(exc)
        finally:
            if worker is not None:
                try:
                    _stop_group(worker)
                except BaseException as exc:
                    errors.append(repr(exc))
            # Shield cleanup and keep all leases until even cancellation has drained.
            task = asyncio.create_task(shutdown(plan))
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
            report = task.result()
            report.update(
                reason=reason,
                worker_stop_errors=errors,
                worker_exit=worker.returncode if worker else None,
                zero_current_a=plan.zero_current_a,
                discharged_v=plan.discharged_v,
            )
            if errors:
                report["verified"] = False
            output.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
            await session.log_event(
                "supervisor",
                "shutdown",
                {
                    "reason": reason,
                    "verified": report["verified"],
                    "report": output.name,
                },
            )
            if cancelled:
                raise asyncio.CancelledError
        return report


async def supervise(plan: Plan, controller: Controller, sessions: Path) -> dict:
    session = await Session.create(sessions, project_name="supervised-load-test")
    await session.start()
    ok = False
    try:
        report = await _run(plan, session, controller, ResourceManager())
        ok = report["verified"] and report["reason"] == "completed"
        return {
            "session": session.session_id,
            "verified": report["verified"],
            "reason": report["reason"],
            "success": ok,
        }
    finally:
        await session.end("success" if ok else "failure")


def _approval(idle, confirm):
    if not idle or not confirm:
        raise typer.BadParameter("Require an idle handoff and approval of the worker and shutdown")


@app.command()
def host(plan: Path, idle: bool = False, confirm: bool = False):
    """Linux instrument host. Use the client subcommand over a dedicated SSH channel."""
    _approval(idle, confirm)
    if not sys.platform.startswith("linux") or os.isatty(0) or os.isatty(1):
        raise typer.BadParameter("Requires Linux and a dedicated non-PTY control stream")
    plan = plan.resolve(strict=True)
    settings = Plan.model_validate_json(plan.read_bytes())
    control = Controller(0, 1)
    os.umask(0o077)
    os.chdir(plan.parent)
    os.set_blocking(1, False)
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, control.interrupted)
    result = asyncio.run(supervise(settings, control, plan.parent / "sessions"))
    os.write(1, b"RESULT " + json.dumps(result).encode() + b"\n")
    if not result["success"]:
        raise typer.Exit(1)


@app.command()
def client(
    hostname: str,
    executable: str,
    plan: str,
    idle: bool = False,
    confirm: bool = False,
    ssh_config: Path | None = None,
):
    """Keep this desktop client in the foreground. Approve only a reviewed private host plan."""
    _approval(idle, confirm)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*", hostname):
        raise typer.BadParameter("Specify a single SSH host or alias")
    if not all(x.startswith("/") for x in (executable, plan)):
        raise typer.BadParameter("Use absolute remote paths")
    remote = shlex.join([executable, "supervise", "host", plan, "--idle", "--confirm"])
    options = ["-F", str(ssh_config.resolve(strict=True))] if ssh_config else []
    ssh = subprocess.Popen(
        ["ssh", "-T", "-o", "BatchMode=yes", *options, hostname, remote],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        while True:
            line = ssh.stdout.readline(2048)
            if re.fullmatch(rb"PING [0-9a-f]{32}\n", line):
                ssh.stdin.write(line)
                ssh.stdin.flush()
            elif line.startswith(b"RESULT "):
                print(line[7:].decode().strip())
                raise typer.Exit(ssh.wait(timeout=5))
            else:
                raise RuntimeError("Link lost. Verify physical outputs independently.")
    finally:
        if ssh.poll() is None:
            ssh.kill()
            ssh.wait()
