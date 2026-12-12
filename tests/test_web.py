"""The HTTP API the approval console uses, exercised in-process."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from seatops.web.api import create_app

REQUESTER = {"X-Acting-As": "E1007"}  # Lena Fischer, Design manager
APPROVER = {"X-Acting-As": "E1025"}  # Dana Whitfield
DESIGN_REQUEST = "Please move the Design team to floor 3 and keep everyone in the same zone."


@pytest.fixture
async def api(ctx):
    app = create_app(ctx)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://seatops.test") as client:
            yield client


async def settle(api, run_id: str, *statuses: str) -> dict:
    """Poll like the console does until the run shows one of `statuses`."""
    for _ in range(200):
        body = (await api.get(f"/api/runs/{run_id}")).json()
        if body["run"]["display_status"] in statuses:
            return body
        await asyncio.sleep(0.01)
    raise AssertionError(f"{run_id} never reached {statuses}: {body['run']}")


async def submit(api, text: str, headers=REQUESTER) -> dict:
    created = await api.post("/api/runs", json={"text": text, "model": "offline"}, headers=headers)
    assert created.status_code == 201, created.text
    return await settle(api, created.json()["run"]["id"], "pending_approval", "needs_input", "closed")


async def test_request_to_rollback_through_the_api(api, ctx):
    baseline = ctx.vendor.snapshot()
    body = await submit(api, DESIGN_REQUEST)
    cs = body["change_sets"][0]
    assert cs["status"] == "pending_approval" and len(cs["moves"]) == 5
    assert cs["requester_name"] == "Lena Fischer"
    url = f"/api/change-sets/{cs['id']}"
    decision = {"plan_hash": cs["plan_hash"], "comment": "Looks right."}

    # The three ways an approval is refused, each with its own status and code.
    by_requester = await api.post(f"{url}/approve", json=decision, headers=REQUESTER)
    wrong_plan = await api.post(f"{url}/approve", json={"plan_hash": "0" * 64}, headers=APPROVER)
    anonymous = await api.post(f"{url}/approve", json=decision)
    assert (by_requester.status_code, by_requester.json()["error"]["code"]) == (403, "not_allowed")
    assert (wrong_plan.status_code, wrong_plan.json()["error"]["code"]) == (409, "stale_plan")
    assert anonymous.status_code == 401
    assert ctx.vendor.snapshot() == baseline

    approved = await api.post(f"{url}/approve", json=decision, headers=APPROVER)
    assert approved.status_code == 200
    body = await settle(api, body["run"]["id"], "applied")
    assert [s["status"] for s in body["change_sets"][0]["steps"]] == ["applied"] * 5
    assert ctx.vendor.snapshot() != baseline

    not_for_requesters = await api.post(f"{url}/rollback", json={}, headers=REQUESTER)
    assert not_for_requesters.status_code == 403
    rolled_back = await api.post(f"{url}/rollback", json={"comment": "Wrong floor."}, headers=APPROVER)
    assert rolled_back.json()["change_set"]["status"] == "rolled_back"
    assert ctx.vendor.snapshot() == baseline

    body = (await api.get(f"/api/runs/{body['run']['id']}")).json()
    assert [c["status"] for c in body["change_sets"]] == ["applied", "rolled_back"]  # newest first
    assert body["run"]["display_status"] == "rolled_back"
    assert (await api.get("/api/audit/verify")).json()["ok"] is True
    actions = {e["action"] for e in (await api.get("/api/audit?limit=500")).json()["entries"]}
    assert {"run.created", "mcp.tool_call", "changeset.proposed", "changeset.approved",
            "vendor.request", "changeset.applied", "changeset.rolled_back"} <= actions


async def test_a_question_is_answered_by_the_requester_only(api):
    body = await submit(api, "Move Alex Kim to floor 3.", headers=APPROVER)
    run_id = body["run"]["id"]
    assert body["run"]["status"] == "needs_input" and "E1017" in body["run"]["outcome"]["question"]

    someone_else = await api.post(f"/api/runs/{run_id}/answer", json={"text": "Finance"},
                                  headers=REQUESTER)
    assert someone_else.status_code == 403
    answered = await api.post(f"/api/runs/{run_id}/answer", json={"text": "The one in Finance."},
                              headers=APPROVER)
    assert answered.status_code == 200
    body = await settle(api, run_id, "pending_approval")
    assert [m["employee_id"] for m in body["change_sets"][0]["moves"]] == ["E1017"]


async def test_request_changes_sends_the_run_back_to_the_agent(api):
    body = await submit(api, "Move me to F3-B-04.")
    cs, run_id = body["change_sets"][0], body["run"]["id"]
    url = f"/api/change-sets/{cs['id']}/reject"

    no_feedback = await api.post(url, json={"revise": True}, headers=APPROVER)
    assert no_feedback.status_code == 400
    sent_back = await api.post(url, json={"revise": True, "comment": "Use F3-B-05."},
                               headers=APPROVER)
    assert sent_back.json()["change_set"]["status"] == "rejected"

    body = await settle(api, run_id, "closed", "pending_approval")
    actions = [e["action"] for e in body["events"]]
    assert "run.revision_requested" in actions and actions.count("run.started") == 2
    # The offline stand-in cannot revise; it says so instead of guessing. A real model proposes again.
    assert "cannot revise" in body["run"]["outcome"]["reason"]


async def test_resume_finishes_a_halted_apply(api, ctx):
    body = await submit(api, "Swap Hannah Berg and Tomas Silva.", headers={"X-Acting-As": "E1003"})
    cs, run_id = body["change_sets"][0], body["run"]["id"]
    url = f"/api/change-sets/{cs['id']}"
    assert (await api.post(f"{url}/resume", headers=APPROVER)).status_code == 409  # nothing halted

    outage = await api.put("/api/chaos", json={"writes_until_outage": 2})
    assert outage.json()["writes_until_outage"] == 2
    await api.post(f"{url}/approve", json={"plan_hash": cs["plan_hash"]}, headers=APPROVER)
    body = await settle(api, run_id, "partially_applied")
    assert [s["status"] for s in body["change_sets"][0]["steps"]] == ["applied", "applied", "unknown"]

    await api.put("/api/chaos", json={})
    assert (await api.post(f"{url}/resume", headers=REQUESTER)).status_code == 403
    assert (await api.post(f"{url}/resume", headers=APPROVER)).status_code == 200
    await settle(api, run_id, "applied")
    assert (ctx.vendor.snapshot()["E1005"], ctx.vendor.snapshot()["E1006"]) == ("F1-A-07", "F1-A-06")
    assert len(ctx.vendor.write_log()) == 3


async def test_input_validation_and_the_supporting_endpoints(api, ctx):
    assert (await api.post("/api/runs", json={"text": "Move me."})).status_code == 401
    unknown = await api.post("/api/runs", json={"text": "Move me."}, headers={"X-Acting-As": "E9999"})
    assert unknown.status_code == 401
    assert (await api.post("/api/runs", json={"text": "x"}, headers=REQUESTER)).status_code == 422
    no_key = await api.post("/api/runs", json={"text": "Move me.", "model": "nope"}, headers=REQUESTER)
    assert no_key.status_code == 400
    assert (await api.get("/api/runs/RUN-9999")).status_code == 404
    assert (await api.get("/api/change-sets/CS-9999")).status_code == 404

    meta = (await api.get("/api/meta")).json()
    assert meta["models"][0] == {"id": "offline", "label": "Offline rules (no API key)",
                                 "available": True, "reason": None}
    assert len(meta["users"]) == 30
    assert [u["id"] for u in meta["users"] if "approver" in u["roles"]] == ["E1025", "E1026"]

    floors = (await api.get("/api/space")).json()["floors"]
    assert sum(len(z["seats"]) for f in floors for z in f["zones"]) == 52

    assert (await api.get("/")).status_code == 200
    assert "SeatOps" in (await api.get("/")).text
    script = await api.get("/app.js")
    assert script.status_code == 200 and script.headers["cache-control"] == "no-cache"
    unchanged = await api.get("/app.js", headers={"If-None-Match": script.headers["etag"]})
    assert unchanged.status_code == 304 and unchanged.headers["cache-control"] == "no-cache"

    await submit(api, "Move me to F3-B-04.")
    assert (await api.post("/api/reset")).json() == {"ok": True}
    assert (await api.get("/api/runs")).json()["runs"] == []
    assert ctx.store.roles_of("E1025") == ["approver"]
