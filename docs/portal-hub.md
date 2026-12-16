# Portal Entryways Hub v2.0.1

ScopeLoop talks to the **SLH1 bench image** in the private
[Portal firmware project](https://github.com/hornej/portal-zephyr)
under `app-scopeloop`. The hardware revision alone does not imply this
protocol. The earlier SAME51 application and a blank nRF52840 do not provide it.
Keep the firmware, schematic hashes and physical pin map in the Portal project.
Building or installing the Python wheel never programs the hub.

## Identify the fixture

1. Run `scopeloop portal-hub discover` on the USB host. This lists candidates
   without opening any port. The [private test PID](https://pid.codes/1209/0001/)
   is shared. It cannot identify a hub by itself or be used in a shipped product.
2. If absent, check `scopeloop usb-diagnostics`, the host USB log, the data
   cable and the flashed image. A powered board may have no USB application.
   Leave shared hubs and unrelated serial adapters alone.
3. Identify the specific device and add this entry under `devices` in the
   **private** scopeloop.yaml. Replace the serial placeholder with the actual
   USB serial. Linux also accepts the exact `by_id` path in place of `serial`.

```yaml
devices:
  portal_hub:
    alias: portal_hub
    type: portal-hub-v2.0.1
    match:
      vid: "1209"
      pid: "0001"
      serial: "REPLACE_WITH_USB_SERIAL"
```

## Observe and control

Obtain the [idle handoff](bench-operations.md) before opening the device.
Check the loads and bus wiring separately. The two CAN connectors share
one interface. The firmware leaves the wet/dry selector untouched.
Use the actual bus rates in bit/s. These are examples.

```sh
scopeloop portal-hub status --idle
scopeloop portal-hub listen 500000 --data-bitrate 2000000 --duration-ms 1000 --limit 128 --idle
```

Only use the following operations when the specific output or transmission
is authorized on an isolated bench. The firmware supports dry channels 1–3
and releases each pulse locally after the requested 1–2000 ms. It reports
the GPIO command, with no mechanical or electrical contact feedback.
There is no latched-on command.

```sh
scopeloop portal-hub pulse 1 100 --idle --confirm
scopeloop portal-hub send 500000 0x123 01A0 --idle --confirm
```

Use `--extended` for a 29-bit ID and `--fd` for CAN FD. `--brs` switches to
the data rate within an FD frame. Use contiguous hex pairs and an exact DLC
length (0–8, then 12, 16, 20, 24, 32, 48 or 64 bytes for FD). One send submits
one frame. The controller may retry arbitration or missing ACKs until stopped.
A TX completion does not establish application receipt. On a timeout, disconnect
or mismatched acknowledgement the outcome may be unknown. Inspect the setup
before another command.

The local stdio MCP tools use the prefix `scopeloop_portal_hub_` and suffixes
`discover`, `status`, `listen`, `bus_read`, `pulse` and `send`. Use `idle: true` on all
except discovery and `confirm: true` for pulse or send. MCP uses integer IDs.
A USB serial device lease spans firmware identification, command, response and
evidence storage. The host requires a matching token for each response.

## Reading an existing stream

On streaming firmware, the owner of an already open CAN stream can use
`link.read_batch()` inside the existing serial lease. This drains up to 32
frames. It accepts both standard and extended IDs. Apply product-specific
filters in the caller. For a handed-over, idle port with an open stream,
`scopeloop portal-hub bus-read --idle` does the same. It consumes queued
frames and leaves the current bus mode alone. It never starts a controller,
changes its ACK behavior, pulses a relay or requests CAN transmission.
Firmware without an open stream can return an error. Use `listen` for a
new listen-only window.

ScopeLoop queues `BUS_READ` and an independently tagged `INFO` in one
write under 64 bytes. The status response follows the batch even when
the batch ends on a USB packet boundary. The driver validates both
responses under one deadline before returning any frames. It rejects
wrong order, stale tokens, mismatched counts or identity, FIFO loss,
overruns and leftover buffered bytes. A failed batch can already have
consumed frames. Preserve the raw capture, end the exchange and inspect
the stream before proceeding. There is no automatic retry.

The listen-only `RX` path also queues a tagged `INFO` after its request.
It retains the existing drop and overrun counters for analysis. These
longer commands can span more than one USB packet.

## Reading a capture

Listen-only acquisition stops after 1–30000 ms or 1–512 frames, whichever
comes first. Both 11-bit and 29-bit IDs are accepted. Frames include the
controller DLC, payload and flags. `uptime_ms` is a 32-bit firmware callback
timestamp. It wraps and has no shared clock with a scope or logic analyzer.
Inspect `limit_reached`, `queue_drops` and `controller_overruns` before drawing
timing conclusions. A valid empty window has a matching zero-count END record.
It cannot prove bus inactivity, correct wiring or correct bit timing.

Each complete session bundle contains received bytes in `serial.bin`,
host command and response times in `timeline.jsonl`, decoded `result.json`
and SHA-256 hashes in `manifest.json`. Incomplete or malformed exchanges
preserve partial evidence without a complete manifest.

## Mu shared server

The optional `portal_hub` workflow appears when the pinned device is configured.
Only the owner can submit jobs or fetch results. Status and listen support
[identical repeats](shared-server.md#repeat-an-observation). Pulses, transmissions
and FIFO drains each require individual human approval.
Use **New job → Portal Hub** or submit through
`bench_submit`. The `portal_hub` entry in `bench_status.workflows` lists the
per-action schemas. Set the action and its fields directly in `parameters`.

```json
{"workflow":"portal_hub","request_id":"example-hub-001","parameters":{"action":"listen","bitrate":500000,"duration_ms":1000}}
```

Active operations also require `confirm: true`. A pending request alone
does not touch the hub. Retrieve frames from the verified result.json download.

The standard service has a private /dev. For deployment, identify the CDC
node first and give the service access only to that node. For example, use a
private systemd drop-in with `BindPaths=/dev/ttyACM<N>` and
`DeviceAllow=/dev/ttyACM<N> rw` for the resolved node and a USB serial-specific
udev rule granting the service group access. Pin the USB serial in the config.
Keep the host and service lock directories bound to the same inode. Verify
enumeration inside the service namespace, permissions and leases before live
use. Recheck the binding on replug or node reassignment. Coordinate a service
restart with the bench owner. The wheel does not change service permissions.
