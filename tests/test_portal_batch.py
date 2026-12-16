"""Read-only FIFO regression. No node or application-specific filtering."""

import io
import json

import pytest

from scopeloop import portal_hub as hub


class Boundary:
    def __init__(self, change=lambda data: data, chunk=64, count=8):
        self.change, self.chunk, self.count = change, chunk, count
        self.rx = b""
        self.writes = []

    def write(self, data):
        self.writes.append(data)
        assert len(data) <= 64 and len(self.writes) == 1
        first, second = data.splitlines()
        a, b = first.split()[1], second.split()[1]
        assert a != b and first.endswith(b" BUS_READ") and second.endswith(b" INFO")
        rows = [f"FRAME {10000000 + i} 123456789 1 8 0123456789ABCDEF" for i in range(self.count)]
        rows.append(f"END {self.count} 0 0")
        frames = b"".join(b"SLH1 " + a + b" " + row.encode() + b"\n" for row in rows)
        if self.count == 8:
            assert len(frames) == 576
        info = b"SLH1 " + b + b" INFO portal-hub-v2.0.1 1 1\n"
        self.rx = self.change(frames + info)
        return len(data)

    @property
    def in_waiting(self):
        return min(self.chunk, len(self.rx))

    def read(self, n):
        data, self.rx = self.rx[:n], self.rx[n:]
        return data


def link(**kwargs):
    return hub.Link(Boundary(**kwargs), io.BytesIO(), io.StringIO())


@pytest.mark.parametrize("count,chunk", [(0, 64), (8, 64), (8, 1), (8, 4096), (32, 64)])
def test_one_write(count, chunk):
    c = link(count=count, chunk=chunk)
    assert len(c.read_batch()) == count
    assert not c.pending and not c.port.rx
    events = [json.loads(t) for t in c.events.getvalue().splitlines()]
    assert [e["event"] for e in events] == ["tx", "tx"] + ["rx"] * (count + 2)
    assert c.raw.getvalue().endswith(b"INFO portal-hub-v2.0.1 1 1\n")


@pytest.mark.parametrize(
    "change",
    [
        lambda x: x.replace(x[5:21], x[581:597], 1),
        lambda x: x.replace(x[581:597], x[5:21]),
        lambda x: x.replace(b"END 8", b"END 7"),
        lambda x: x.replace(b"END 8 0 0", b"END 8 1 0"),
        lambda x: x.replace(b"END 8 0 0", b"END 8 0 1"),
        lambda x: x[:544] + x[576:],
        lambda x: x.replace(b"v2.0.1", b"v1.0.1"),
        lambda x: x.replace(b"1 1\n", b"0 1\n"),
        lambda x: x.replace(b"1 8 01", b"1 7 01"),
        lambda x: x + b"!",
        lambda x: x[:576],
        lambda x: b"X" * 225,
    ],
)
def test_no_partial_results_or_retry(change):
    c = link(change=change, chunk=1)
    with pytest.raises((ValueError, TimeoutError)):
        next(c.request("BUS_READ", 0.08))
    assert len(c.port.writes) == 1 and c.raw.getvalue()


def test_residual_short_duplicate_and_over_limit(monkeypatch):
    c = link()
    c.port.rx = b"x"
    with pytest.raises(ValueError, match="Residual"):
        c.read_batch()
    assert not c.port.writes and c.raw.getvalue() == b"x"
    with pytest.raises(ValueError, match="record"):
        link(count=33).read_batch()
    c = link()
    monkeypatch.setattr(c.port, "write", lambda data: 3)
    with pytest.raises(OSError, match="Short"):
        c.read_batch()
    monkeypatch.setattr(hub.secrets, "token_hex", lambda n: "a" * 16)
    with pytest.raises(ValueError, match="Invalid"):
        link().read_batch()
