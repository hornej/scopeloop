"""Offline replays of the multipartmux wire format and shared camera lifecycle."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from scopeloop import camera
from scopeloop.config import CameraConfig, Config
from scopeloop.resources import HostLease, ResourceError
from scopeloop.shared.queue import Bench
from scopeloop.shared.web import make_app
from scopeloop.shared.workflows import RequestError, Workflows

OWNER = "owner@example.com"
AUTH = {"Tailscale-User-Login": OWNER}
OTHER = {"Tailscale-User-Login": "engineer@example.com"}
ORIGIN = "https://bench.example"
ACTION = {**AUTH, "Origin": ORIGIN, "X-ScopeLoop": "dashboard"}
HEADER = b"--scopeloop\r\nContent-Type: image/jpeg\r\nContent-Length: 9050\r\n\r\n"
PART = HEADER + b"\xff\xd8\xff\xe0\x00\x10JFIF" + bytes(9038) + b"\xff\xd9\r\n"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOPELOOP_LOCK_DIR", str(tmp_path / "locks"))
    return CameraConfig(type="imx95", host="kit.invalid", ssh_config=tmp_path / "ssh")


@pytest.fixture
def bench(config, tmp_path):
    data = Config.model_validate(
        {
            "project": {"name": "test"},
            "hardware": {"mcu": "test"},
            "build": {"system": "none"},
            "instruments": {"camera": config},
        }
    )
    return Bench(tmp_path, OWNER, Workflows(data))


class Source:
    def __init__(self):
        self.stdout = asyncio.StreamReader(limit=4096)
        self.stdin = None
        self.closed = False

    async def communicate(self):
        self.closed = True


@pytest.mark.parametrize(
    "change",
    [{"host": "-V"}, {"host": "host;command"}, {"ssh_config": "relative"}, {"command": "x"}],
)
def test_config(config, change):
    with pytest.raises(ValidationError):
        CameraConfig.model_validate({**config.model_dump(), **change})


async def test_pinned_endpoint(config, monkeypatch):
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await camera.open_camera(config)
    command = spawn.await_args.args
    assert command[-2:] == ("kit.invalid", "scopeloop-camera-local")
    assert "StrictHostKeyChecking=yes" in command
    assert "BatchMode=yes" in command
    assert str(config.ssh_config) in command


@pytest.mark.parametrize(
    "bad",
    [
        PART[:-4],
        PART.replace(b"9050", b"9999999"),
        PART.replace(b"jpeg", b"html"),
        PART.replace(b"\xff\xd9", b"xx"),
        b"build banner\n" + PART,
        b"x" * 4097,
    ],
    ids=["truncated", "oversized", "wrong-type", "missing-end", "banner", "long-header"],
)
async def test_bad_parts(bad):
    reader = asyncio.StreamReader(limit=4096)
    reader.feed_data(bad)
    reader.feed_eof()
    with pytest.raises((ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError)):
        await camera.read_part(reader)


async def test_no_takeover_or_saved_video(bench, monkeypatch):
    source = Source()
    start = AsyncMock(return_value=source)
    monkeypatch.setattr(camera, "open_camera", start)
    async with bench.serve():
        bench.set_role(OWNER, "engineer@example.com", "engineer")
        with pytest.raises(RequestError):
            bench.submit("engineer@example.com", "camera", {})
        with pytest.raises(RequestError):
            bench.submit(OWNER, "camera", {"host": "other"})
        job = bench.submit(OWNER, "camera", {})["id"]
        assert bench.detail(OWNER, job)["state"] == "waiting"
        with pytest.raises(RequestError, match="Repeats"):
            bench.review(OWNER, job, allow_repeats=True)
        start.assert_not_called()
        bench.review(OWNER, job)
        task = bench.tasks["camera"]
        preview = bench.camera_preview(OWNER, job)
        stream = preview.stream()
        try:
            source.stdout.feed_data(PART[:80])
            source.stdout.feed_data(PART[80:])
            assert await asyncio.wait_for(anext(stream), 5) == PART
            assert bench.resources.is_locked("camera")
            with pytest.raises(ResourceError):
                HostLease("camera:kit.invalid").acquire()
            with pytest.raises(RequestError):
                bench.review(OWNER, bench.submit(OWNER, "camera", {})["id"])
            with pytest.raises(RequestError):
                bench.camera_preview(OWNER, "stale").stop()
            newer = PART.replace(b"JFIF", b"test")
            source.stdout.feed_data(PART + newer)
            async with asyncio.timeout(2):
                while preview.frames < 3:
                    await asyncio.sleep(0)
            assert await anext(stream) == newer
        finally:
            await stream.aclose()
            preview.stop()
            await asyncio.wait_for(task, 5)
        assert source.closed and not bench.resources.is_locked("camera")
        assert preview.part is None
        assert bench.detail(OWNER, job)["result"] == {
            "frames_received": 3,
            "recorded": False,
            "ended": "stopped",
        }
        assert [p.name for p in (bench.root / "evidence" / job).iterdir()] == ["result.json"]
        lease = HostLease("camera:kit.invalid")
        lease.acquire()
        lease.release()


@pytest.mark.parametrize("end", ["timeout", "eof", "disconnect", "deadline"])
async def test_lifecycle(bench, monkeypatch, end):
    source = Source()
    monkeypatch.setattr(camera, "open_camera", AsyncMock(return_value=source))
    if end == "timeout":
        monkeypatch.setattr(camera, "FIRST_FRAME_TIMEOUT", 0.01)
    if end == "eof":
        source.stdout.feed_data(PART + PART[:100])
        source.stdout.feed_eof()
    if end == "disconnect":
        monkeypatch.setattr(camera, "VIEWER_GRACE", 0)
        source.stdout.feed_data(PART)
    if end == "deadline":
        source.stdout.feed_data(PART)
        monkeypatch.setattr(camera, "MAX_SECONDS", 0.05)
    async with bench.serve():
        job = bench.submit(OWNER, "camera", {})["id"]
        bench.review(OWNER, job)
        await asyncio.wait_for(bench.tasks["camera"], 5)
        view = bench.detail(OWNER, job)
        if end in ("timeout", "eof"):
            assert view["state"] == "failed"
        else:
            assert view["state"] == "complete"
            assert view["result"]["ended"] in ("viewer disconnected", "time limit")
        assert source.closed and not bench.resources.is_locked("camera")


def test_dashboard_permissions(bench, monkeypatch):
    async def open_source(config):
        src = Source()
        src.stdout.feed_data(PART)
        return src

    monkeypatch.setattr(camera, "open_camera", open_source)
    monkeypatch.setattr(camera, "MAX_SECONDS", 0.5)
    with TestClient(make_app(bench, "bench.example"), base_url=ORIGIN) as client:

        def post(**params):
            return client.post("/action", headers=ACTION, json=params)

        assert post(action="role", login="engineer@example.com", role="engineer").is_success
        status = client.get("/status", headers=OTHER).json()
        assert not status["workflows"]["camera"]["allowed"]
        assert "kit.invalid" not in str(status)
        job = post(action="submit", workflow="camera", parameters={}, request_id="test").json()
        path = f"/jobs/{job['id']}/preview.mjpg"
        assert client.get(path, headers=AUTH).status_code == 400
        assert post(action="approve", job=job["id"], idle_handoff=True).is_success
        assert client.get(path).status_code == 403
        assert client.get(path, headers=OTHER).status_code == 400
        assert client.get(path, headers={**AUTH, "Origin": "https://other"}).status_code == 403
        res = client.get(path, headers=AUTH)
        assert res.headers["content-type"] == "multipart/x-mixed-replace; boundary=scopeloop"
        assert "no-store" in res.headers["cache-control"]
        assert res.content == PART + b"--scopeloop--\r\n"
        for _ in range(100):
            if client.get("/jobs/" + job["id"], headers=AUTH).json()["state"] == "complete":
                break
            time.sleep(0.01)
        assert client.get(path, headers=AUTH).status_code == 400
