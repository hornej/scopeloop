# Shared bench server (0.4)

The Linux host runs one persistent service. The agent and browser can disconnect
after submission. The MU needs power, Tailscale connectivity and local access
to the equipment. Clients do not need an OpenAI key.

## Connect

Sign in to Tailscale on the machine running the agent. Use a user-owned device.
Tagged devices do not supply user identity headers and are denied. The network
owner must permit HTTPS to the node. The bench administrator adds the exact
login under **Manage access**. Use **Copy MCP URL** on the dashboard. Paste
the URL into a Streamable HTTP client, for example in Codex configuration.

```toml
[mcp_servers.scopeloop]
url = "https://BENCH-DNS-NAME/mcp"
```

Call `bench_status` for the caller's role, configured instruments, required
recipe metadata, holds, active jobs and the 30 most recent finished jobs.
Listing does not probe hardware. Start with `bench_submit` and this input.

```json
{"workflow":"replay","parameters":{},"request_id":"unique-client-run-001"}
```

Use a fresh request ID for each job. Reuse it for retries. Pass the returned
`id` as `job_id` to `bench_job` for measurements and download URLs.
The test uses synthetic data. It consumes no credits and opens no instruments.
A second client can run `scripts/verify_shared.py` with the HTTPS MCP URL as
its argument to test submission, disconnection and retrieval.

## Access and handoff

* **Viewer** can read shared hardware results, download evidence and run
  offline replay. Grant this only to people trusted with raw captures,
  instrument identities and run metadata.
* **Operator** adds configured [logic recipes](logic-capture.md) and HMP4040
  status if configured. Supply telemetry alone cannot establish AC ripple.
* **Engineer** adds [scope recipes](scope-capture.md). Use CH1 through CH4,
  up to two million explicitly requested points and no input file paths.
* **Admin** is the owner in private configuration. Only this identity can
  manage roles, approve handoffs and run paid analysis. Agents signed in
  under one Tailscale login share its authority. Give each person a separate login.

The admin can also request a [direct i.MX 95 camera preview](camera.md) with
`camera` and empty parameters. Only the dashboard can approve, view or stop
the preview. The session retains counts and timing. Video stays in memory.

On configured benches, the owner can also use the [Portal Hub](portal-hub.md)
for dry output pulses, CAN listening and explicit CAN transmissions. Each
action requires a separate dashboard handoff. Hub evidence is owner-only.

Use `bench_reserve` with a configured resource (scope, logic, camera, portal_hub or supply) and
1–30 minutes. Use zero minutes to release your hold. Reservations govern this
service. Cooperative host locks protect actual driver sessions. Local CLI users,
vendor software and people at the front panel still need a handoff.

Submit a logic job using parameters such as
`{"recipe":"boot","metadata":{"fixture":"checked"},"native_labels":false}`.
Use a real recipe and the metadata fields listed by the server. The owner must
check the setup and obtain the current operator's explicit idle handoff before
approving a specific job in the dashboard. Approval starts the job immediately
or fails if busy. No reusable permission is created. Independent instruments
can operate concurrently when safe. Each job owns one instrument workflow.
Keep shared DUT dependencies under one operator. No job can preempt a running
test. Use `bench_cancel` for pending requests. Removing access cancels
pending requests that lost authorization.

The optional `analyze` workflow takes `evidence` (up to 64,000 UTF-8 bytes)
and an optional `prompt`. It sends that text to the configured OpenAI project
and consumes API credits or billing. Only submit approved data. Inputs and
answers persist locally. The analysis model has no hardware tools. No other
workflow invokes a model. Raw commands, power changes, firmware operations,
safety resets and role management are outside remote MCP.

## Operations

Follow [bench operations](bench-operations.md) for the release process. Install
the wheel with server and Saleae extras using the tested constraints. Use the
unit template in `deploy/scopeloop.service` with an unprivileged user. Provide
the private instrument config and a writable state directory on the data volume.
Logic 2 needs write access to its capture directories. Bind the existing host
lock directory into the service and verify identical device and inode numbers.
Use one scheduler. The local CLI and stdio server have a separate trust boundary.

The root-owned environment file specifies BENCH_HOST (exact DNS name),
BENCH_OWNER (Tailscale login), BENCH_PROJECT and BENCH_MODEL. Leave the last
two empty to disable analysis. The optional OpenAI credential comes from a
systemd LoadCredentialEncrypted drop-in named openai. Rotate this host-bound
snapshot when changing keys and restart during an idle handoff. Root can
decrypt it. Keep vault access tokens off the instrument host.

The backend trusts Tailscale Serve identity headers on a Unix socket inside a
0700 directory. Never expose the backend directly on TCP. Proxy tailnet HTTPS
to this socket only. Confirm no public Funnel, restrict collaborator grants
to HTTPS, and separately verify LAN isolation. Network access and application
roles are independent.

SQLite records the queue, roles, holds and activity. Preserve sessions,
evidence and the database when rolling back. A crash marks running jobs
interrupted. Reconcile the setup before requesting a new run. Pending hardware
jobs still need approval. Unstarted software jobs resume. Monitor disk usage
and back up state. There is no automatic evidence deletion.

During an idle handoff, roll back by removing only this Serve handler, stopping
and disabling the shared unit, then restoring the previous release symlink
atomically. Keep the private configuration and evidence.
