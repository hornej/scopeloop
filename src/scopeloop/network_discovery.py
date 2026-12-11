"""Bounded, read-only LAN discovery for DHCP-addressed SCPI instruments."""

from __future__ import annotations

import asyncio
import ipaddress
from dataclasses import asdict, dataclass

from scopeloop.resources import HostLease, ResourceError


@dataclass(frozen=True)
class ScpiEndpoint:
    address: str
    port: int
    manufacturer: str
    model: str
    serial: str
    firmware: str

    def to_dict(self) -> dict:
        return asdict(self)


def discovery_network(subnet: str) -> ipaddress.IPv4Network:
    network = ipaddress.ip_network(subnet, strict=False)
    if network.version != 4 or network.num_addresses > 256:
        raise ValueError("SCPI discovery requires an explicit IPv4 subnet of /24 or smaller")
    return network


async def probe_scpi(address: str, port: int = 5025, timeout: float = 0.6) -> ScpiEndpoint | None:
    """Send only *IDN?, honoring both generic SCPI and scope endpoint leases."""
    leases = [HostLease(f"scpi:{address}:{port}"), HostLease(f"scope:{address}:{port}")]
    writer = None
    try:
        for lease in leases:
            lease.acquire()
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(address, port, limit=4096)
            writer.write(b"*IDN?\n")
            await writer.drain()
            line = (await reader.readline()).decode("ascii").strip()
        fields = [part.strip() for part in line.split(",", 3)]
        if len(fields) != 4 or not all(fields[:3]):
            return None
        return ScpiEndpoint(address, port, *fields)
    except (OSError, TimeoutError, ValueError, UnicodeError, ResourceError):
        return None
    finally:
        if writer is not None:
            writer.close()
        for lease in reversed(leases):
            lease.release()


async def discover_scpi(
    subnet: str, port: int = 5025, *, timeout: float = 0.6, concurrency: int = 32
) -> list[ScpiEndpoint]:
    """List identified instruments; never configure, reset, trigger, or enable outputs."""
    network = discovery_network(subnet)
    if not 1 <= port <= 65535 or not 0 < timeout <= 10 or not 1 <= concurrency <= 64:
        raise ValueError("Invalid discovery port, timeout, or concurrency")
    semaphore = asyncio.Semaphore(concurrency)

    async def check(address):
        async with semaphore:
            return await probe_scpi(str(address), port, timeout)

    results = await asyncio.gather(*(check(address) for address in network.hosts()))
    return [result for result in results if result is not None]


async def resolve_serial(subnet: str, serial: str, port: int = 5025) -> ScpiEndpoint:
    if not serial or not serial.strip():
        raise ValueError("Automatic instrument discovery requires expected_serial")
    matches = [
        endpoint for endpoint in await discover_scpi(subnet, port) if endpoint.serial == serial
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected one instrument with serial {serial}; discovered {len(matches)}")
    return matches[0]
