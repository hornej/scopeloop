"""No physical instruments, credentials or tailnet required."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from scopeloop.config import Config
from scopeloop.resources import ResourceError
from scopeloop.saleae_labels import sha256
from scopeloop.shared import workflows
from scopeloop.shared.queue import MAX_REPEATS, Bench, repeatable
from scopeloop.shared.web import make_app
from scopeloop.shared.workflows import Analyst, RequestError, Workflows

OWNER = "owner@example.com"
OTHER = "agent@example.com"
ORIGIN = "https://bench.example"
AUTH = {"Tailscale-User-Login": OWNER}
ACTION = {**AUTH, "Origin": ORIGIN, "X-ScopeLoop": "dashboard"}
LOGIC = {"recipe": "test", "metadata": {"fixture": "demo"}}
SCOPE = {
    "kind": "noise_floor",
    "signal": "example",
    "probe": "10x",
    "connection": "test",
    "ground": "short",
    "limitations": [],
}


@pytest.fixture
def config():
    return Config.model_validate(
        {
            "project": {"name": "testing"},
            "hardware": {"mcu": "test"},
            "build": {"system": "none"},
            "instruments": {
                "oscilloscope": {"type": "siglent-sds1000x", "address": "192.0.2.1"},
                "logic_analyzer": {
                    "type": "saleae",
                    "recipes": {
                        "test": {
                            "digital_channels": [0],
                            "digital_sample_rate": 1000000,
                            "required_metadata": ["fixture"],
                        }
                    },
                },
            },
        }
    )


@pytest.fixture
def flows(config, tmp_path):
    return Workflows(config, Analyst("example", "test", tmp_path / "missing"))


@pytest.fixture
def bench(flows, tmp_path):
    return Bench(tmp_path, OWNER, flows)


@pytest.fixture
def client(bench):
    with TestClient(make_app(bench, "bench.example"), base_url=ORIGIN) as c:
        yield c


def rpc(client, method, params, login=OWNER):
    response = client.post(
        "/mcp",
        headers={"Tailscale-User-Login": login, "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_http_gate(client):
    for path in ["/", "/status", "/mcp", "/bench.js", "/jobs/guess"]:
        assert client.get(path).status_code == 403
        assert client.get(path, headers={"Tailscale-User-Login": OTHER}).status_code == 403
        assert (
            client.get(path, headers={**AUTH, "Origin": "https://attacker.example"}).status_code
            == 403
        )
        assert client.get(path, headers={**AUTH, "Host": "different.example"}).status_code == 403
    assert client.get("/", headers=AUTH).status_code == 200
    assert client.get("/bench.css", headers=AUTH).status_code == 200
    assert client.get("/bench.js", headers=AUTH).status_code == 200
    assert client.post("/action", headers=AUTH, json={}).status_code == 403
    assert client.post("/action", headers=ACTION, json={"huge": "x" * 100001}).status_code == 413
    assert (
        client.post("/action", headers=ACTION, json={"action": "approve", "job": "123"}).status_code
        == 400
    )


async def test_portal_hub_approval_and_evidence(config, tmp_path, monkeypatch):
    from scopeloop.config import DeviceConfig

    name = "portal_hub"
    assert name not in Workflows(config).registry
    config.devices[name] = DeviceConfig(
        alias=name, type="portal-hub-v2.0.1",
        match={"vid": "1209", "pid": "0001", "serial": "TEST"},
    )
    calls = []

    async def fake_hub(config, action, output, manager, job):
        calls.append(action)
        output.mkdir()
        (output / "result.json").write_text("{}", encoding="utf8")
        files = {"result.json": sha256(output / "result.json")}
        (output / "manifest.json").write_text(
            json.dumps({"status": "complete", "files": files}), encoding="utf8"
        )
        return {"frame_count": 1, "frames": [{}]}

    monkeypatch.setattr(workflows, "run_hub", fake_hub)
    b = Bench(tmp_path, OWNER, Workflows(config))
    async with b.serve():
        b.set_role(OWNER, OTHER, "engineer")
        assert b.status(OWNER)["workflows"][name]["handoff_required"]
        with pytest.raises(RequestError, match="denied"):
            b.submit(OTHER, name, {"action": "status"})
        for invalid in [
            {"action": "pulse", "channel": 1, "duration_ms": 10},
            {"action": "status", "port": "/dev/other"},
            {"action": "send", "bitrate": 125000, "can_id": 42, "data": "00"},
        ]:
            with pytest.raises(RequestError):
                b.submit(OWNER, name, invalid)
        params = {"action": "listen", "bitrate": 500000}
        job = b.submit(OWNER, name, params, "listen-1")
        assert job["state"] == "waiting" and not calls
        pulse = b.submit(OWNER, name, {
            "action": "pulse", "channel": 1, "duration_ms": 10, "confirm": True,
        })
        with pytest.raises(RequestError, match="Repeats"):
            b.review(OWNER, pulse["id"], allow_repeats=True)
        assert not calls and not pulse["repeatable"]
        b.cancel(OWNER, pulse["id"])
        b.review(OWNER, job["id"])
        await b.tasks[name]
        done = b.submit(OWNER, name, params, "listen-1")
        assert done["state"] == "complete" and len(calls) == 1
        assert "frames" not in done["result"] and done["result"]["frame_count"] == 1
        assert b.artifact_path(done, "result.json").is_file()
        assert "result" not in b.detail(OTHER, job["id"])


def test_remote_mcp_roles_and_replay(client):
    tools = {t["name"] for t in rpc(client, "tools/list", {})["tools"]}
    assert tools == {"bench_status", "bench_job", "bench_submit", "bench_cancel", "bench_reserve"}
    body = {"action": "role", "login": OTHER, "role": "viewer"}
    assert client.post("/action", headers=ACTION, json=body).status_code == 200
    assert (
        client.post(
            "/action",
            headers={**ACTION, "Tailscale-User-Login": OTHER},
            json={**body, "role": "engineer"},
        ).status_code
        == 400
    )

    def call(name, **args):
        return rpc(client, "tools/call", {"name": name, "arguments": args}, OTHER)

    status = call("bench_status")["structuredContent"]
    assert status["role"] == "viewer" and status["login"] == OTHER
    assert not status["workflows"]["analyze"]["allowed"]
    assert call(
        "bench_submit", workflow="analyze", parameters={"evidence": "data"}, request_id="bill"
    )["isError"]
    submit = call("bench_submit", workflow="replay", request_id="retry")
    job = submit["structuredContent"]["id"]
    assert (
        call("bench_submit", workflow="replay", request_id="retry")["structuredContent"]["id"]
        == job
    )
    for _ in range(200):
        view = client.get("/jobs/" + job, headers=AUTH).json()
        if view["state"] == "complete":
            break
        time.sleep(0.05)
    assert view["result"]["synthetic"]
    assert view["result"]["hardware_access"] is False
    assert call("bench_job", job_id=job)["structuredContent"]["result"]["mean_v"] == 3.3
    assert (
        client.post("/action", headers=ACTION, json={**body, "role": "revoke"}).status_code == 200
    )
    assert client.get("/status", headers={"Tailscale-User-Login": OTHER}).status_code == 403


async def test_permissions_holds_and_handoff(bench):
    async with bench.serve():
        bench.set_role(OWNER, OTHER, "operator")
        with pytest.raises(RequestError):
            bench.submit(OTHER, "scope", SCOPE)
        with pytest.raises(RequestError):
            bench.set_role(OWNER, OWNER, "revoke")
        with pytest.raises(RequestError):
            bench.reserve(OTHER, "scope", 5)
        bench.reserve(OWNER, "logic", 2)
        job = bench.submit(OTHER, "logic", LOGIC)["id"]
        assert bench.detail(OWNER, job)["state"] == "waiting"
        with pytest.raises(RequestError):
            bench.reserve(OTHER, "logic", 0)
        with pytest.raises(RequestError):
            bench.review(OTHER, job)
        with pytest.raises(RequestError):
            bench.review(OWNER, job)
        bench.set_role(OWNER, OTHER, "viewer")
        assert bench.detail(OWNER, job)["state"] == "cancelled"
        with pytest.raises(RequestError):
            bench.review(OWNER, job)


def test_mcp_repeat_uses_reviewed_parameters_and_human_choice(client, bench, monkeypatch):
    calls = []

    async def fake_capture(kind, params, *args):
        calls.append((kind, params))
        return {}

    monkeypatch.setattr(bench.flows, "run", fake_capture)

    def submit(**kwargs):
        args = {"workflow": "logic", **kwargs}
        return rpc(client, "tools/call", {"name": "bench_submit", "arguments": args})

    def completed(job):
        for _ in range(200):
            if client.get("/jobs/" + job, headers=AUTH).json()["state"] == "complete":
                return
            time.sleep(0.02)
        pytest.fail("Mock capture did not finish")

    first = submit(request_id="original", parameters=LOGIC)["structuredContent"]
    job = first["id"]
    assert first["repeatable"] and first["review_url"] == f"{ORIGIN}/#job={job}"
    assert submit(request_id="early", repeat_of=job)["isError"]
    body = {"action": "approve", "job": job, "allow_repeats": True}
    assert client.post("/action", headers=ACTION, json=body).status_code == 400
    body["idle_handoff"] = True
    assert client.post("/action", headers=ACTION, json=body).status_code == 200
    completed(job)
    assert submit(request_id="original", repeat_of=job)["isError"]
    again = submit(request_id="next", repeat_of=job)["structuredContent"]
    completed(again["id"])
    assert submit(request_id="next", repeat_of=again["id"])["isError"]
    assert submit(request_id="next", parameters=LOGIC)["isError"]
    assert first["parameters"] == again["parameters"] and calls[0] == calls[1]
    handoff = client.get("/status", headers=AUTH).json()["repeat_handoffs"]["logic"]
    assert handoff["remaining"] == MAX_REPEATS - 1
    assert "deadline" not in handoff
    end = {"action": "end_repeats", "job": job}
    assert client.post("/action", headers=ACTION, json=end).status_code == 200
    assert submit(request_id="next", repeat_of=job)["structuredContent"]["id"] == again["id"]
    assert submit(request_id="closed", repeat_of=job)["isError"]
    assert len(calls) == 2


async def test_repeat_request_identity_survives_upgrade(bench, monkeypatch):
    async def capture(*args):
        return {}

    monkeypatch.setattr(bench.flows, "run", capture)
    async with bench.serve():
        original = bench.submit(OWNER, "logic", LOGIC, "first")["id"]
        bench.review(OWNER, original, allow_repeats=True)
        await bench.tasks["logic"]
        repeat = bench.submit(OWNER, "logic", {}, "second", repeat_of=original)["id"]
        await bench.tasks["logic"]
        # Emulate the deployed schema with the original audit records.
        bench.db.execute("ALTER TABLE jobs DROP COLUMN repeat_of")

    restarted = Bench(bench.root, OWNER, bench.flows)
    async with restarted.serve():
        assert restarted.submit(OWNER, "logic", {}, "second", repeat_of=original)["id"] == repeat
        with pytest.raises(RequestError, match="already used"):
            restarted.submit(OWNER, "logic", LOGIC, "second")
        assert not restarted.tasks


async def test_repeats_bounded_no_takeover_or_batch_start(bench, monkeypatch):
    async def capture(*args):
        return {}

    monkeypatch.setattr(bench.flows, "run", capture)
    async with bench.serve():
        bench.set_role(OWNER, OTHER, "engineer")
        job = bench.submit(OTHER, "scope", SCOPE)["id"]
        with pytest.raises(RequestError):
            bench.review(OTHER, job, allow_repeats=True)
        bench.review(OWNER, job, allow_repeats=True)
        with pytest.raises(RequestError):
            bench.reserve(OWNER, "scope", 0)
        with pytest.raises(RequestError):
            bench.reserve(OTHER, "scope", 121)
        bench.reserve(OTHER, "scope", 120)
        await bench.tasks["scope"]
        pending = bench.submit(OTHER, "scope", SCOPE)
        assert pending["state"] == "waiting"
        with pytest.raises(RequestError):
            bench.submit(OWNER, "scope", {}, "admin", repeat_of=job)
        with pytest.raises(RequestError):
            bench.submit(OTHER, "scope", {**SCOPE, "channel": "CH2"}, "diff", repeat_of=job)
        with pytest.raises(RequestError):
            bench.submit(OTHER, "logic", {}, "wrong", repeat_of=job)
        for i in range(MAX_REPEATS):
            run = bench.submit(OTHER, "scope", {}, str(i), repeat_of=job)
            assert run["state"] == "running"
            assert bench.submit(OTHER, "scope", {}, str(i), repeat_of=job)["id"] == run["id"]
            with pytest.raises(RequestError):
                bench.submit(OTHER, "scope", {}, "busy", repeat_of=job)
            await bench.tasks["scope"]
        with pytest.raises(RequestError):
            bench.submit(OTHER, "scope", {}, "extra", repeat_of=job)
        assert not bench.status(OTHER)["repeat_handoffs"]
        assert bench.detail(OWNER, pending["id"])["state"] == "waiting"


@pytest.mark.parametrize("reason", ["time", "role", "release", "another", "failure", "one"])
async def test_observation_handoff_ends(bench, monkeypatch, reason):
    async def capture(*args):
        if reason == "failure":
            raise TimeoutError
        return {}

    monkeypatch.setattr(bench.flows, "run", capture)
    async with bench.serve():
        bench.set_role(OWNER, OTHER, "engineer")
        job = bench.submit(OTHER, "logic", LOGIC)["id"]
        bench.review(OWNER, job, allow_repeats=reason != "one")
        with pytest.raises(RequestError):
            bench.reserve(OWNER, "logic", 5)
        await bench.tasks["logic"]
        if reason == "time":
            bench.handoffs["logic"].deadline = 0
        elif reason == "role":
            bench.set_role(OWNER, OTHER, "operator")
        elif reason == "release":
            bench.reserve(OTHER, "logic", 0)
        elif reason == "another":
            bench.review(OWNER, bench.submit(OWNER, "logic", LOGIC)["id"])
            await bench.tasks["logic"]
        assert not bench.status(OTHER)["repeat_handoffs"]
        with pytest.raises(RequestError):
            bench.submit(OTHER, "logic", {}, "later", repeat_of=job)


def test_repeat_policy_is_restricted_to_observations():
    for kind in ("logic", "supply"):
        assert repeatable(kind, {})
    for kind in ("camera", "replay", "analyze"):
        assert not repeatable(kind, {})
    for action in ("pulse", "send", "bus_read"):
        assert not repeatable("portal_hub", {"action": action})
    for action in ("listen", "status"):
        assert repeatable("portal_hub", {"action": action})
    assert not repeatable("scope", {"kind": "load_step"})


async def test_durable_queue_no_physical_replay(bench, tmp_path, flows, monkeypatch):
    async def capture(*args):
        return {}

    monkeypatch.setattr(flows, "run", capture)
    async with bench.serve():
        with pytest.raises(ResourceError):
            async with Bench(tmp_path, OWNER, flows).serve():
                pytest.fail("Duplicate service started")
        original = bench.submit(OWNER, "logic", LOGIC)["id"]
        bench.review(OWNER, original, allow_repeats=True)
        await bench.tasks["logic"]
        saved = bench.submit(OWNER, "logic", LOGIC)["id"]
        crashed = bench.submit(OWNER, "scope", SCOPE)["id"]
        with bench.db:
            bench._state(crashed, "running", "test")
        queued = bench.submit(OWNER, "replay", {})["id"]
    next_bench = Bench(tmp_path, OWNER, flows)
    async with next_bench.serve():
        assert not next_bench.status(OWNER)["repeat_handoffs"]
        with pytest.raises(RequestError):
            next_bench.submit(OWNER, "logic", {}, "resume", repeat_of=original)
        assert next_bench.detail(OWNER, saved)["state"] == "waiting"
        assert next_bench.detail(OWNER, crashed)["state"] == "interrupted"
        async with asyncio.timeout(10):
            while next_bench.detail(OWNER, queued)["state"] != "complete":
                await asyncio.sleep(0.02)
        assert next_bench.detail(OWNER, queued)["session"]


async def test_independent_work_and_no_takeover(bench, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        entered.set()
        await finish.wait()
        return {}

    monkeypatch.setattr(bench.flows, "run", hold)
    async with bench.serve():
        first = bench.submit(OWNER, "scope", SCOPE)["id"]
        second = bench.submit(OWNER, "scope", SCOPE)["id"]
        third = bench.submit(OWNER, "logic", LOGIC)["id"]
        try:
            bench.review(OWNER, first)
            await asyncio.wait_for(entered.wait(), 10)
            assert bench.resources.is_locked("scope")
            with pytest.raises(RequestError):
                bench.review(OWNER, second)
            with pytest.raises(RequestError):
                bench.cancel(OWNER, first)
            assert bench.review(OWNER, third)["state"] == "running"
            assert bench.detail(OWNER, second)["state"] == "waiting"
        finally:
            finish.set()


@pytest.mark.parametrize(
    "kind,params",
    [
        ("scope", {**SCOPE, "noise_floor_manifest": "private.json"}),
        ("scope", {**SCOPE, "channel": "CH1;bad"}),
        ("scope", {**SCOPE, "points": 32000001}),
        ("logic", {**LOGIC, "output_root": "elsewhere"}),
        ("logic", {"recipe": "test", "metadata": {}}),
        ("analyze", {"evidence": "abc", "model": "other"}),
        ("analyze", {"evidence": "x" * 64001}),
        ("flash", {}),
        ("replay", {"path": "config"}),
    ],
)
def test_inputs_fail_closed(flows, kind, params):
    with pytest.raises(RequestError):
        flows.validate(kind, params)


def test_full_scope_record_limits_and_optional_metadata(flows):
    recipe = dict(SCOPE, points=32_000_000)
    del recipe["limitations"]
    parsed = flows.validate("scope", recipe)
    assert parsed["timeout"] == 30 and parsed["limitations"] == []
    assert parsed["points"] == flows.registry["scope"]["max_points"]
    assert flows.validate("scope", dict(recipe, timeout=2))["timeout"] == 2
    with pytest.raises(RequestError, match="timeout"):
        flows.validate("scope", dict(recipe, timeout=301))
    with pytest.raises(RequestError, match="fixture"):
        flows.validate("logic", {"recipe": "test"})
    flows.registry["logic"]["recipes"]["test"] = []
    assert flows.validate("logic", {"recipe": "test"})["metadata"] == {}


async def test_evidence_validation_and_cleanup(monkeypatch, bench, tmp_path):
    calls = []

    class Logic:
        def __init__(self, *args):
            pass

        async def capture_evidence(self, recipe, metadata, output, **kwargs):
            output.mkdir(parents=True)
            (output / "capture.sal").write_bytes(b"example")
            manifest = {
                "status": "complete",
                "files": {"capture.sal": {"sha256": sha256(output / "capture.sal")}},
            }
            (output / "manifest.json").write_text(json.dumps(manifest))
            return SimpleNamespace(bundle_dir=output, files=manifest["files"])

        async def disconnect(self, close_captures):
            calls.append(close_captures)

    monkeypatch.setattr(workflows, "LogicCaptureService", Logic)
    async with bench.serve():
        job = bench.submit(OWNER, "logic", LOGIC)["id"]
        bench.review(OWNER, job)
        await bench.tasks["logic"]
        data = bench.detail(OWNER, job)
        assert data["state"] == "complete"
        assert calls == [True]
        file = bench.artifact_path(data, "capture.sal")
        assert file.read_bytes() == b"example"
        with pytest.raises(RequestError):
            bench.artifact_path(data, "../../queue.sqlite3")
        file.write_bytes(b"changed")
        with pytest.raises(RequestError):
            bench.artifact_path(data, "capture.sal")


async def test_failed_capture_never_completed(bench, monkeypatch):
    class Scope:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    async def armed(*args):
        return {"status": "armed"}

    monkeypatch.setattr(workflows, "create_scope_from_config", lambda c: Scope())
    monkeypatch.setattr(workflows, "capture_scope_evidence", armed)
    async with bench.serve():
        job = bench.submit(OWNER, "scope", SCOPE)["id"]
        bench.review(OWNER, job)
        await bench.tasks["scope"]
        assert bench.detail(OWNER, job)["state"] == "failed"
        assert not bench.resources.is_locked("scope")
