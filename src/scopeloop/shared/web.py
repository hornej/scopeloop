"""Private Tailscale Serve backend, listening only on a protected Unix socket."""

from __future__ import annotations

import argparse
import asyncio
import os
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import RequestBodyLimitMiddleware, TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from starlette.routing import Mount, Route

from scopeloop.config import load_config
from scopeloop.shared.queue import Bench
from scopeloop.shared.workflows import Analyst, RequestError, Workflows

STATIC = Path(__file__).parent
MAX_BYTES = 100000


class Tailnet:
    """Trust only the Serve proxy on a private socket. Never listen on the LAN."""

    def __init__(self, app, bench, host):
        self.app, self.bench, self.host = app, bench, host

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        users = headers.getlist("tailscale-user-login")
        login = users[0].lower() if len(users) == 1 else ""
        origins = headers.getlist("origin")
        origin = ["https://" + self.host]
        # Serve's Unix-socket proxy uses Host: localhost and supplies the external
        # authority in X-Forwarded-Host. Never trust an arbitrary proxy or a chain.
        hosts = headers.getlist("host")
        forwarded = headers.getlist("x-forwarded-host")
        valid = ([self.host], [self.host + ":443"])
        if hosts == ["localhost"] and forwarded in valid:
            scope = dict(scope)
            scope["headers"] = [
                (key, self.host.encode("ascii") if key == b"host" else value)
                for key, value in scope["headers"]
            ]
            hosts = [self.host]
        if (
            hosts not in valid
            or (forwarded and forwarded not in valid)
            or (origins and origins != origin)
            or not self.bench.role(login)
            or (
                scope["path"] == "/action"
                and (
                    origins != origin
                    or headers.get("x-scopeloop") != "dashboard"
                    or headers.get("content-type") != "application/json"
                )
            )
        ):
            return await PlainTextResponse("ScopeLoop access denied", 403)(scope, receive, send)
        scope.setdefault("state", {})["login"] = login

        async def secure(message):
            if message["type"] == "http.response.start":
                message["headers"].extend(
                    [
                        (b"cache-control", b"private, no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (
                            b"content-security-policy",
                            b"default-src 'self'; frame-ancestors 'none'; "
                            b"base-uri 'none'; object-src 'none'; form-action 'self'",
                        ),
                        (b"referrer-policy", b"no-referrer"),
                    ]
                )
            await send(message)

        await self.app(scope, receive, secure)


def make_app(bench: Bench, host: str):
    mcp = FastMCP(
        "ScopeLoop",
        stateless_http=True,
        json_response=True,
        instructions="Read bench_status first. Use an active repeat_handoff for an identical "
        "requested observation with repeat_of. Otherwise submit once, then poll bench_job. "
        "A waiting job needs a human idle handoff. Share its review_url once, never approve "
        "it yourself. Continue independent offline work. Paid analysis only on request.",
        max_request_body_size=MAX_BYTES,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[host, host + ":443"], allowed_origins=["https://" + host]
        ),
    )
    base = "https://" + host

    def caller(ctx):
        return ctx.request_context.request.state.login

    def detail(login, job):
        data = bench.detail(login, job)
        if data["state"] == "waiting":
            data["review_url"] = f"{base}/#job={job}"
        files = data.get("result", {}).get("files", {})
        if files:
            data["downloads"] = {
                name: f"{base}/files/{job}/{quote(name, safe='/')}" for name in files
            }
        return data

    @mcp.tool()
    async def bench_status(ctx: Context) -> dict[str, Any]:
        """Get my role, configured capabilities, required logic metadata, holds and jobs.
        Configured instruments have not been probed. No hardware access.
        """
        status = bench.status(caller(ctx))
        status.pop("users", None)
        status.pop("activity", None)
        return status

    @mcp.tool()
    async def bench_job(ctx: Context, job_id: str) -> dict[str, Any]:
        """Fetch current state, measurements and verified artifact URLs by job ID."""
        return detail(caller(ctx), job_id)

    @mcp.tool()
    async def bench_submit(
        ctx: Context,
        workflow: str,
        request_id: str,
        parameters: dict | None = None,
        repeat_of: str | None = None,
    ) -> dict[str, Any]:
        """Queue one job. Use a unique request_id and reuse it only for retries.
        To repeat a completed observation under the same login and unchanged setup, supply
        the original job ID from bench_status.repeat_handoffs as repeat_of, omit parameters
        and use a fresh request_id. No automatic retries or changed settings.
        replay: {} (offline, no hardware). logic: {recipe,metadata?,native_labels?}.
        scope: {kind,channel?,signal,probe,connection,ground,limitations?,points?,timeout?}
        without input paths. supply: {} reads status. camera: {} requests a private dashboard
        preview (admin only, no recording). Hardware waits for manual handoff.
        portal_hub (admin only) uses action and the fields in workflows.portal_hub.actions.
        Use status or listen for observation. Pulse and send require explicit authorization.
        analyze: {evidence,prompt?} explicitly sends text to OpenAI, admin only, billable.
        Only submit workflows marked allowed by bench_status.
        """
        login = caller(ctx)
        job = bench.submit(login, workflow, parameters or {}, request_id, repeat_of=repeat_of)
        return detail(login, job["id"])

    @mcp.tool()
    async def bench_cancel(ctx: Context, job_id: str) -> dict[str, Any]:
        """Cancel your own waiting or queued job. Running jobs are never preempted."""
        return bench.cancel(caller(ctx), job_id)

    @mcp.tool()
    async def bench_reserve(ctx: Context, resource: str, minutes: int) -> dict[str, Any]:
        """Reserve scope, logic, portal_hub, camera or supply for 1–120 minutes. Use 0 to release.
        This schedules access within the service. It cannot authorize a live job.
        """
        return bench.reserve(caller(ctx), resource, minutes)

    remote = mcp.streamable_http_app()

    async def static(request):
        file = {"/": "dashboard.html", "/bench.css": "bench.css", "/bench.js": "bench.js"}[
            request.url.path
        ]
        return FileResponse(STATIC / file)

    async def status(request):
        return JSONResponse(bench.status(request.state.login))

    async def job(request):
        return JSONResponse(detail(request.state.login, request.path_params["job"]))

    async def preview(request):
        camera = bench.camera_preview(request.state.login, request.path_params["job"])
        return StreamingResponse(
            camera.stream(),
            media_type="multipart/x-mixed-replace; boundary=scopeloop",
            headers={"Cross-Origin-Resource-Policy": "same-origin"},
        )

    async def download(request):
        path = await asyncio.to_thread(
            bench.artifact_path,
            bench.detail(request.state.login, request.path_params["job"]),
            request.path_params["name"],
        )
        return FileResponse(path, filename=path.name, media_type="application/octet-stream")

    async def action(request: Request):
        login = request.state.login
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise RequestError("JSON object required")
            kind = body["action"]
            if kind == "role":
                result = bench.set_role(login, body["login"], body["role"])
            elif kind == "submit":
                result = bench.submit(
                    login,
                    body["workflow"],
                    body["parameters"],
                    body["request_id"],
                    repeat_of=body.get("repeat_of"),
                )
            elif kind == "approve" and body.get("idle_handoff") is True:
                result = bench.review(
                    login, body["job"], allow_repeats=body.get("allow_repeats", False)
                )
            elif kind == "end_repeats":
                result = bench.end_repeats(login, body["job"])
            elif kind == "cancel":
                result = bench.cancel(login, body["job"])
            elif kind == "stop_preview":
                bench.camera_preview(login, body["job"]).stop()
                result = {"stopping": True}
            elif kind == "reserve":
                result = bench.reserve(login, body["resource"], body["minutes"])
            else:
                raise RequestError("Invalid action")
            return JSONResponse(result)
        except RequestError:
            raise
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            raise RequestError("Invalid request") from None

    async def refused(request, error):
        return JSONResponse({"error": str(error)}, status_code=400)

    @asynccontextmanager
    async def lifespan(app):
        async with bench.serve(), mcp.session_manager.run():
            yield

    return Starlette(
        lifespan=lifespan,
        exception_handlers={RequestError: refused},
        middleware=[
            Middleware(Tailnet, bench=bench, host=host),
            Middleware(RequestBodyLimitMiddleware, max_body_size=MAX_BYTES),
        ],
        routes=[
            Route("/", static),
            Route("/bench.js", static),
            Route("/bench.css", static),
            Route("/status", status),
            Route("/jobs/{job}", job),
            Route("/jobs/{job}/preview.mjpg", preview),
            Route("/files/{job}/{name:path}", download),
            Route("/action", action, methods=["POST"]),
            Mount("/", app=remote),
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--host", required=True, help="Exact Tailscale HTTPS hostname")
    parser.add_argument(
        "--owner", required=True, help="Tailscale user login of the bench administrator"
    )
    parser.add_argument("--project")
    parser.add_argument("--model")
    args = parser.parse_args()
    info = args.socket.parent.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        parser.error("Use a private socket directory owned by this service (0700)")
    analyst = None
    if args.project and args.model:
        credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "openai"
        analyst = Analyst(args.project, args.model, credential)
    engine = Workflows(load_config(args.config), analyst)
    app = make_app(Bench(args.data, args.owner, engine), args.host)
    uvicorn.run(app, uds=str(args.socket), proxy_headers=False, access_log=False, ws="none")
