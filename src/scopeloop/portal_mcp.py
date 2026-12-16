"""Typed local MCP tools. No caller-specified endpoints, filesystem paths or raw serial."""

from mcp.types import Tool, ToolAnnotations

from scopeloop.devices import DeviceManager
from scopeloop.portal_hub import ACTIONS, TEST_USB, local_run

PREFIX = "scopeloop_portal_hub_"


def _tool(name: str, description: str) -> Tool:
    schema = ACTIONS[name].model_json_schema()
    schema["properties"]["idle"] = {
        "type": "boolean",
        "const": True,
        "description": "Only after the current bench owner explicitly handed over the idle hub.",
    }
    schema.setdefault("required", []).append("idle")
    return Tool(
        name=PREFIX + name,
        description=description,
        inputSchema=schema,
        annotations=ToolAnnotations(readOnlyHint=name in ("status", "listen")),
    )


TOOLS = [
    Tool(
        name=PREFIX + "discover",
        description="Enumerate shared test VID/PID candidates without opening any device.",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=ToolAnnotations(readOnlyHint=True),
    ),
    _tool("status", "Check Portal Hub v2.0.1 firmware and driver readiness over USB."),
    _tool("bus_read", "Consume one batch from an existing Portal CAN stream. No CAN transmit."),
    _tool("pulse", "With explicit authorization, pulse a dry output. No contact measurement."),
    _tool("listen", "Capture Classic CAN and CAN FD in listen-only mode. Rates in bit/s."),
    _tool("send", "With explicit authorization, transmit a CAN frame. Hex data, rates in bit/s."),
]


async def dispatch(name, args, config, resources, client, session):
    key = name.removeprefix(PREFIX)
    if key == "discover" and not args:
        return await DeviceManager().diagnose(TEST_USB)
    fields = dict(args)
    if key not in ACTIONS or fields.pop("idle", None) is not True:
        raise ValueError("Select a valid hub operation after explicit idle handoff")
    return await local_run(config, ACTIONS[key].model_validate(fields), resources, client, session)
