import asyncio
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import numpy as np
import pytest

from scopeloop.devices import DeviceInfo, DeviceManager, DeviceMatch
from scopeloop.resources import (
    ClientPriority,
    HostLease,
    LockMode,
    LockTimeoutError,
    ResourceError,
    ResourceManager,
)
from scopeloop.saleae_labels import label_and_verify, make_labeled_copy, sha256, verify_labels
from scopeloop.scope_evidence import ScopeRecipe, capture_scope_evidence, waveform_metrics
from tests.test_siglent_replay import replay


async def test_repeat_idle_scope_registration_preserves_locks_and_rejects_conflicts():
    manager = ResourceManager()
    key = "scope:example"

    async def phase(kind="scope", metadata=None):
        async def noop(*args):
            pass

        await manager.register(key, kind, noop, noop, metadata)

    await phase()
    registered = manager.get_resource_info(key)
    async with manager.lock(key, "setup"):
        with pytest.raises(ResourceError):
            await phase()
    await phase()
    assert manager.get_resource_info(key) is registered
    for args in [("supply",), ("scope", {"driver": "different"})]:
        with pytest.raises(ResourceError):
            await phase(*args)
    with pytest.raises(ResourceError):
        await manager.register(key, "scope", phase, phase)
    await manager.connect(key)
    with pytest.raises(ResourceError):
        await phase()
    await manager.disconnect(key)
    await phase()


async def test_priority_observe_and_same_client_other_task_cannot_preempt():
    manager = ResourceManager()

    async def connect():
        return object()

    async def disconnect(connection):
        pass

    await manager.register("scope", "scope", connect, disconnect)
    async with manager.lock("scope", "one"):
        async with manager.lock("scope", "one"):
            assert manager.is_locked("scope")
        assert manager.is_locked("scope")

        async def contender(mode, client):
            with pytest.raises(LockTimeoutError):
                async with manager.lock("scope", client, mode, ClientPriority.SYSTEM, 0.01):
                    pytest.fail("must not preempt")
            with pytest.raises(ResourceError):
                await manager.disconnect("scope")

        await asyncio.gather(
            contender(LockMode.OBSERVE, "two"), contender(LockMode.CONTROL_TRANSFER, "one")
        )
    assert not manager.is_locked("scope")


def test_host_lease_cross_process_and_crash_release(tmp_path):
    key = "scope:test"
    owner = HostLease(key, tmp_path)
    owner.acquire()
    code = (
        "from pathlib import Path; from scopeloop.resources import HostLease; "
        f"HostLease({key!r}, Path({str(tmp_path)!r})).acquire()"
    )
    busy = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=5)
    assert busy.returncode != 0 and b"Resource busy" in busy.stderr
    owner.release()
    free = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=5)
    assert free.returncode == 0
    owner.acquire()  # the child exited without explicitly releasing
    owner.release()


async def test_diagnostics_distinguish_absent_ambiguous_failed(monkeypatch):
    manager = DeviceManager()

    async def devices():
        return [DeviceInfo("COM1", serial="a"), DeviceInfo("COM2", serial="b")]

    monkeypatch.setattr(manager, "list_devices", devices)
    assert (await manager.diagnose(DeviceMatch(serial="missing")))["status"] == "absent"
    assert (await manager.diagnose(DeviceMatch()))["status"] == "ambiguous"
    assert (await manager.find_device(DeviceMatch(serial="b"))).port == "COM2"
    with pytest.raises(ValueError, match="Ambiguous"):
        await manager.find_device(DeviceMatch())

    async def failed():
        raise PermissionError("USB inventory denied")

    monkeypatch.setattr(manager, "list_devices", failed)
    assert (await manager.diagnose(DeviceMatch()))["status"] == "enumeration_failed"


def sal(path):
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "meta.json",
            json.dumps(
                {
                    "data": {
                        "rowsSettings": [
                            {
                                "type": "channel",
                                "name": "Channel 0",
                                "channel": {"deviceChannel": 0, "type": kind},
                            }
                            for kind in ("Digital", "Analog")
                        ]
                    }
                }
            ),
        )
        archive.writestr("digital.bin", b"raw evidence")


async def test_native_labels_preserve_original_and_verify_resaved_copy(tmp_path):
    source = tmp_path / "capture.sal"
    sal(source)
    original = sha256(source)
    names = {"digital": {"0": {"name": "RESETn"}}, "analog": {"0": "RESETn"}}

    class Logic:
        async def load_capture(self, path):
            return path

        async def save_capture(self, capture, path):
            shutil.copyfile(capture, path)

        async def close_capture(self, capture):
            pass

    result = await label_and_verify(Logic(), source, names)
    assert result["native_reopen_verified"]
    assert sha256(source) == original
    verify_labels(tmp_path / result["verified_capture"], names)
    with pytest.raises(FileExistsError):
        make_labeled_copy(source, source, names)
    with pytest.raises(ValueError, match="share a name"):
        make_labeled_copy(
            source, tmp_path / "bad.sal", {"digital": {"0": "A"}, "analog": {"0": "B"}}
        )
    with pytest.raises(ValueError, match="missing"):
        verify_labels(source, {"digital": {"3": "missing"}})


async def test_lost_labels_after_logic_resave_are_not_success(tmp_path):
    source = tmp_path / "capture.sal"
    sal(source)

    class Logic:
        async def load_capture(self, path):
            return path

        async def save_capture(self, capture, path):
            sal(path)  # emulate an incompatible Logic version dropping the labels

        async def close_capture(self, capture):
            pass

    with pytest.raises(ValueError, match="mismatch"):
        await label_and_verify(Logic(), source, {"digital": {"0": "VOUT"}})


async def test_evidence_hashes_and_noise_floor(monkeypatch, tmp_path):
    base = {
        "channel": "CH1",
        "signal": "rail",
        "probe": "10x passive",
        "connection": "test point",
        "ground": "spring",
        "limitations": ["No calibrated external reference"],
    }
    async with replay(monkeypatch, tmp_path) as (scope, _):
        baseline = tmp_path / "noise"
        result = await capture_scope_evidence(
            scope, ScopeRecipe(kind="noise_floor", **base), baseline
        )
        assert result["measurements"]["ac_rms_v"] < result["measurements"]["total_rms_v"]
        for name, digest in result["files"].items():
            assert sha256(baseline / name) == digest
        recipe = ScopeRecipe(kind="ripple", noise_floor_manifest=baseline / "manifest.json", **base)
        ripple = await capture_scope_evidence(scope, recipe, tmp_path / "ripple")
        assert ripple["noise_floor"]["measurements"] == result["measurements"]
        (baseline / "waveform.bin").write_bytes(b"tampered")
        with pytest.raises(ValueError, match="hash mismatch"):
            await capture_scope_evidence(scope, recipe, tmp_path / "failed")
        assert json.loads((tmp_path / "failed/manifest.json").read_text())["status"] == "failed"


@pytest.mark.parametrize("mismatch", ["points", "offset"])
async def test_noise_floor_rejects_different_coverage_or_offset(monkeypatch, tmp_path, mismatch):
    base = {"signal": "rail", "probe": "10x", "connection": "TP", "ground": "spring",
            "limitations": []}
    async with replay(monkeypatch, tmp_path, payload=bytes([0, 0, 100, 156])) as (scope, _):
        baseline = tmp_path / "noise"
        noise = await capture_scope_evidence(
            scope,
            ScopeRecipe(kind="noise_floor", points=2 if mismatch == "points" else None, **base),
            baseline,
        )
        if mismatch == "points":
            assert noise["measurements"]["peak_to_peak_v"] == 0
        else:
            query = scope._query

            async def shifted_offset(command):
                result = await query(command)
                return "C1:OFST -1.00E+00V" if command == "C1:OFST?" else result

            monkeypatch.setattr(scope, "_query", shifted_offset)
        with pytest.raises(ValueError, match="setup differs"):
            await capture_scope_evidence(
                scope,
                ScopeRecipe(
                    kind="ripple", noise_floor_manifest=baseline / "manifest.json", **base
                ),
                tmp_path / "ripple",
            )
        failed = json.loads((tmp_path / "ripple/manifest.json").read_text())
        assert failed["status"] == "failed"
        assert failed["noise_floor"] is None


def test_load_step_windows_and_observation_limit():
    recipe = ScopeRecipe(
        kind="load_step",
        signal="rail",
        probe="10x",
        connection="TP",
        ground="spring",
        limitations=[],
        before_window=(-0.002, -0.001),
        after_window=(0.003, 0.004),
        settling_band_v=0.1,
    )
    wave = SimpleNamespace(
        samples=np.array([5.0, 5.0, 4.0, 4.8, 5.0, 5.0, 5.0]), time_array=np.arange(-2, 5) * 0.001
    )
    step = waveform_metrics(wave, recipe)["load_step"]
    assert step["undershoot_v"] == 1
    assert step["settled_by_s"] == pytest.approx(0.002)
    recipe.after_window = (0.1, 0.2)
    with pytest.raises(ValueError, match="outside"):
        waveform_metrics(wave, recipe)


def test_usb_descriptor_failure_is_not_absence(monkeypatch, tmp_path):
    from scopeloop import usb

    monkeypatch.setattr(usb.platform, "system", lambda: "Linux")
    healthy = tmp_path / "1-2"
    broken = tmp_path / "1-3"
    healthy.mkdir()
    broken.mkdir()
    (healthy / "idVendor").write_text("239a")
    (healthy / "idProduct").write_text("8026")
    (healthy / "serial").write_text("stable-serial")
    result = usb.inventory(tmp_path)
    assert result["status"] == "complete"
    assert result["devices"][0]["serial"] == "stable-serial"
    assert result["devices"][1]["state"] == "enumeration_failed"
    assert usb.inventory(tmp_path / "missing")["status"] == "enumeration_failed"


async def test_cancelled_saleae_wait_settles_before_return(monkeypatch):
    import threading
    import time

    from scopeloop.instruments import saleae

    started, stopped, settled = threading.Event(), threading.Event(), threading.Event()

    class Stub:
        def WaitCapture(self, request, timeout):  # noqa: N802
            started.set()
            assert stopped.wait(2)
            time.sleep(0.03)
            settled.set()

    class Capture:
        capture_id = 1
        manager = SimpleNamespace(stub=Stub())

        def stop(self):
            stopped.set()

    analyzer = object.__new__(saleae.SaleaeLogicAnalyzer)
    task = asyncio.create_task(analyzer._wait_for_capture(Capture(), 2, None, "waiting"))
    while not started.is_set():
        await asyncio.sleep(0.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set() and settled.is_set()
