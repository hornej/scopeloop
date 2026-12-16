"""Stream the board's local H.264 camera socket over the approved wired/Wi-Fi SSH link."""

import fcntl
import ipaddress
import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path


def ipv4(value):
    address = ipaddress.ip_address(value)
    if address.version == 6:
        address = address.ipv4_mapped
    if address is None:
        raise ValueError("Expected an IPv4 management connection")
    return str(address)


def management_interface(connection, interfaces):
    peer, _, local, _ = connection.split()
    peer, local = ipv4(peer), ipv4(local)
    (route,) = json.loads(
        subprocess.check_output(
            ["/usr/sbin/ip", "-j", "-4", "route", "get", peer, "from", local], timeout=2
        )
    )
    device = route["dev"]
    if not isinstance(interfaces, list) or device not in interfaces:
        raise ValueError("SSH is outside the configured management network")
    driver = (Path("/sys/class/net") / device / "device/driver").resolve().name
    if driver == "morse_usb":
        raise ValueError("HaLow is not a preview transport")
    (link,) = json.loads(
        subprocess.check_output(
            ["/usr/sbin/ip", "-j", "-4", "addr", "show", "dev", device], timeout=2
        )
    )
    if not any(row.get("local") == local for row in link["addr_info"]):
        raise ValueError("SSH address and return interface do not match")
    return device


def decode_command(socket, output_fd):
    if not re.fullmatch(r"/run/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", socket):
        raise ValueError("Expected a private local camera socket")
    # fmt: off
    return [
        "/usr/bin/gst-launch-1.0", "-q",
        "shmsrc", f"socket-path={socket}", "is-live=true", "do-timestamp=true",
        # shmsrc carries bytes only. Let h264parse read the actual dimensions
        # and profile from SPS before negotiating with the hardware decoder.
        "!", "h264parse", "!", "video/x-h264,stream-format=byte-stream,alignment=au",
        "!", "queue", "max-size-buffers=10",
        "!", "v4l2h264dec",
        "!", "video/x-raw,format=NV12,width=960,height=540;"
             "video/x-raw,format=NV12,width=640,height=360",
        "!", "queue", "leaky=downstream", "max-size-buffers=2",
        "max-size-bytes=0", "max-size-time=0",
        "!", "videorate", "drop-only=true", "max-rate=10",
        "!", "videoscale", "!", "videoconvert",
        "!", "video/x-raw,format=I420,width=960,height=540,pixel-aspect-ratio=1/1",
        "!", "jpegenc", "quality=75",
        "!", "multipartmux", "boundary=scopeloop",
        "!", "fdsink", f"fd={output_fd}", "sync=false", "async=false",
    ]
    # fmt: on


def read_camera(socket):
    # The vendor decoder prints its banner even in quiet mode. Give fdsink
    # its own descriptor so only JPEG parts reach SSH.
    output_fd = os.dup(1)
    cmd = decode_command(socket, output_fd)
    with subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, pass_fds=(output_fd,)
    ) as decoder:
        os.close(output_fd)
        try:
            deadline = time.monotonic() + 310
            while decoder.poll() is None:
                if select.select([0], [], [], 0.5)[0] or time.monotonic() >= deadline:
                    return
        finally:
            decoder.terminate()
            try:
                decoder.wait(timeout=2)
            except subprocess.TimeoutExpired:
                decoder.kill()


def main():
    settings = json.loads(Path(__file__).with_name("video.json").read_text())
    if sys.argv[1:] == ["--read"]:
        read_camera(settings["socket"])
        return
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "scopeloop-camera-local":
        raise SystemExit("Only the camera preview is available")
    management_interface(os.environ["SSH_CONNECTION"], settings["interfaces"])
    unit = settings["source_unit"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+[.]service", unit):
        raise ValueError("Invalid source unit")
    with open("/run/scopeloop-camera.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Keep the local source alive independently of other consumers.
        subprocess.run(
            [
                "/usr/bin/systemd-run",
                "--quiet",
                "--pipe",
                "--wait",
                "--collect",
                "--unit=scopeloop-camera-preview",
                f"--property=Requires={unit}",
                f"--property=After={unit}",
                "--property=RuntimeMaxSec=320",
                "--property=PrivateNetwork=yes",
                sys.executable,
                "-I",
                "-B",
                __file__,
                "--read",
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
