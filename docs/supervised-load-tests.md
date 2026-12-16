# Supervised electronic load tests

These observations from a December 2026 bench session apply to tests that combine a supply, a load, a CAN bridge and a temperature logger. They describe how to plan and evaluate a run. A logger alone cannot shut down an instrument. Keep device limits, channel assignments, wiring, firmware identities and acceptance criteria in the product record.

## Before power

Separate expected behavior, advisory checks and hard stops in the plan. Record
which component enforces each limit. For example, a predicted input current at
a load step is useful for comparison. Treating the prediction as a hard ceiling
can stop a sweep on normal variation. Use the approved equipment and DUT limits
for protection. Include measurement uncertainty, phase and settling time when
evaluating a target. Keep immediate protection active during transitions.

When a test stops, report the exact check, measurement, units, phase and source
file. Review the private worker and the supervisor plan separately. A ScopeLoop
upgrade leaves their explicit limits in place. Do not edit a previously approved
worker or reuse its authorization for a changed plan.

- Follow [bench ownership](bench-operations.md). Use one owner on the instrument host for the full run, including shutdown and verification. Retain the existing resource manager and driver leases. Confirm the exact device, handoff, allowed operations and physical cutoff arrangements.
- Record the supply master, selected channels, individual output states, measured volts and amps, limits and any independent supplies. A master switch and channel selection are different states. Check load input, setpoint, mode, range and terminal voltage. Save the original scope configuration.
- Check the entire proposed sweep against each instrument range in advance. For a range change on a load that requires it, disable the load input, verify zero current, select and verify the range, then confirm mode and setpoint again before enabling. Include the range-dependent readback uncertainty.
- Confirm the actual probe attenuation against the scope settings with a known signal. For a DC clamp record sensitivity, range, orientation, coupling, termination and a single conductor. Capture zero before and after. Keep the raw measurements and report drift. A flat or clipped trace cannot confirm a safe voltage.

## Evidence at each step

| Observation | What to record |
| --- | --- |
| Series supply | Sum the channel voltages. Check both current readings for agreement first. For a single series path, use their mean as the current estimate. Exclude unrelated auxiliary channels. |
| Load and board | Label the physical measurement points. An external branch can exclude downstream converters and bias loads. Compare local voltage, outgoing and return lead drops and load-terminal voltage before correcting telemetry. |
| Step timing | Save request, current confirmation, evaluation window, exit reason and actual dwell on the same clock. Start dwell after measured current is confirmed. Separate warm-ups, settled intervals and interrupted steps. Save peak temperature separately from the final mean. |
| Scope | Save [fresh waveforms](scope-capture.md) with the trigger, bandwidth, probe reference and channel settings. Time-correlate [logic events](logic-capture.md) where relevant. Polled min/max readings cannot resolve ripple or load edges. |

### Temperature needs a physical contact check

A properly functioning logger returned plausible, valid temperatures with the bead detached from the package. Verify and record the contact location and retention before loading and after handling. If the time of detachment is unknown, exclude temperatures back to the last verified contact. Preserve the electrical data with that caveat. Record local air separately. A surface probe cannot establish junction temperature.

[Temperature monitoring](thermocouples.md) records sensor faults by default. For tests that require a valid temperature, explicitly select `stop_on_fault=True` or `--stop-on-fault` and connect that failure to the test controller's shutdown path. Check identity, configured cutoff, sample validity and freshness even when the stream goes silent. Test that failure path without a live load. Ordinary advisory captures keep their existing policy.

Rapid cooling after removal of load can trigger a rate-of-change check. Record unloading and cooldown as separate phases. Only classify a drop as post-load cooling after verifying the input is off at the load and measured current has fallen to zero. Preserve the event and investigate sudden falls during a powered step.

## Portal responses at a USB packet boundary

On a two-node CAN bus, confirm which node acknowledges frames. A silent listener cannot supply the other node's ACK. Record the mode, bitrate and observed identifiers. Check the actual Portal firmware capabilities before using a session-specific command.

Two preflight captures on a bench firmware variant stalled at a `BUS_READ` response containing eight 68-byte lines and a 32-byte `END` line. The 576-byte response is exactly nine times 64 bytes. The tail became visible after a later query. The alignment is a clue. The underlying USB or firmware cause remains unconfirmed.

For an offline regression test, replay the complete response split at 64-byte boundaries, then delay the last fragment until a second read-only response. Also replay a stale token, bad count, nonzero drop or overrun count, trailing data and a missing terminator. Reject ambiguous batches within a bounded deadline. Preserve raw bytes and timestamps.

In that session a private runner sent two independently tagged read-only requests together, `BUS_READ` followed by `INFO`, in one write of at most 64 bytes. It required a matching token per response, the exact frame count, `END <count> 0 0`, the expected identity and no leftover bytes in the receive buffer.

The runner accepted eight frames from each saved batch with reads limited to 64 bytes. For each batch it rejected six mutations in offline replay. They covered a stale token, a wrong frame count, a drop, an overrun, an extra buffered byte and a missing `END` before `INFO`. A separate series of 100 paired state and identity checks passed with power off. The [Portal driver](portal-hub.md#reading-an-existing-stream) now provides the paired read directly. An updated installation and a live check on the actual firmware are still required.

## Supervising a load test over SSH

Use `scopeloop supervise client` on the desktop and the same version on the Linux instrument host. This is a dedicated foreground control connection. Direct CLI calls, existing SSH jobs and the shared service do not acquire a watchdog automatically. The supervisor has no MCP entry point. It can launch a trusted local program and requires a reviewed plan, including authorization for that program and for shutting off the entire HMP4040 and DL3021A.

Save a private JSON plan in a host directory writable only by the operator. The following example uses documentation addresses and illustrative thresholds. Replace them with the verified instrument identities, authorized limits and an absolute worker command. The working directory is the plan directory. Use the supervised installation's Python for a Python worker.

```json
{
  "hmp4040": {"address": "192.0.2.10", "port": 5025, "serial": "SUPPLY"},
  "dl3021a": {"address": "192.0.2.11", "port": 5555, "serial": "LOAD"},
  "heartbeat_s": 3.0,
  "maximum_s": 60,
  "io_timeout_s": 1.0,
  "settle_s": 5.0,
  "zero_current_a": 0.01,
  "discharged_v": 0.1,
  "worker": ["/absolute/venv/bin/python", "/absolute/approved_test.py"]
}
```

After handoff and review, use the SSH alias and absolute paths on the instrument host.

```sh
scopeloop supervise client HOST /absolute/venv/bin/scopeloop /absolute/plan.json --idle --confirm
```

The host takes the supply, load and SCPI endpoint leases, checks both identities and requires master and load input off before launch. It then requires a live response to a fresh challenge. One worker inherits the endpoint leases. Each is available once through the usual `HostLease` API. Hold the connections throughout the workflow. Keep the worker and all its children in one foreground process group. It must enforce its own authorization, measurement limits, sensor freshness, DUT release and normal cleanup. It must exit on lost instrument communications. Do not use an interactive, daemonizing or independently rearming worker. The supervisor does not send DUT commands.

The host cuts power on normal or failed worker exit, a lost or malformed control stream, a missed heartbeat, HUP/TERM/INT or the hard runtime limit. On interruption it kills the worker group first, so worker cleanup may never run. It rechecks identity on fresh connections and attempts load input off, then master off, even if the load fails. Each cut has its own I/O deadline. Shutdown starts after detection. Heartbeat expiry is not a bound on physical power removal.

The supervisor checks both outputs, all four channel states, measured current and residual voltage within the configured settling time. It records channel selections separately and leaves the setpoints and selections intact. Keep the master off until reviewing them. Look for `sessions/<id>/shutdown.json`, `worker.log` and the session timeline beside the plan. Treat a missing or unverified report as unknown. Inspect physical outputs independently before recovery.

The heartbeat monitors the foreground client. A healthy client cannot detect a stalled worker before the runtime limit. An unreachable instrument, host failure or forced supervisor termination can prevent shutdown. Provide an independent hardware cutoff for those cases. Verify stored energy, auxiliary supplies and manual loads separately.

Never replay a relay, load, programming or power command to flush a read. A missing acknowledgement leaves the outcome unknown.

## Interruptions and shutdown

Keep shutdown on the instrument host, independent of the desktop, SSH session and progress output. An earlier interruption left a supply master enabled. A later desktop restart occurred after power was off. A lost console cannot distinguish these cases.

1. Test communication loss, timeout, exceptions and logging failure before loading. A broken output pipe or failed archive write must not prevent a shutdown attempt. Record incomplete or unverified actions. Keep the DUT's independent limits and any command expiry distinct from host polling.
2. Use the authorized shutdown sequence. Read back the load input and measured current, DUT outputs when observable, supply master, individual channels, measured voltage and discharge. If a link fails, treat the affected output as unknown until independently checked. Never infer zero voltage from a stopped process.
3. After a restart, inspect ownership and the durable session record before opening devices or sending commands. Verify live state again. Restore agreed safe limits, load range and scope settings while de-energized. Avoid restoring an energized state from a snapshot.
4. Where a separate firmware experiment was authorized, compare full flash readback with its backup and record the application hash separately. Archive raw traces, timestamps, reasons for stopping, settings and final readbacks with checksums. Distinguish software checks from physical qualification.
