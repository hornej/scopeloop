# ScopeLoop

Hardware development automation platform for LLM coding agents.

ScopeLoop enables AI coding assistants like Claude Code to autonomously develop and debug embedded firmware by providing direct access to hardware tools, build systems, and measurement instruments.

## Shared bench server (0.4)

Use the [shared server](docs/shared-server.md) for a dedicated Linux instrument host.
It serves a private dashboard and Streamable HTTP MCP over Tailscale. Named users
can request reviewed captures, reserve resources, run a synthetic self-test and
retrieve evidence from any authorized client. The host can optionally analyze
selected text using its own OpenAI project. Local CLI and stdio MCP remain available.
For repeated observations on an unchanged setup, the owner can approve a short
[series of identical requests](docs/shared-server.md#repeat-an-observation).

## Bench workflows

- [Portal Entryways Hub v2.0.1 dry relay pulses and CAN debugging](docs/portal-hub.md)
- [i.MX 95 camera preview](docs/camera.md)
- [Zero Pi HAT v0.1.0 shared-output control](docs/zero-pi-hat.md)
- [Hantek 2000 USB scope, DMM and generator](docs/hantek.md)
- [HMP4040 LAN setup, channel control and DC telemetry](docs/power-supply.md)
- [Scope ripple, noise floor and load-step evidence](docs/scope-capture.md)
- [Saleae capture, decode and native labels](docs/logic-capture.md)
- [ngscopeclient and PulseView exports](docs/waveform-viewers.md)
- [Ownership, device diagnostics and runtime updates](docs/bench-operations.md)
- [Thermocouple capture, diagnostics and explicit recovery](docs/thermocouples.md)
- [Host setup](docs/host-setup.md)
- [Focused ScopeLoop skill](skills/scopeloop-bench/SKILL.md)

## Features

- **MCP Integration**: Exposes hardware tools directly to Claude Code via Model Context Protocol
- **Build & Flash**: Automated firmware building (ESP-IDF) and flashing (esptool)
- **Serial Monitoring**: Capture and analyze serial output with timestamped logs
- **Oscilloscope Control**: Siglent SDS1000X-E integration for waveform capture and measurement
- **USB Bench Instrument**: Hantek 2000 scope snapshots, DMM readback and bounded AWG control
- **Logic Analyzer**: Saleae Logic 2 integration for digital signal analysis
- **Offline Viewers**: Verified evidence exports to ngscopeclient CSV and native PulseView sessions
- **Fixture Layer**: Model relays, Qwiic sensors, cameras, probes, and custom DUT actuation
- **Safety Guardrails**: Boot loop detection, circuit breakers, and rate limiting
- **Session Management**: Complete audit trail with artifacts and event timeline

## Installation

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev,saleae]"
```

## Quick Start

1. Initialize a project:
```bash
scopeloop init my-project --mcu esp32
```

2. Edit `scopeloop.yaml` to configure your devices and instruments.

3. Check status:
```bash
scopeloop status
```

4. Check whether this machine is ready to act as the instrument host:
```bash
scopeloop host status
```

5. List connected devices:
```bash
scopeloop devices
```

## Configuration

ScopeLoop uses a `scopeloop.yaml` file to configure your hardware setup:

```yaml
project:
  name: "My ESP32 Project"

runtime:
  mode: local
  host: null
  port: 8765
  data_dir: "~/ScopeLoop"

hardware:
  mcu: esp32
  board: esp32-devkitc

devices:
  dut:
    type: usb-serial
    match:
      vid: "0x10c4"
      pid: "0xea60"
    alias: "esp32-devkit"

flash:
  method: esptool
  device: dut
  baud: 460800

instruments:
  oscilloscope:
    type: siglent-sds1000x
    address: "192.0.2.100"
    probes:
      CH1:
        signal: "GPIO2 - PWM output"

fixtures:
  relay_card:
    type: relay-card
    connection:
      type: carrier-gpio
      controller: rp2350
      path: J5
    capabilities:
      - name: power_button
        kind: button
        channel: RELAY1
        signal: "Short DUT power-button pads"
        safe_state: open
        active_state: closed
```

## Instrument Host Modes

ScopeLoop treats the instrument host as the machine that physically owns the
USB instruments, serial ports, capture storage, and vendor applications.

Use `runtime.mode: local` while developing directly on a Mac or Windows
workstation. This is the default and is the right mode before a dedicated
hardware server is available. Later, the same project config can point at a
Linux hardware server without changing the project-level device and instrument
definitions.

ScopeLoop's supported hardware-host environment is a native Python virtualenv.
USB instruments and vendor GUI apps stay on the host OS.

Recommended local-first workflow:

```bash
.venv/bin/scopeloop host status
.venv/bin/scopeloop devices --verbose
```

For Saleae automation, install Logic 2, enable its automation server, and leave
the configured port at `10430` unless you have a reason to change it. For
PicoScope, install PicoScope 7 for GUI use; use PicoSDK or pyPicoSDK when you
want direct scripted captures.

See [docs/host-setup.md](docs/host-setup.md) for macOS, Windows, and dedicated
LattePanda Mu host setup notes.

See [electronic-load fault recovery](docs/electronic-load.md) for the Rigol
DL3021A / DL3000 remote reverse-connection alarm acknowledgment procedure and
its bench-validation limits.

## Fixture Layer

ScopeLoop separates calibrated bench instruments from physical test fixtures.
Instruments measure or generate signals. Fixtures manipulate and observe the
DUT's real-world state: relay-controlled button presses, battery disconnects,
fault injection, Qwiic/STEMMA QT sensors, temperature probes, light sensors,
thermal cameras, USB cameras, and small actuators.

Fixtures are described as capabilities in `scopeloop.yaml` so an agent can
generate reviewable test recipes such as "open the battery relay, press power,
wait for the status LED, capture thermal image, and verify recovery."

See [docs/hardware-spec.md](docs/hardware-spec.md) for the carrier board and
fixture expansion hardware direction.

## Reproducible logic evidence

Saleae captures can be driven from named recipes and saved as automatic,
hashed evidence bundles:

```bash
scopeloop logic connect --config scopeloop.yaml
scopeloop logic capture --recipe boot --metadata serial=unit-001 \
  --metadata board_revision=A --output-root ./captures
scopeloop logic compare --reference ./captures/known-good \
  --dut ./captures/dut --align-channel 0 --edge rising
```

Recipes define channels and sidecar names, digital/analog sample rates, the
Saleae logic-family setting, pre/post-trigger windows and timeout, UART
decoders, required arbitrary run metadata, and optional comparison defaults.
The original `.sal` remains untouched; the official API does not support native
channel-label mutation, so `channel-map.json` is authoritative.

See [docs/logic-capture.md](docs/logic-capture.md) for the schema, bundle
contents, electrical interpretation, trigger semantics, API limitations, and
known-good-versus-DUT workflow.

## Architecture

```
Claude Code → MCP Server → Instrument Host → Hardware
                              ↓
                    ┌─────────┴─────────┐
                    │  Resource Manager │
                    │  Session Manager  │
                    │  Safety Guardrails│
                    └───────────────────┘
```

## CLI Commands

- `scopeloop init <name>` - Initialize new project
- `scopeloop status` - Show project status
- `scopeloop devices` - List connected devices
- `scopeloop find-device --vid <vid> --pid <pid>` - Find specific device
- `scopeloop sessions list` - List development sessions
- `scopeloop safety status` - Show safety guardrail status
- `scopeloop safety reset` - Reset safety guardrails

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest

# Type checking
mypy src/scopeloop

# Linting
ruff check src/scopeloop
```

## License

MIT
