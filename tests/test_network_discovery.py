import asyncio

import pytest

from scopeloop import network_discovery as discovery
from scopeloop.config import OscilloscopeConfig
from scopeloop.instruments.siglent_scope import SiglentSDS1000X
from scopeloop.resources import ResourceError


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
