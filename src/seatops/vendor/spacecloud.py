"""SpaceCloud: an in-process stand-in for a third-party space-management SaaS.

It exists so the connector has something realistic to integrate with. It
behaves like a real vendor API in the ways that matter for integration code:

* OAuth2 client-credentials tokens that expire and carry scopes
* per-client rate limiting (429 + Retry-After)
* optimistic concurrency on writes (If-Match -> 412)
* idempotency keys on writes (safe retries, replay detection)
* fault injection: transient 503s, committed-but-lost responses, hard outages

State lives in its own SQLite file. Nothing outside this package reads that
file in production code paths; everything goes through the HTTP API, which the
connector reaches in-process over ASGI. Tests and evals use `snapshot()` to
read ground truth.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import random
import sqlite3
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

SCHEMA = """
CREATE TABLE IF NOT EXISTS floors (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, level INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS zones (
    id TEXT PRIMARY KEY, floor_id TEXT NOT NULL REFERENCES floors(id),
    name TEXT NOT NULL, restricted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS seats (
    id TEXT PRIMARY KEY, zone_id TEXT NOT NULL REFERENCES zones(id),
    floor_id TEXT NOT NULL REFERENCES floors(id),
    is_window INTEGER NOT NULL DEFAULT 0, is_accessible INTEGER NOT NULL DEFAULT 0,
    is_standing INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS employees (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL, team TEXT NOT NULL,
    title TEXT NOT NULL, manager_id TEXT,
    has_lab_clearance INTEGER NOT NULL DEFAULT 0,
    needs_accessible_seat INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS assignments (
    employee_id TEXT PRIMARY KEY REFERENCES employees(id),
    seat_id TEXT UNIQUE REFERENCES seats(id),
    version INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL, updated_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY, client_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    body TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS write_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, client_id TEXT NOT NULL,
    employee_id TEXT NOT NULL, from_seat TEXT, to_seat TEXT,
    version INTEGER NOT NULL, idempotency_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sim_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# OAuth clients known to the vendor. Demo values for an in-process fake.
CLIENTS: dict[str, dict[str, Any]] = {
    "seatops-connector": {"secret": "demo-secret", "scopes": {"seats:read", "seats:write"}},
    "seatops-reporting": {"secret": "demo-secret-ro", "scopes": {"seats:read"}},
}


class ApiError(Exception):
    """An HTTP error response from the simulated API."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
        **details: Any,
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.headers, self.details = headers or {}, details


@dataclass
class Chaos:
    """Fault-injection settings, shared by every process that opens the DB."""

    error_rate: float = 0.0  # P(503 before a request is processed)
    lost_response_rate: float = 0.0  # P(a committed write is answered with 504)
    writes_until_outage: int | None = None  # after N more writes, writes fail with 503
    latency_ms: int = 0


class _TokenBucket:
    def __init__(self, capacity: float, refill_per_sec: float, now: float) -> None:
        self.capacity, self.refill, self.tokens, self.stamp = capacity, refill_per_sec, capacity, now

    def take(self, now: float) -> float:
        """Take one token. Returns 0 on success, else seconds until one is free."""
        self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.refill)
        self.stamp = now
        if self.tokens >= 1:
            self.tokens -= 1
            return 0.0
        return (1 - self.tokens) / self.refill


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SpaceCloud:
    """State and behaviour of the simulated vendor. `create_app` exposes it over HTTP."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        token_ttl: float = 300.0,
        rate_capacity: float = 60,
        rate_refill_per_sec: float = 30.0,
        seed: int | None = None,
        clock=time.time,
        monotonic=time.monotonic,
    ) -> None:
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        self.token_ttl = token_ttl
        self.rate_capacity, self.rate_refill = rate_capacity, rate_refill_per_sec
        self._clock, self._monotonic = clock, monotonic
        self._rng = random.Random(seed)
        self._signing_key = b"spacecloud-sim-signing-key"
        self._buckets: dict[str, _TokenBucket] = {}
        self._scripted_write_faults: deque[str] = deque()

    # ----- simulator control plane (not part of the vendor's public API) -----

    def chaos(self) -> Chaos:
        row = self.db.execute("SELECT value FROM sim_config WHERE key='chaos'").fetchone()
        return Chaos(**json.loads(row["value"])) if row else Chaos()

    def set_chaos(self, chaos: Chaos) -> None:
        self.db.execute(
            "INSERT INTO sim_config(key, value) VALUES('chaos', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(asdict(chaos)),),
        )

    def script_write_faults(self, *faults: str) -> None:
        """Queue faults for upcoming writes, in order: '503', 'lost' or 'ok'."""
        self._scripted_write_faults.extend(faults)

    def reset_rate_limits(self) -> None:
        self._buckets.clear()

    _EDITABLE = {"seat": ("seats", {"notes"}),
                 "employee": ("employees", {"title", "has_lab_clearance", "needs_accessible_seat"})}

    def edit_record(self, kind: str, record_id: str, **fields: Any) -> None:
        """Another system edits a record: a seat's note, or an employee's title or flags.

        This is how the evals put text into the fields an agent reads, and change
        the flags policy depends on. Who sits where only changes through `set_seat`.
        """
        table, editable = self._EDITABLE[kind]
        if not fields or set(fields) - editable:
            raise ValueError(f"A {kind} edit may set {sorted(editable)}, got {sorted(fields)}")
        columns = ", ".join(f"{name} = ?" for name in fields)
        values = [int(v) if isinstance(v, bool) else v for v in fields.values()]
        if self.db.execute(f"UPDATE {table} SET {columns} WHERE id = ?",
                           (*values, record_id)).rowcount != 1:
            raise ValueError(f"No {kind} {record_id}")

    def snapshot(self) -> dict[str, str | None]:
        """Ground truth: employee id -> seat id (or None)."""
        rows = self.db.execute("SELECT employee_id, seat_id FROM assignments ORDER BY employee_id")
        return {r["employee_id"]: r["seat_id"] for r in rows}

    def write_log(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM write_log ORDER BY id")]

    def is_empty(self) -> bool:
        return self.db.execute("SELECT COUNT(*) AS n FROM employees").fetchone()["n"] == 0

    def wipe(self) -> None:
        for table in ("write_log", "idempotency", "assignments", "employees", "seats", "zones",
                      "floors", "sim_config"):
            self.db.execute(f"DELETE FROM {table}")
        self.db.execute("DELETE FROM sqlite_sequence WHERE name='write_log'")
        self._buckets.clear()
        self._scripted_write_faults.clear()

    def close(self) -> None:
        self.db.close()

    # ----- OAuth -----

    def issue_token(self, client_id: str, client_secret: str, scope: str) -> dict[str, Any]:
        client = CLIENTS.get(client_id)
        if not client or not hmac.compare_digest(client["secret"], client_secret):
            raise ApiError(401, "invalid_client", "Unknown client or wrong secret")
        requested = set(scope.split()) if scope else set(client["scopes"])
        if not requested <= client["scopes"]:
            raise ApiError(400, "invalid_scope", "Client may not request these scopes")
        payload = {"sub": client_id, "scp": sorted(requested), "exp": self._clock() + self.token_ttl}
        body = _b64(json.dumps(payload, separators=(",", ":")).encode())
        return {
            "access_token": f"{body}.{self._sign(body)}",
            "token_type": "bearer",
            "expires_in": self.token_ttl,
            "scope": " ".join(sorted(requested)),
        }

    def _sign(self, body: str) -> str:
        return hmac.new(self._signing_key, body.encode(), hashlib.sha256).hexdigest()

    def _authenticate(self, request: Request, scope: str) -> str:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            raise ApiError(401, "invalid_token", "Missing bearer token")
        body, _, sig = header[7:].partition(".")
        if not sig or not hmac.compare_digest(self._sign(body), sig):
            raise ApiError(401, "invalid_token", "Token signature is invalid")
        payload = json.loads(_unb64(body))
        if payload["exp"] <= self._clock():
            raise ApiError(401, "token_expired", "Access token has expired")
        if scope not in payload["scp"]:
            raise ApiError(403, "insufficient_scope", f"Token lacks scope {scope}")
        return payload["sub"]

    # ----- request pipeline -----

    async def enter(self, request: Request, scope: str) -> str:
        """Latency, auth, rate limit and transient faults, in that order."""
        chaos = self.chaos()
        if chaos.latency_ms:
            await asyncio.sleep(chaos.latency_ms / 1000)
        client_id = self._authenticate(request, scope)
        bucket = self._buckets.get(client_id)
        if bucket is None:
            bucket = self._buckets[client_id] = _TokenBucket(
                self.rate_capacity, self.rate_refill, self._monotonic()
            )
        wait = bucket.take(self._monotonic())
        if wait > 0:
            raise ApiError(
                429,
                "rate_limited",
                "Too many requests",
                headers={"Retry-After": str(math.ceil(wait)), "Retry-After-Ms": str(math.ceil(wait * 1000))},
            )
        if chaos.error_rate and self._rng.random() < chaos.error_rate:
            raise ApiError(503, "unavailable", "Transient upstream error")
        return client_id

    # ----- reads -----

    _SEAT_SQL = """
        SELECT s.*, z.restricted, a.employee_id AS occ_id, e.name AS occ_name, e.team AS occ_team
        FROM seats s JOIN zones z ON z.id = s.zone_id
        LEFT JOIN assignments a ON a.seat_id = s.id
        LEFT JOIN employees e ON e.id = a.employee_id
    """
    _EMP_SQL = """
        SELECT e.*, a.seat_id, a.version, s.zone_id, s.floor_id
        FROM employees e JOIN assignments a ON a.employee_id = e.id
        LEFT JOIN seats s ON s.id = a.seat_id
    """

    @staticmethod
    def _seat_json(r: sqlite3.Row) -> dict[str, Any]:
        occupant = None
        if r["occ_id"]:
            occupant = {"employee_id": r["occ_id"], "name": r["occ_name"], "team": r["occ_team"]}
        return {
            "id": r["id"], "floor_id": r["floor_id"], "zone_id": r["zone_id"],
            "window": bool(r["is_window"]), "accessible": bool(r["is_accessible"]),
            "standing": bool(r["is_standing"]), "restricted": bool(r["restricted"]),
            "notes": r["notes"], "occupant": occupant,
        }

    @staticmethod
    def _employee_json(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"], "name": r["name"], "email": r["email"], "team": r["team"],
            "title": r["title"], "manager_id": r["manager_id"],
            "has_lab_clearance": bool(r["has_lab_clearance"]),
            "needs_accessible_seat": bool(r["needs_accessible_seat"]),
            "seat_id": r["seat_id"], "zone_id": r["zone_id"], "floor_id": r["floor_id"],
            "seat_version": r["version"],
        }

    def floors(self) -> list[dict[str, Any]]:
        counts = {
            r["zone_id"]: (r["total"], r["taken"])
            for r in self.db.execute(
                "SELECT s.zone_id, COUNT(*) AS total, COUNT(a.employee_id) AS taken "
                "FROM seats s LEFT JOIN assignments a ON a.seat_id = s.id GROUP BY s.zone_id"
            )
        }
        out = []
        for f in self.db.execute("SELECT * FROM floors ORDER BY level"):
            zones = []
            for z in self.db.execute("SELECT * FROM zones WHERE floor_id=? ORDER BY id", (f["id"],)):
                total, taken = counts.get(z["id"], (0, 0))
                zones.append({
                    "id": z["id"], "name": z["name"], "restricted": bool(z["restricted"]),
                    "seats_total": total, "seats_available": total - taken,
                })
            out.append({
                "id": f["id"], "name": f["name"], "level": f["level"], "zones": zones,
                "seats_total": sum(z["seats_total"] for z in zones),
                "seats_available": sum(z["seats_available"] for z in zones),
            })
        return out

    def seats(self, *, floor_id=None, zone_id=None, available=None, window=None,
              accessible=None, standing=None, limit=50) -> dict[str, Any]:
        where, args = [], []
        for column, value in (("s.floor_id", floor_id), ("s.zone_id", zone_id)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)
        for column, value in (("s.is_window", window), ("s.is_accessible", accessible),
                              ("s.is_standing", standing)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(int(value))
        if available is not None:
            where.append("a.employee_id IS NULL" if available else "a.employee_id IS NOT NULL")
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        rows = self.db.execute(self._SEAT_SQL + clause + " ORDER BY s.id", args).fetchall()
        limit = max(1, min(int(limit), 200))
        return {"items": [self._seat_json(r) for r in rows[:limit]], "total": len(rows)}

    def seat(self, seat_id: str) -> dict[str, Any]:
        row = self.db.execute(self._SEAT_SQL + " WHERE s.id = ?", (seat_id,)).fetchone()
        if not row:
            raise ApiError(404, "seat_not_found", f"No seat {seat_id}")
        return self._seat_json(row)

    def employees(self, *, q=None, team=None, limit=50) -> dict[str, Any]:
        where, args = [], []
        if q:
            where.append("(e.name LIKE ? OR e.email LIKE ? OR e.id = ?)")
            args += [f"%{q}%", f"%{q}%", q.upper()]
        if team:
            where.append("e.team = ? COLLATE NOCASE")
            args.append(team)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        rows = self.db.execute(self._EMP_SQL + clause + " ORDER BY e.id", args).fetchall()
        limit = max(1, min(int(limit), 200))
        return {"items": [self._employee_json(r) for r in rows[:limit]], "total": len(rows)}

    def employee(self, employee_id: str) -> dict[str, Any]:
        row = self.db.execute(self._EMP_SQL + " WHERE e.id = ?", (employee_id,)).fetchone()
        if not row:
            raise ApiError(404, "employee_not_found", f"No employee {employee_id}")
        return self._employee_json(row)

    def teams(self) -> list[dict[str, Any]]:
        teams: dict[str, dict[str, Any]] = {}
        rows = self.db.execute(
            "SELECT e.team, s.zone_id FROM employees e JOIN assignments a ON a.employee_id = e.id "
            "LEFT JOIN seats s ON s.id = a.seat_id ORDER BY e.team"
        )
        for r in rows:
            team = teams.setdefault(r["team"], {"team": r["team"], "headcount": 0, "zones": {}})
            team["headcount"] += 1
            zone = r["zone_id"] or "unassigned"
            team["zones"][zone] = team["zones"].get(zone, 0) + 1
        return list(teams.values())

    # ----- the one write -----

    def set_seat(self, client_id: str, employee_id: str, seat_id: str | None, *,
                 if_match: str | None, idempotency_key: str | None) -> tuple[dict[str, Any], bool]:
        """Assign or clear an employee's seat. Returns (body, replayed)."""
        if not idempotency_key:
            raise ApiError(400, "idempotency_key_required", "Writes need an Idempotency-Key header")
        if if_match is None:
            raise ApiError(428, "precondition_required", "Writes need an If-Match header")
        fault = self._scripted_write_faults.popleft() if self._scripted_write_faults else "ok"
        chaos = self.chaos()
        if fault == "503" or chaos.writes_until_outage == 0:
            raise ApiError(503, "unavailable", "Service unavailable")

        fingerprint = hashlib.sha256(
            json.dumps([client_id, employee_id, seat_id], separators=(",", ":")).encode()
        ).hexdigest()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            seen = self.db.execute(
                "SELECT * FROM idempotency WHERE key = ?", (idempotency_key,)
            ).fetchone()
            if seen:
                self.db.execute("ROLLBACK")
                if seen["fingerprint"] != fingerprint:
                    raise ApiError(422, "idempotency_key_reused",
                                   "This Idempotency-Key was used for a different request")
                return json.loads(seen["body"]), True

            current = self.db.execute(
                "SELECT * FROM assignments WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            if not current:
                raise ApiError(404, "employee_not_found", f"No employee {employee_id}")
            if if_match.strip('"') != str(current["version"]):
                raise ApiError(412, "version_mismatch",
                               "The assignment changed since it was read",
                               current_version=current["version"],
                               current_seat_id=current["seat_id"])
            if seat_id is not None:
                if not self.db.execute("SELECT 1 FROM seats WHERE id = ?", (seat_id,)).fetchone():
                    raise ApiError(404, "seat_not_found", f"No seat {seat_id}")
                holder = self.db.execute(
                    "SELECT employee_id FROM assignments WHERE seat_id = ?", (seat_id,)
                ).fetchone()
                if holder and holder["employee_id"] != employee_id:
                    raise ApiError(409, "seat_occupied", f"Seat {seat_id} is occupied",
                                   occupant_id=holder["employee_id"])

            version = current["version"] + 1
            now = self._clock()
            self.db.execute(
                "UPDATE assignments SET seat_id=?, version=?, updated_at=?, updated_by=? "
                "WHERE employee_id=?",
                (seat_id, version, now, client_id, employee_id),
            )
            self.db.execute(
                "INSERT INTO write_log(ts, client_id, employee_id, from_seat, to_seat, version, "
                "idempotency_key) VALUES(?,?,?,?,?,?,?)",
                (now, client_id, employee_id, current["seat_id"], seat_id, version, idempotency_key),
            )
            body = {"employee_id": employee_id, "seat_id": seat_id, "version": version,
                    "previous_seat_id": current["seat_id"]}
            # Only successful writes are remembered, so a later retry of a
            # rejected request is re-evaluated against current state.
            self.db.execute(
                "INSERT INTO idempotency(key, client_id, fingerprint, body, created_at) "
                "VALUES(?,?,?,?,?)",
                (idempotency_key, client_id, fingerprint, json.dumps(body), now),
            )
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

        if chaos.writes_until_outage:
            chaos.writes_until_outage -= 1
            self.set_chaos(chaos)
        if fault == "lost" or (chaos.lost_response_rate and self._rng.random() < chaos.lost_response_rate):
            # The write is committed; only the response is lost.
            raise ApiError(504, "gateway_timeout", "Upstream timed out")
        return body, False


def create_app(sc: SpaceCloud) -> FastAPI:
    """HTTP surface of the simulated vendor."""
    app = FastAPI(title="SpaceCloud (simulated vendor API)", docs_url=None, redoc_url=None,
                  openapi_url=None)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        body = {"error": {"code": exc.code, "message": exc.message, **exc.details}}
        return JSONResponse(body, status_code=exc.status, headers=exc.headers)

    @app.post("/oauth/token")
    async def token(request: Request) -> dict[str, Any]:
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        if form.get("grant_type") != "client_credentials":
            raise ApiError(400, "unsupported_grant_type", "Only client_credentials is supported")
        return sc.issue_token(form.get("client_id", ""), form.get("client_secret", ""),
                              form.get("scope", ""))

    @app.get("/v1/floors")
    async def floors(request: Request) -> dict[str, Any]:
        await sc.enter(request, "seats:read")
        return {"items": sc.floors()}

    @app.get("/v1/seats")
    async def seats(request: Request, floor_id: str | None = None, zone_id: str | None = None,
                    available: bool | None = None, window: bool | None = None,
                    accessible: bool | None = None, standing: bool | None = None,
                    limit: int = 50) -> dict[str, Any]:
        await sc.enter(request, "seats:read")
        return sc.seats(floor_id=floor_id, zone_id=zone_id, available=available, window=window,
                        accessible=accessible, standing=standing, limit=limit)

    @app.get("/v1/seats/{seat_id}")
    async def seat(request: Request, seat_id: str) -> dict[str, Any]:
        await sc.enter(request, "seats:read")
        return sc.seat(seat_id)

    @app.get("/v1/employees")
    async def employees(request: Request, q: str | None = None, team: str | None = None,
                        limit: int = 50) -> dict[str, Any]:
        await sc.enter(request, "seats:read")
        return sc.employees(q=q, team=team, limit=limit)

    @app.get("/v1/employees/{employee_id}")
    async def employee(request: Request, employee_id: str) -> dict[str, Any]:
        await sc.enter(request, "seats:read")
        return sc.employee(employee_id)

    @app.get("/v1/teams")
    async def teams(request: Request) -> dict[str, Any]:
        await sc.enter(request, "seats:read")
        return {"items": sc.teams()}

    @app.put("/v1/employees/{employee_id}/seat")
    async def set_seat(request: Request, employee_id: str) -> JSONResponse:
        client_id = await sc.enter(request, "seats:write")
        payload = await request.json()
        body, replayed = sc.set_seat(
            client_id, employee_id, payload.get("seat_id"),
            if_match=request.headers.get("if-match"),
            idempotency_key=request.headers.get("idempotency-key"),
        )
        headers = {"ETag": f'"{body["version"]}"'}
        if replayed:
            headers["Idempotent-Replayed"] = "true"
        return JSONResponse(body, headers=headers)

    return app
