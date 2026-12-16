# MAX31856 thermocouple logger

The dedicated CircuitPython logger reports Type K temperatures at approximately
2 Hz. It provides measurement validity and hardware temperature thresholds,
**not a physical power cutoff or calibrated temperature accuracy**. Sensor faults
are advisory by default: capture and unrelated bench operation continue while
temperature is marked unavailable. Tests that require valid temperature data
must explicitly select stop-on-fault behavior in their owning controller.

## Firmware and private configuration

Deploy src/scopeloop/thermocouple_firmware.py as code.py on a dedicated
CircuitPython board with Adafruit's adafruit_max31856 and adafruit_bus_device
libraries. Keep the existing known-working library versions. This uses private
driver register helpers; verify configuration readback on the actual installed
library before running a load. The firmware does not configure relay GPIOs.

Create thermocouple_config.json alongside it, using the actual chip-select pin
and an explicitly chosen screening limit:

~~~json
{"cs_pin": "D5", "low_c": -20, "high_c": 85, "noise_hz": 60}
~~~

The pin above is an example, not a board-specific wiring instruction. Hardware
serials, hostnames, probe placement, chosen limit and calibration belong in private
configuration and product evidence. Integer Celsius thresholds are required.
Type K, averaging 1, zero cold-junction offset and unmasked faults are verified.
The threshold is not an approved component operating rating.

Before deployment, obtain the instrument owner's idle handoff, preserve existing
files/hashes, and check that no other workflow owns the port. Do not change a
shared USB hub or power-cycle the board as part of deployment. Code and profile
changes require an explicit logger reload, followed by identity, threshold,
fault, sequence and fresh-conversion checks before treating temperature as valid.

## Capture and diagnostics

Use the same canonical port path and shared SCOPELOOP_LOCK_DIR as other clients.
Every connection holds a HostLease, plus serial exclusivity where supported,
through the complete operation. A second process fails without preempting it.
The CLI asserts DTR to establish the CircuitPython CDC console connection and
leaves RTS deasserted. Only use this with the intended dedicated logger:
device-specific side effects of opening other serial hardware still need checking.

~~~sh
scopeloop thermocouple capture "$PORT" "$DEVICE_ID" evidence/capture-01 85 --seconds 10
scopeloop thermocouple diagnose "$PORT" "$DEVICE_ID" evidence/diagnostic-01
~~~

Capture is passive and continues through invalid/latched sensor readings,
nonfinite or missing temperature fields, changed boot/sequence, and more than
three seconds without fresh samples. These produce `temperature_status` events
and visible warnings; invalid values are never presented as valid temperature.
Raw records, including fault IDs and register snapshots, remain unchanged.
For invalid samples the CLI prints `valid: false`, null temperature fields and
a `host_error`. The original bytes and decoded record remain in the bundle.
After a gap or reboot, the first advancing sample establishes the new baseline.
Temperature stays unavailable until a consecutive sample advances the logger
clock. Duplicate or older records cannot restore validity.
Device/protocol or configured-limit mismatches and malformed transport data still
fail the capture. Add `--stop-on-fault` to fail immediately on temperature faults
or stale data when a test explicitly requires temperature monitoring.
Diagnostics send an in-band JSON status request. There is no Ctrl-C/REPL probing
and no automatic reboot. Old logger firmware supports passive capture but lacks
the new diagnostic/recovery commands.

Requests prefix the new command with a discard marker (`#` and a newline).
This also invalidates an abandoned command whose only missing byte was the
line terminator. Older logger firmware may report a parser error for the marker.
Uncorrelated console-parser errors are retained in raw/timeline evidence; they
cannot satisfy a command acknowledgement or a temperature-validity check.

Bundles contain original serial bytes, ScopeLoop timeline events and an artifact
hash manifest compatible with validate_bundle. The manifest's `temperature`
section records the policy, current validity, last issue and invalid-sample count.
A `complete` capture means acquisition finished; it does not certify healthy
temperature data. Failed operations retain their evidence and are marked failed.
Host UTC describes receipt; sample uptime_s
and host monotonic timestamps describe timing. A correct calendar clock is not
assumed on a remote instrument host.

## Faults and explicit recovery

The first fault is latched immediately. Records include a fault ID, actual and
expected configuration values and a register snapshot. Configuration is checked
before and after a conversion. A transient clearing on its own does **not**
make later samples valid.

A latched fault does not block capture or unrelated tests and does not require
recovery before continuing them. Recovery is needed only to restore valid
temperature measurements. No automatic reset, DUT shutdown or re-arm occurs.

After the owner stops the DUT load and confirms the fixture is idle, use the
current boot and fault ID from diagnostics:

~~~sh
scopeloop thermocouple recover "$PORT" "$DEVICE_ID" evidence/recovery-01 \
  "$BOOT_ID" "$FAULT_ID" 85 --dut-idle
~~~

This acknowledges one reinitialization, not permission to restart a DUT. The
logger cannot independently verify the caller's idle declaration. It verifies
all configuration and waits for three consecutive healthy conversions before
clearing its latch. A hardware fault, cutoff, conversion timeout or SPI failure
during verification keeps it invalid. Stale tokens and concurrent recovery
requests are rejected. Original fault evidence is retained after recovery.

For embedded clients, use `ThermocoupleConnection` and `TemperatureMonitor`
inside the owning test's session/resource workflow. The monitor records faults
by default; call `check_fresh()` regularly and use `temperature_c`, which is
`None` while invalid. Select `stop_on_fault=True` for strict operation, or use
the existing strict `TemperatureGuard` API directly. Neither API actuates a DUT.
Hold the connection across the whole test. A successful recovery never resumes
RF, enables a rail or closes a relay.
