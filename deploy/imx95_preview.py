"""Restricted SSH command for an i.MX 95 already sending H.264/RTP.

The service key may request only this preview. No listener, camera open, raw
capture file, control protocol or change to the existing sender is involved.
"""

import fcntl
import ipaddress
import json
import os
import re
import select
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path


def commands(settings, output_fd):
    interface = settings["interface"]
    source = ipaddress.IPv4Address(settings["source"])
    peer = ipaddress.IPv4Address(settings["peer"])
    port = settings["port"]
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", interface) or interface == "any":
        raise ValueError("Expected one video interface")
    if type(port) is not int or not 1 <= port <= 65535 or source == peer:
        raise ValueError("Invalid video destination")
    # Only the configured outgoing video flow. Never enable promiscuous mode.
    # fmt: off
    video = [
        "/usr/bin/tcpdump", "-n", "-p", "-Q", "out", "-U", "-s", "1500",
        "-i", interface, "-w", "-",
        f"udp and src host {source} and dst host {peer} and dst port {port}",
    ]
    # Preserve pcapparse timestamps. Rebasing them clips frames on Summit.
    decode = [
        "/usr/bin/gst-launch-1.0", "-q", "fdsrc", "fd=0", "is-live=true",
        "!", "pcapparse",
        "!", "application/x-rtp,media=video,clock-rate=90000,encoding-name=H264,payload=96",
        "!", "rtph264depay", "!", "h264parse",
        "!", "video/x-h264,stream-format=byte-stream,alignment=au",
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
    return video, decode


@contextmanager
def child(argv, **kwargs):
    process = subprocess.Popen(argv, **kwargs)
    try:
        yield process
    finally:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "scopeloop-camera":
        raise SystemExit("Only the camera preview is available")

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGTERM, stop)
    settings = json.loads(Path(__file__).with_name("video.json").read_text())
    with open("/run/scopeloop-camera.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The vendor decoder prints its build banner even in quiet mode. Give
        # the multipart sink its own descriptor so only JPEG parts reach SSH.
        output_fd = os.dup(1)
        video, decode = commands(settings, output_fd)
        with (
            child(video, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as source,
            child(
                decode, stdin=source.stdout, stdout=subprocess.DEVNULL, pass_fds=(output_fd,)
            ) as decoder,
        ):
            source.stdout.close()
            os.close(output_fd)
            deadline = time.monotonic() + 310
            while source.poll() is None and decoder.poll() is None:
                # The MU holds stdin open for the life of the preview.
                if select.select([0], [], [], 0.5)[0] or time.monotonic() >= deadline:
                    return


if __name__ == "__main__":
    main()
