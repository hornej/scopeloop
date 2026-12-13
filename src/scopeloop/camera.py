"""Ephemeral i.MX 95 preview. One SSH producer, latest frame only, no recording."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator

from scopeloop.config import CameraConfig
from scopeloop.resources import HostLease

MAX_FRAME = 2 * 1024 * 1024
MAX_SECONDS = 300
VIEWER_GRACE = 12
FIRST_FRAME_TIMEOUT = 10
FRAME_TIMEOUT = 4
HEADER = re.compile(
    rb"--scopeloop\r\nContent-Type: image/jpeg\r\nContent-Length: ([0-9]{1,7})\r\n\r\n"
)


async def read_part(reader: asyncio.StreamReader) -> bytes:
    """Accept only the fixed GStreamer multipartmux format and complete JPEGs."""
    header = await reader.readuntil(b"\r\n\r\n")
    match = HEADER.fullmatch(header)
    if not match or not 4 < (size := int(match[1])) <= MAX_FRAME:
        raise ValueError("Invalid camera part")
    data = await reader.readexactly(size + 2)
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9\r\n"):
        raise ValueError("Incomplete JPEG")
    return header + data


async def open_camera(config: CameraConfig) -> asyncio.subprocess.Process:
    # The kit restricts the service key to one command. No client-supplied arguments.
    return await asyncio.create_subprocess_exec(
        "ssh",
        "-T",
        "-F",
        str(config.ssh_config),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "IdentitiesOnly=yes",
        config.host,
        "scopeloop-camera-local",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=4096,
    )


async def close_camera(process: asyncio.subprocess.Process) -> None:
    # Drain the pipe while reaping. Process.wait alone can deadlock on a full pipe.
    if process.stdin is not None:
        process.stdin.close()
    try:
        async with asyncio.timeout(3):
            await process.communicate()
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.communicate()


class CameraPreview:
    def __init__(self, config: CameraConfig, job: str):
        self.config = config
        self.job = job
        self.frames = 0
        self.part = None
        self.changed = asyncio.Event()
        self.stopped = asyncio.Event()
        self.viewers = 0
        self.last_viewer = asyncio.get_running_loop().time()

    def stop(self) -> None:
        self.stopped.set()
        self.part = None
        self.changed.set()

    async def stream(self) -> AsyncIterator[bytes]:
        """Slow clients skip old frames instead of growing a buffer."""
        self.viewers += 1
        seen = 0
        try:
            while not self.stopped.is_set():
                if self.frames == seen:
                    await self.changed.wait()
                elif self.part:
                    seen = self.frames
                    yield self.part
            yield b"--scopeloop--\r\n"
        finally:
            self.viewers -= 1
            self.last_viewer = asyncio.get_running_loop().time()

    async def _pump(self, reader: asyncio.StreamReader) -> str:
        clock = asyncio.get_running_loop().time
        while True:
            async with asyncio.timeout(FIRST_FRAME_TIMEOUT if not self.frames else FRAME_TIMEOUT):
                part = await read_part(reader)
            if not self.viewers and clock() - self.last_viewer >= VIEWER_GRACE:
                return "viewer disconnected"
            self.part = part
            self.frames += 1
            self.changed.set()
            self.changed = asyncio.Event()

    async def run(self) -> dict:
        if self.stopped.is_set():
            return {"frames_received": 0, "recorded": False, "ended": "stopped"}
        lease = HostLease(f"camera:{self.config.host.lower()}")
        lease.acquire()
        try:
            process = await open_camera(self.config)
            pump = asyncio.create_task(self._pump(process.stdout))
            stop = asyncio.create_task(self.stopped.wait())
            try:
                done, _ = await asyncio.wait(
                    (pump, stop), timeout=MAX_SECONDS, return_when=asyncio.FIRST_COMPLETED
                )
                if pump in done:
                    reason = pump.result()
                else:
                    reason = "stopped" if stop in done else "time limit"
            finally:
                self.stop()
                pump.cancel()
                stop.cancel()
                await asyncio.gather(pump, stop, return_exceptions=True)
                await close_camera(process)
            return {"frames_received": self.frames, "recorded": False, "ended": reason}
        finally:
            lease.release()
