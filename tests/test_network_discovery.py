import asyncio
import os

import pytest

from scopeloop import network_discovery as discovery
from scopeloop.config import OscilloscopeConfig
from scopeloop.instruments.siglent_scope import SiglentSDS1000X
from scopeloop.resources import HostLease, ResourceError, claim_scope_endpoint


@pytest.mark.parametrize("kind", ["power_supply", "load", "scope", "scpi"])
@pytest.mark.asyncio
async def test_scope_and_probe_respect_endpoint_owners(monkeypatch, tmp_path, kind):
    monkeypatch.setenv("SCOPELOOP_LOCK_DIR", str(tmp_path))
    endpoint = "127.0.0.1", 5025
    lease = HostLease(f"{kind}:127.0.0.1:5025")

    async def unexpected(*args, **kwargs):
        pytest.fail("Contacted an owned instrument")

    monkeypatch.setattr(asyncio, "open_connection", unexpected)
    lease.acquire()
    try:
        if os.name == "posix":
            key, fd = lease.worker_descriptor()
            monkeypatch.setenv(key, str(fd))
        assert await discovery.probe_scpi(*endpoint) is None
        with pytest.raises(ResourceError):
            await SiglentSDS1000X(endpoint[0], port=endpoint[1]).connect()
        if os.name == "posix":
            assert os.environ[key] == str(fd)
    finally:
        lease.release()
    # A failed attempt must release any keys taken before the busy one.
    with claim_scope_endpoint(*endpoint):
        pass


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
@pytest.mark.parametrize("mode,expected", [(0o2770, 0o660), (0o700, 0o600), (0o777, 0o600)])
def test_private_umask_respects_shared_lock_directory(tmp_path, mode, expected):
    tmp_path.chmod(mode)
    lease = HostLease("test", tmp_path)
    old = os.umask(0o077)
    try:
        lease.acquire()
        assert lease.path.stat().st_mode & 0o777 == expected
    finally:
        lease.release()
        os.umask(old)


@pytest.mark.parametrize("subnet", ["192.0.2.0/23", "::1/128", "0.0.0.0/0"])
def test_broad_or_ipv6_discovery_rejected(subnet):
    with pytest.raises(ValueError):
        discovery.discovery_network(subnet)


def test_discovery_requires_expected_identity():
    with pytest.raises(ValueError, match="expected_serial"):
        OscilloscopeConfig(
            type="siglent-sds1000x", address="192.0.2.8", discovery_subnet="192.0.2.0/24"
        )


@pytest.mark.asyncio
async def test_probe_sends_only_idn_and_parses_identity(monkeypatch, tmp_path):
    monkeypatch.setenv("SCOPELOOP_LOCK_DIR", str(tmp_path))
    commands = []

    async def serve(reader, writer):
        commands.append(await reader.readline())
        writer.write(b"Siglent Technologies,SDS1204X-E,scope123,firmware\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        endpoint = await discovery.probe_scpi("127.0.0.1", server.sockets[0].getsockname()[1])
    assert commands == [b"*IDN?\n"]
    assert endpoint.serial == "scope123"
    assert endpoint.model == "SDS1204X-E"


@pytest.mark.asyncio
async def test_serial_resolution_requires_unique_match(monkeypatch):
    endpoints = [discovery.ScpiEndpoint("192.0.2.8", 5025, "Siglent", "scope", "abc", "1")]

    async def scan(*args):
        return endpoints

    monkeypatch.setattr(discovery, "discover_scpi", scan)
    assert (await discovery.resolve_serial("192.0.2.0/24", "abc")).address == "192.0.2.8"
    with pytest.raises(ValueError, match="discovered 0"):
        await discovery.resolve_serial("192.0.2.0/24", "other")
    endpoints.append(discovery.ScpiEndpoint("192.0.2.9", 5025, "Siglent", "scope", "abc", "1"))
    with pytest.raises(ValueError, match="discovered 2"):
        await discovery.resolve_serial("192.0.2.0/24", "abc")


@pytest.mark.asyncio
async def test_dhcp_failure_rediscovers_and_rechecks(monkeypatch):
    scope = SiglentSDS1000X("192.0.2.3", expected_serial="abc", discovery_subnet="192.0.2.0/24")
    attempts = []

    async def connect_address():
        attempts.append(scope.address)
        if len(attempts) == 1:
            raise ConnectionRefusedError()
        scope._connected = True

    async def resolve(*args):
        return discovery.ScpiEndpoint("192.0.2.9", 5025, "Siglent", "scope", "abc", "1")

    monkeypatch.setattr(scope, "_connect_address", connect_address)
    monkeypatch.setattr(discovery, "resolve_serial", resolve)
    await scope.connect()
    assert attempts == ["192.0.2.3", "192.0.2.9"]


@pytest.mark.asyncio
async def test_busy_instrument_does_not_trigger_discovery(monkeypatch):
    scope = SiglentSDS1000X("192.0.2.3", expected_serial="abc", discovery_subnet="192.0.2.0/24")

    async def busy():
        raise ResourceError("Resource busy")

    async def unexpected(*args):
        pytest.fail("Must not scan around another owner")

    monkeypatch.setattr(scope, "_connect_address", busy)
    monkeypatch.setattr(discovery, "resolve_serial", unexpected)
    with pytest.raises(ResourceError):
        await scope.connect()
