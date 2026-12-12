"""HTTP API and static approval console.

The people-facing half of SeatOps. Agents talk to the MCP server; humans talk
to this. Every decision a person makes (submit, answer, approve, reject,
resume, roll back) enters the system here and nowhere else.

Identity is a stub: the `X-Acting-As` header names an employee, standing in for
the SSO session a real deployment would have. Authorisation is real: roles and
separation of duties are enforced server-side on every call.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..agent.models import available_models
from ..app import AppContext, build_context
from ..changes import APPROVER_ROLE, ChangeError, NotAllowed
from ..connector import NotFound, VendorError
from ..vendor import Chaos
from ..workflow import RunError, RunService

log = logging.getLogger("seatops.web")
STATIC_DIR = Path(__file__).parent / "static"


class ConsoleFiles(StaticFiles):
    """The console's files, always revalidated.

    Without a Cache-Control header browsers guess a freshness lifetime from
    Last-Modified and keep running an old app.js after an upgrade. `no-cache`
    still allows a cheap 304 through the ETag.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Any:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response

SAMPLE_REQUESTS = [
    "Please move the Design team to floor 3 and keep everyone in the same zone.",
    "Swap Hannah Berg and Tomas Silva.",
    "Ben Carter just joined Workplace and has no desk. Give him one on floor 1 near Dana Whitfield.",
    "Move Alex Kim to floor 3.",
    "Move Chris Wong into the Secure Lab on floor 2.",
    "I'd like a standing desk on floor 2.",
]


class NewRun(BaseModel):
    text: str = Field(min_length=3, max_length=2000)
    model: str | None = None


class Answer(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class Approval(BaseModel):
    plan_hash: str
    comment: str = Field(default="", max_length=1000)


class Rejection(BaseModel):
    comment: str = Field(default="", max_length=1000)
    revise: bool = False


class Comment(BaseModel):
    comment: str = Field(default="", max_length=1000)


class ChaosSettings(BaseModel):
    error_rate: float = Field(default=0.0, ge=0, le=0.9)
    lost_response_rate: float = Field(default=0.0, ge=0, le=0.9)
    writes_until_outage: int | None = Field(default=None, ge=0, le=1000)
    latency_ms: int = Field(default=0, ge=0, le=2000)


def create_app(ctx: AppContext | None = None) -> FastAPI:
    owns_context = ctx is None
    background: set[asyncio.Task[Any]] = set()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.ctx = ctx or build_context()
        app.state.runs = RunService(app.state.ctx)
        if recovered := app.state.runs.recover():
            log.warning("Marked %d interrupted run(s) as failed", recovered)
        yield
        if owns_context:
            await app.state.ctx.aclose()

    app = FastAPI(title="SeatOps", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)

    def context() -> AppContext:
        return app.state.ctx

    def runs() -> RunService:
        return app.state.runs

    def spawn(coro: Any) -> None:
        async def guarded() -> None:
            try:
                await coro
            except (ChangeError, VendorError) as exc:  # the outcome is on the change set
                log.info("Background task ended: %s", exc)
            except Exception:
                log.exception("Background task crashed")

        task = asyncio.create_task(guarded())
        background.add(task)
        task.add_done_callback(background.discard)

    # ----- errors -----

    @app.exception_handler(ChangeError)
    async def _change_error(_: Request, exc: ChangeError) -> JSONResponse:
        return JSONResponse({"error": {"code": exc.code, "message": str(exc),
                                       "issues": [i.to_dict() for i in exc.issues]}},
                            status_code=exc.status_code)

    @app.exception_handler(RunError)
    async def _run_error(_: Request, exc: RunError) -> JSONResponse:
        return JSONResponse({"error": {"code": "run_error", "message": str(exc)}},
                            status_code=exc.status_code)

    @app.exception_handler(VendorError)
    async def _vendor_error(_: Request, exc: VendorError) -> JSONResponse:
        status = 404 if isinstance(exc, NotFound) else 502
        return JSONResponse({"error": {"code": exc.code or "vendor_error", "message": str(exc)}},
                            status_code=status)

    # ----- identity -----

    async def directory() -> dict[str, dict[str, Any]]:
        people = (await context().client.search_employees(limit=200))["items"]
        return {p["id"]: p for p in people}

    async def acting_as(request: Request) -> dict[str, Any]:
        user_id = request.headers.get("x-acting-as", "").strip().upper()
        if not user_id:
            raise HTTPException(401, "Send X-Acting-As with an employee id.")
        try:
            user = await context().client.get_employee(user_id)
        except NotFound:
            raise HTTPException(401, f"Unknown employee {user_id}.") from None
        return {**user, "roles": context().store.roles_of(user_id)}

    def require_approver(user: dict[str, Any]) -> None:
        if APPROVER_ROLE not in user["roles"]:
            raise NotAllowed(f"{user['name']} does not have the {APPROVER_ROLE} role.")

    # ----- serialisation -----

    def change_set_view(cs: dict[str, Any], people: dict[str, dict[str, Any]]) -> dict[str, Any]:
        def name(employee_id: str | None) -> str | None:
            return people.get(employee_id or "", {}).get("name", employee_id)

        view = {k: cs[k] for k in ("id", "created_at", "updated_at", "run_id", "requester_id",
                                   "proposed_by", "status", "summary", "rationale", "moves",
                                   "plan_hash", "risk", "reverts", "reverted_by", "error")}
        view["requester_name"] = name(cs["requester_id"])
        view["steps"] = [{**s, "name": name(s["employee_id"])} for s in cs["steps"]]
        view["approvals"] = [{**a, "actor_name": name(a["actor_id"])} for a in cs["approvals"]]
        return view

    def run_view(run: dict[str, Any], people: dict[str, dict[str, Any]]) -> dict[str, Any]:
        view = {k: run[k] for k in ("id", "created_at", "updated_at", "requester_id",
                                    "request_text", "model", "status", "outcome", "stats",
                                    "change_set_id")}
        view["requester_name"] = people.get(run["requester_id"], {}).get("name", run["requester_id"])
        # What the list shows: the change set's state once there is one.
        display = run["status"]
        if run["status"] == "awaiting_approval" and run["change_set_id"]:
            display = context().store.get_change_set(run["change_set_id"])["status"]  # type: ignore[index]
        view["display_status"] = display
        return view

    # ----- meta -----

    @app.get("/api/meta")
    async def meta() -> dict[str, Any]:
        people = await directory()
        store = context().store
        return {
            "models": available_models(),
            "default_model": context().settings.default_model,
            "samples": SAMPLE_REQUESTS,
            "users": [{"id": p["id"], "name": p["name"], "team": p["team"], "title": p["title"],
                       "roles": store.roles_of(p["id"])} for p in people.values()],
        }

    @app.get("/api/space")
    async def space() -> dict[str, Any]:
        client = context().client
        seats = (await client.list_seats(limit=200))["items"]
        floors = await client.list_floors()
        for floor in floors:
            for zone in floor["zones"]:
                zone["seats"] = [s for s in seats if s["zone_id"] == zone["id"]]
        return {"floors": floors}

    # ----- runs -----

    @app.get("/api/runs")
    async def list_runs() -> dict[str, Any]:
        people = await directory()
        return {"runs": [run_view(r, people) for r in context().store.list_runs()]}

    @app.post("/api/runs", status_code=201)
    async def create_run(body: NewRun, user: dict[str, Any] = Depends(acting_as)) -> dict[str, Any]:
        model = body.model or context().settings.default_model
        allowed = {m["id"] for m in available_models() if m["available"]}
        if model.partition(":")[0] not in allowed:
            raise HTTPException(400, f"Model {model} is not available. Check the API key in .env.")
        run = await runs().create(requester_id=user["id"], text=body.text, model=model)
        runs().spawn(run["id"])
        return {"run": run_view(run, await directory())}

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str, after: int = 0) -> dict[str, Any]:
        people = await directory()
        store = context().store
        run = runs().get(run_id)
        return {
            "run": run_view(run, people),
            "change_sets": [change_set_view(cs, people)
                            for cs in store.list_change_sets(run_id=run_id)],
            "events": store.audit_entries(run_id=run_id, after=after, limit=1000),
        }

    @app.post("/api/runs/{run_id}/answer")
    async def answer(run_id: str, body: Answer,
                     user: dict[str, Any] = Depends(acting_as)) -> dict[str, Any]:
        if runs().get(run_id)["requester_id"] != user["id"]:
            raise HTTPException(403, "Only the requester can answer the agent's question.")
        run = runs().answer(run_id, actor_id=user["id"], text=body.text)
        runs().spawn(run_id)
        return {"run": run_view(run, await directory())}

    # ----- change sets -----

    @app.get("/api/change-sets/{cs_id}")
    async def get_change_set(cs_id: str) -> dict[str, Any]:
        changes = context().changes
        cs = changes.get(cs_id)
        drift = await changes.drift(cs) if cs["status"] == "pending_approval" else []
        return {"change_set": change_set_view(cs, await directory()),
                "drift": [i.to_dict() for i in drift]}

    @app.post("/api/change-sets/{cs_id}/approve")
    async def approve(cs_id: str, body: Approval,
                      user: dict[str, Any] = Depends(acting_as)) -> dict[str, Any]:
        changes = context().changes
        cs = await changes.approve(cs_id, approver_id=user["id"], plan_hash=body.plan_hash,
                                   comment=body.comment)
        # Approval is the trigger. Execution is deterministic code, not a model.
        spawn(changes.apply(cs_id))
        return {"change_set": change_set_view(cs, await directory())}

    @app.post("/api/change-sets/{cs_id}/reject")
    async def reject(cs_id: str, body: Rejection,
                     user: dict[str, Any] = Depends(acting_as)) -> dict[str, Any]:
        if body.revise and not body.comment.strip():
            raise HTTPException(400, "Say what should change so the agent can revise the plan.")
        cs = context().changes.reject(cs_id, approver_id=user["id"], comment=body.comment)
        if body.revise and cs["run_id"]:
            runs().request_revision(cs["run_id"], change_set_id=cs_id, approver_id=user["id"],
                                    approver_name=user["name"], feedback=body.comment)
            runs().spawn(cs["run_id"])
        return {"change_set": change_set_view(cs, await directory())}

    @app.post("/api/change-sets/{cs_id}/resume")
    async def resume(cs_id: str, user: dict[str, Any] = Depends(acting_as)) -> dict[str, Any]:
        require_approver(user)
        changes = context().changes
        cs = changes.get(cs_id)
        if cs["status"] != "partially_applied":
            raise ChangeError(f"{cs_id} is {cs['status']}; only a partially applied change set "
                              "can be resumed.")
        context().store.audit(f"human:{user['id']}", "changeset.resume_requested", {},
                              run_id=cs["run_id"], change_set_id=cs_id)
        spawn(changes.apply(cs_id))
        return {"change_set": change_set_view(cs, await directory())}

    @app.post("/api/change-sets/{cs_id}/rollback")
    async def rollback(cs_id: str, body: Comment,
                       user: dict[str, Any] = Depends(acting_as)) -> dict[str, Any]:
        cs = await context().changes.rollback(cs_id, actor_id=user["id"], comment=body.comment)
        return {"change_set": change_set_view(cs, await directory())}

    # ----- audit -----

    @app.get("/api/audit")
    async def audit(after: int = 0, limit: int = 200, run_id: str | None = None,
                    change_set_id: str | None = None) -> dict[str, Any]:
        entries = context().store.audit_entries(after=after, limit=max(1, min(limit, 1000)),
                                                run_id=run_id, change_set_id=change_set_id,
                                                newest_first=True)
        return {"entries": entries}

    @app.get("/api/audit/verify")
    async def verify_audit() -> dict[str, Any]:
        return context().store.verify_audit()

    # ----- demo controls (the simulator's control plane, not a product feature) -----

    @app.get("/api/chaos")
    async def get_chaos() -> dict[str, Any]:
        return asdict(context().vendor.chaos())

    @app.put("/api/chaos")
    async def set_chaos(body: ChaosSettings) -> dict[str, Any]:
        context().vendor.set_chaos(Chaos(**body.model_dump()))
        context().store.audit("system:demo", "sim.chaos_changed", body.model_dump())
        return asdict(context().vendor.chaos())

    @app.post("/api/reset")
    async def reset() -> dict[str, Any]:
        context().reset()
        return {"ok": True}

    app.mount("/", ConsoleFiles(directory=STATIC_DIR, html=True), name="static")
    return app
