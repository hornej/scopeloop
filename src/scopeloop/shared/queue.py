"""One durable scheduler per host. Mutations run on the ASGI event loop, never in threads."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from scopeloop import __version__
from scopeloop.camera import CameraPreview
from scopeloop.resources import HostLease, ResourceManager
from scopeloop.saleae_labels import sha256
from scopeloop.session import SessionManager
from scopeloop.shared.workflows import LIVE, RequestError, Workflows

LOG = logging.getLogger(__name__)
ROLES = {"viewer": 0, "operator": 1, "engineer": 2, "admin": 3}
REQUIRED = {
    "scope": "engineer",
    "logic": "operator",
    "supply": "operator",
    "portal_hub": "admin",
    "camera": "admin",
    "analyze": "admin",
    "replay": "viewer",
}
PENDING = ("waiting", "queued")
LOGIN = re.compile(r"[\w.+@-]{1,200}", re.ASCII)
DDL = """
CREATE TABLE IF NOT EXISTS users (login TEXT PRIMARY KEY, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reservations (
    kind TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL, params TEXT NOT NULL,
    state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
    session TEXT, result TEXT, nonce TEXT, UNIQUE(owner,nonce)
);
CREATE INDEX IF NOT EXISTS active ON jobs(state,kind);
CREATE TABLE IF NOT EXISTS events (ts REAL, actor TEXT, event TEXT, subject TEXT);
"""


class Bench:
    def __init__(self, root: Path, owner: str, workflows: Workflows):
        self.root = root.resolve()
        self.owner = owner.lower()
        if not LOGIN.fullmatch(self.owner):
            raise ValueError("Invalid administrator")
        self.flows = workflows
        self.resources = ResourceManager()
        self.tasks = {}
        self.preview: CameraPreview | None = None
        self.wakeup = asyncio.Event()
        self.stopping = False

    @asynccontextmanager
    async def serve(self):
        self.root.mkdir(parents=True, exist_ok=True)
        lease = HostLease("scopeloop-shared-service", self.root)
        lease.acquire()
        try:
            self.db = sqlite3.connect(self.root / "queue.sqlite3")
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(DDL)
            with self.db:
                for row in self.db.execute("SELECT * FROM jobs WHERE state='running'").fetchall():
                    self._state(row["id"], "interrupted", "server")
                self.db.execute("DELETE FROM reservations WHERE until<=?", (time.time(),))
            for kind in self.flows.registry:
                await self.resources.register(kind, kind, self._unused, self._unused)
            worker = asyncio.create_task(self._worker(), name="scopeloop-scheduler")
            try:
                yield
            finally:
                self.stopping = True
                if self.preview:
                    self.preview.stop()
                self.wakeup.set()
                await worker
                await asyncio.gather(*self.tasks.values(), return_exceptions=True)
                await self.resources.shutdown()
        finally:
            if hasattr(self, "db"):
                self.db.close()
            lease.release()

    async def _unused(self, *args):
        # Each workflow uses the existing drivers and their own connection lifecycles.
        raise RuntimeError("Scheduler resources support locking only")

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def audit(self, actor, event, subject):
        self.db.execute("INSERT INTO events VALUES (?,?,?,?)", (time.time(), actor, event, subject))

    def role(self, login):
        if login == self.owner:
            return "admin"
        user = self.one("SELECT role FROM users WHERE login=?", login)
        return user["role"] if user else None

    def require(self, login, role="viewer"):
        if ROLES.get(self.role(login), -1) < ROLES[role]:
            raise RequestError("Permission denied")

    def _state(self, job, state, actor, result=None):
        value = json.dumps(result, allow_nan=False) if result is not None else None
        self.db.execute(
            "UPDATE jobs SET state=?,updated=?,result=? WHERE id=?",
            (state, time.time(), value, job),
        )
        self.audit(actor, state, job)
        self.wakeup.set()

    def set_role(self, admin, login, role):
        self.require(admin, "admin")
        login = login.lower().strip()
        if (
            login == self.owner
            or not LOGIN.fullmatch(login)
            or role not in ("viewer", "operator", "engineer", "revoke")
        ):
            raise RequestError("Invalid login or role")
        with self.db:
            self.db.execute("DELETE FROM users WHERE login=?", (login,))
            if role != "revoke":
                self.db.execute("INSERT INTO users VALUES (?,?)", (login, role))
            self.audit(admin, role, login)
            self.db.execute("DELETE FROM reservations WHERE owner=?", (login,))
            rows = self.db.execute(
                "SELECT * FROM jobs WHERE owner=? AND state IN ('queued','waiting')", (login,)
            ).fetchall()
            for row in rows:
                if ROLES.get(role, -1) < ROLES[REQUIRED[row["kind"]]]:
                    self._state(row["id"], "cancelled", admin)
            self.wakeup.set()
        return {"login": login, "role": role}

    def _holder(self, kind):
        return self.one("SELECT * FROM reservations WHERE kind=? AND until>?", kind, time.time())

    def reserve(self, login, kind, minutes):
        self.require(login, "operator")
        if (
            kind not in LIVE
            or kind not in self.flows.registry
            or type(minutes) is not int
            or not 0 <= minutes <= 30
        ):
            raise RequestError("Choose a configured instrument and 0–30 minutes")
        self.require(login, REQUIRED[kind])
        held = self._holder(kind)
        if held and held["owner"] != login:
            raise RequestError("Reserved by another user")
        if minutes and kind in self.tasks:
            raise RequestError("Resource busy")
        with self.db:
            self.db.execute("DELETE FROM reservations WHERE kind=?", (kind,))
            if minutes:
                self.db.execute(
                    "INSERT INTO reservations VALUES (?,?,?)",
                    (kind, login, time.time() + minutes * 60),
                )
            self.audit(login, "reserve" if minutes else "release", kind)
            self.wakeup.set()
        return {"resource": kind, "minutes": minutes}

    def submit(self, login, kind, params, nonce=None):
        if kind not in REQUIRED:
            raise RequestError("Unknown workflow")
        self.require(login, REQUIRED[kind])
        payload = json.dumps(self.flows.validate(kind, params), sort_keys=True, allow_nan=False)
        if nonce is not None:
            if not isinstance(nonce, str) or not re.fullmatch(r"[\w.-]{1,100}", nonce):
                raise RequestError("Invalid request ID")
            prev = self.one("SELECT * FROM jobs WHERE owner=? AND nonce=?", login, nonce)
            if prev:
                if prev["params"] != payload or prev["kind"] != kind:
                    raise RequestError("Request ID already used for a different job")
                return self.detail(login, prev["id"])
        if (
            self.one(
                "SELECT count(*) FROM jobs WHERE owner=? AND state IN "
                "('queued','running','waiting')",
                login,
            )[0]
            >= 12
        ):
            raise RequestError("Too many outstanding jobs")
        job = uuid.uuid4().hex
        now = time.time()
        state = "waiting" if kind in LIVE else "queued"
        with self.db:
            self.db.execute(
                "INSERT INTO jobs(id,owner,kind,params,state,created,updated,nonce)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (job, login, kind, payload, state, now, now, nonce),
            )
            self.audit(login, "submitted", job)
        self.wakeup.set()
        return self.detail(login, job)

    def _job(self, job):
        row = self.one("SELECT * FROM jobs WHERE id=?", job)
        if not row:
            raise RequestError("Unknown job")
        return row

    def review(self, login, job):
        """One human approval starts one idle resource immediately. Never save permission."""
        self.require(login, "admin")
        row = self._job(job)
        if self.stopping or row["state"] != "waiting" or row["kind"] not in LIVE:
            raise RequestError("Job is not awaiting handoff")
        self._start(row, login)
        return self.detail(login, job)

    def cancel(self, login, job):
        self.require(login)
        row = self._job(job)
        if login not in (self.owner, row["owner"]) or row["state"] not in PENDING:
            raise RequestError("Only your pending jobs can be cancelled")
        with self.db:
            self._state(job, "cancelled", login)
        return self.detail(login, job)

    def camera_preview(self, login, job) -> CameraPreview:
        self.require(login, "admin")
        if not self.preview or self.preview.job != job:
            raise RequestError("Preview is not running")
        return self.preview

    @staticmethod
    def _summary(row):
        return {
            key: row[key]
            for key in ("id", "owner", "kind", "state", "created", "updated", "session")
        }

    def detail(self, login, job):
        self.require(login)
        row = self._job(job)
        view = self._summary(row)
        if login in (row["owner"], self.owner):
            view["parameters"] = json.loads(row["params"])
        if row["result"] and (row["kind"] not in {"analyze", "portal_hub"} or login == self.owner):
            view["result"] = json.loads(row["result"])
        return view

    def status(self, login):
        self.require(login)
        privileges = ROLES[self.role(login)]
        workflows = {
            kind: {
                **info,
                "role": REQUIRED[kind],
                "allowed": privileges >= ROLES[REQUIRED[kind]],
                "handoff_required": kind in LIVE,
            }
            for kind, info in self.flows.registry.items()
        }
        running = [
            self._summary(r)
            for r in self.db.execute(
                "SELECT * FROM jobs WHERE state IN ('running','waiting','queued') ORDER BY created"
            )
        ]
        recent = [
            self._summary(r)
            for r in self.db.execute(
                "SELECT * FROM jobs WHERE state NOT IN ('running','waiting','queued') "
                "ORDER BY updated DESC LIMIT 30"
            )
        ]
        holds = [
            dict(r)
            for r in self.db.execute("SELECT * FROM reservations WHERE until>?", (time.time(),))
        ]
        result = {
            "version": __version__,
            "login": login,
            "role": self.role(login),
            "workflows": workflows,
            "reservations": holds,
            "jobs": running + recent,
        }
        if login == self.owner:
            result["users"] = [
                dict(r) for r in self.db.execute("SELECT * FROM users ORDER BY login")
            ]
            result["activity"] = [
                dict(r)
                for r in self.db.execute("SELECT * FROM events ORDER BY rowid DESC LIMIT 20")
            ]
        return result

    def artifact_path(self, detail, name):
        job = detail["id"]
        result = detail.get("result", {})
        if name not in result.get("files", {}):
            raise RequestError("Unknown file")
        root = (self.root / "evidence" / job / result["bundle"]).resolve()
        path = (root / name).resolve()
        if (
            (self.root / "evidence" / job) not in root.parents
            or root not in path.parents
            or not path.is_file()
            or sha256(path) != result["files"][name]
        ):
            raise RequestError("Artifact failed verification")
        return path

    def _start(self, row, actor):
        kind, job, owner = row["kind"], row["id"], row["owner"]
        self.require(owner, REQUIRED[kind])
        if kind not in self.flows.registry:
            raise RequestError("No longer configured")
        held = self._holder(kind)
        if kind in self.tasks or (held and held["owner"] != owner):
            raise RequestError("Busy or reserved for a different user")
        with self.db:
            if kind in LIVE:
                self.audit(actor, "idle_handoff", job)
            self._state(job, "running", actor)
        if kind == "camera":
            self.preview = CameraPreview(self.flows.config.instruments.camera, job)
        task = asyncio.create_task(self._run(row), name=job)
        self.tasks[kind] = task
        task.add_done_callback(lambda t: self._done(kind, t))

    def _done(self, kind, task):
        if kind == "camera" and self.preview:
            self.preview.stop()
            self.preview = None
        self.tasks.pop(kind, None)
        if not task.cancelled() and task.exception():
            LOG.error("Worker ended unexpectedly for %s", kind)
            with self.db:
                self._state(task.get_name(), "interrupted", "server")
        self.wakeup.set()

    async def _worker(self):
        while not self.stopping:
            self.wakeup.clear()
            rows = self.db.execute(
                "SELECT * FROM jobs WHERE state='queued' ORDER BY rowid"
            ).fetchall()
            for row in rows:
                if row["kind"] in self.tasks:
                    continue
                if row["kind"] in LIVE:
                    # A service restart can never authorize physical action.
                    with self.db:
                        self._state(row["id"], "waiting", "server")
                    continue
                try:
                    self._start(row, "server")
                except RequestError:
                    with self.db:
                        self._state(row["id"], "cancelled", "server")
            await self.wakeup.wait()

    async def _run(self, row):
        job, kind = row["id"], row["kind"]
        async with self.resources.lock(kind, job):
            session = await SessionManager(self.root / "sessions").create_session(
                project_name=self.flows.config.project.name,
                description=f"{kind} {job}",
                config_content=self.flows.config.model_dump_json() if kind in LIVE else None,
            )
            await session.start()
            with self.db:
                self.db.execute("UPDATE jobs SET session=? WHERE id=?", (session.session_id, job))
            await session.log_event(
                "agent", "job_started", {**self._summary(row), "state": "running"}
            )
            root = self.root / "evidence" / job
            root.mkdir(parents=True, exist_ok=False)
            state = "interrupted"
            try:
                if kind == "camera":
                    result = await self.camera_preview(row["owner"], job).run()
                else:
                    result = await self.flows.run(kind, json.loads(row["params"]), root, job)
                (root / "result.json").write_text(
                    json.dumps(result, allow_nan=False), encoding="utf8"
                )
                state = "complete"
            except Exception as e:
                # Driver errors can include private addresses and provider error bodies.
                result = {
                    "error": type(e).__name__,
                    "message": "Workflow failed. Check the MU session.",
                }
                state = "failed"
                await session.log_event("system", "workflow_failed", {"error": type(e).__name__})
            finally:
                await session.log_event("system", "job_finished", {"id": job, "state": state})
                await session.end(
                    {"complete": "success", "failed": "failure"}.get(state, "interrupted")
                )
            with self.db:
                self._state(job, state, "server", result)
