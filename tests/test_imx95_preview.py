"""Offline tests of the restricted, board-side camera helper."""

import json
import os
import runpy
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux board helper")


@pytest.fixture
def helper():
    return runpy.run_path(str(Path(__file__).parents[1] / "deploy" / "imx95_preview.py"))


def test_local_only(helper):
    pipeline = helper["decode_command"]("/run/camera/preview.sock", 7)
    assert pipeline[pipeline.index("shmsrc") + 1] == "socket-path=/run/camera/preview.sock"
    assert "fd=7" in pipeline and "boundary=scopeloop" in pipeline
    assert not {"tcpdump", "pcapparse", "rtph264depay", "udpsrc", "v4l2src"} & set(pipeline)
    with pytest.raises(ValueError):
        helper["decode_command"]("rtsp://host/camera", 7)


def test_direct_command_only(helper, monkeypatch):
    monkeypatch.setattr(Path, "read_text", lambda *args: "{}")
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "scopeloop-camera")
    with pytest.raises(SystemExit, match="Only the camera preview"):
        helper["main"]()


@pytest.mark.parametrize("interface", ["eth0", "wlan0"])
def test_only_permitted_management_route(helper, monkeypatch, interface):
    address = "192.0.2.1"
    connection = "::ffff:192.0.2.20 1234 ::ffff:192.0.2.1 22"
    answers = [
        [{"dev": interface}],
        [{"addr_info": [{"local": address}]}],
        [{"dev": "other"}],
        [{"dev": interface}],
        [{"addr_info": [{"local": "192.0.2.2"}]}],
    ]
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: json.dumps(answers.pop(0)))
    check = helper["management_interface"]
    assert check(connection, [interface]) == interface
    with pytest.raises(ValueError, match="outside"):
        check(connection, [interface])
    with pytest.raises(ValueError, match="do not match"):
        check(connection, [interface])


def test_radio_rejected_even_if_misconfigured(helper, monkeypatch):
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: '[{"dev":"wlan1"}]')
    monkeypatch.setattr(Path, "resolve", lambda self: Path("/sys/bus/usb/drivers/morse_usb"))
    with pytest.raises(ValueError, match="HaLow"):
        helper["management_interface"]("192.0.2.20 1234 192.0.2.1 22", ["wlan1"])
