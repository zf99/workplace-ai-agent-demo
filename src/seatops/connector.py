"""Connector for the SpaceCloud API.

Everything a production SaaS integration has to get right lives here, so that
callers never have to think about it:

* OAuth client-credentials tokens: cached, refreshed before expiry, and
  refreshed once on a 401
* retries with exponential backoff and jitter on 429 / 5xx / transport errors,
  honouring Retry-After
* writes are retried only when they carry an idempotency key
* HTTP failures become typed exceptions, split into "the vendor said no"
  (terminal) and "we could not find out" (retryable later)
* one event per attempt, for the audit log and for metrics
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

RETRYABLE_STATUS = frozenset({429, 502, 503, 504})


class VendorError(Exception):
    """Base class. `retryable` tells callers whether trying again later can help."""

    retryable = False

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None,
                 details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.details = status, code, details or {}


class NotFound(VendorError):
    pass


class Conflict(VendorError):
    """409: the write collides with current state (for example the seat is taken)."""


class PreconditionFailed(VendorError):
    """412: the record changed since we read it."""


class Forbidden(VendorError):
    pass


class Rejected(VendorError):
    """Any other 4xx."""


class Unavailable(VendorError):
    """Retries are exhausted. For a write, the outcome is unknown."""

    retryable = True


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_delay: float = 0.2
    max_delay: float = 3.0
    jitter: float = 0.25

    def delay(self, attempt: int, rng: random.Random) -> float:
        backoff = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        return backoff * (1 + rng.uniform(-self.jitter, self.jitter))


@dataclass(frozen=True)
class SeatWrite:
    employee_id: str
    seat_id: str | None
    version: int
    previous_seat_id: str | None
    replayed: bool


EventHook = Callable[[dict[str, Any]], None]


class SpaceCloudClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        client_id: str,
        client_secret: str,
        scope: str = "seats:read seats:write",
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_event: EventHook | None = None,
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self._http = http
        self._client_id, self._client_secret, self._scope = client_id, client_secret, scope
        self.retry = retry or RetryPolicy()
        self._sleep, self._clock = sleep, clock
        self._rng = rng or random.Random()
        self.on_event = on_event
        self._token: str | None = None
        self._token_deadline = 0.0
        self._token_lock = asyncio.Lock()

    # ----- auth -----

    async def _access_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            if self._token and not force and self._clock() < self._token_deadline:
                return self._token
            response = await self._http.post("/oauth/token", data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "scope": self._scope,
            })
            if response.status_code != 200:
                raise Forbidden("Could not obtain an access token", status=response.status_code,
                                code=_error_of(response).get("code"))
            body = response.json()
            ttl = float(body["expires_in"])
            # Refresh a little early so a token never expires mid-request.
            self._token = body["access_token"]
            self._token_deadline = self._clock() + ttl - min(30.0, ttl * 0.1)
            return self._token

    # ----- core request loop -----

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        if_match: int | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        # A write without an idempotency key must never be sent twice.
        safe_to_retry = method == "GET" or idempotency_key is not None
        attempt, refreshed = 0, False
        while True:
            attempt += 1
            headers = {"Authorization": f"Bearer {await self._access_token()}"}
            if if_match is not None:
                headers["If-Match"] = f'"{if_match}"'
            if idempotency_key:
                headers["Idempotency-Key"] = idempotency_key

            started = time.perf_counter()
            status: int | None = None
            body: dict[str, Any] = {}
            response_headers = httpx.Headers()
            transport_error: str | None = None
            try:
                response = await self._http.request(method, path, params=params, json=json,
                                                    headers=headers)
                status, response_headers = response.status_code, response.headers
                body = response.json() if response.content else {}
            except httpx.TransportError as exc:
                transport_error = f"{type(exc).__name__}: {exc}"
            duration_ms = round((time.perf_counter() - started) * 1000, 1)

            if status == 401 and not refreshed:
                # The token expired or was revoked: refresh once and resend.
                refreshed = True
                attempt -= 1
                self._emit(method, path, status, attempt + 1, duration_ms, idempotency_key,
                           note="token_refreshed")
                await self._access_token(force=True)
                continue

            failed = transport_error is not None or status in RETRYABLE_STATUS
            delay: float | None = None
            if failed and safe_to_retry and attempt < self.retry.max_attempts:
                delay = _retry_after(response_headers)
                if delay is None:
                    delay = self.retry.delay(attempt, self._rng)
            self._emit(method, path, status, attempt, duration_ms, idempotency_key,
                       replayed=response_headers.get("idempotent-replayed") == "true",
                       retry_in_ms=None if delay is None else round(delay * 1000),
                       error=transport_error or (body.get("error", {}).get("code") if failed or
                                                 (status or 0) >= 400 else None))

            if status is not None and status < 400:
                return body, response_headers
            if delay is not None:
                await self._sleep(delay)
                continue
            raise _to_error(status, body, transport_error, attempts=attempt)

    def _emit(self, method: str, path: str, status: int | None, attempt: int, duration_ms: float,
              idempotency_key: str | None, **extra: Any) -> None:
        if self.on_event is None:
            return
        event = {"method": method, "path": path, "status": status, "attempt": attempt,
                 "duration_ms": duration_ms, "idempotency_key": idempotency_key}
        event.update({k: v for k, v in extra.items() if v not in (None, False)})
        self.on_event(event)

    # ----- typed API -----

    async def list_floors(self) -> list[dict[str, Any]]:
        return (await self._request("GET", "/v1/floors"))[0]["items"]

    async def list_seats(self, **filters: Any) -> dict[str, Any]:
        params = {k: v for k, v in filters.items() if v is not None}
        return (await self._request("GET", "/v1/seats", params=params))[0]

    async def get_seat(self, seat_id: str) -> dict[str, Any]:
        return (await self._request("GET", f"/v1/seats/{seat_id}"))[0]

    async def search_employees(self, *, q: str | None = None, team: str | None = None,
                               limit: int = 50) -> dict[str, Any]:
        params = {k: v for k, v in {"q": q, "team": team, "limit": limit}.items() if v is not None}
        return (await self._request("GET", "/v1/employees", params=params))[0]

    async def get_employee(self, employee_id: str) -> dict[str, Any]:
        return (await self._request("GET", f"/v1/employees/{employee_id}"))[0]

    async def list_teams(self) -> list[dict[str, Any]]:
        return (await self._request("GET", "/v1/teams"))[0]["items"]

    async def set_employee_seat(self, employee_id: str, seat_id: str | None, *, if_match: int,
                                idempotency_key: str) -> SeatWrite:
        body, headers = await self._request(
            "PUT", f"/v1/employees/{employee_id}/seat", json={"seat_id": seat_id},
            if_match=if_match, idempotency_key=idempotency_key,
        )
        return SeatWrite(
            employee_id=body["employee_id"], seat_id=body["seat_id"], version=body["version"],
            previous_seat_id=body["previous_seat_id"],
            replayed=headers.get("idempotent-replayed") == "true",
        )


def _error_of(response: httpx.Response) -> dict[str, Any]:
    try:
        return response.json().get("error", {})
    except ValueError:
        return {}


def _retry_after(headers: httpx.Headers) -> float | None:
    """Prefer the millisecond header when a vendor sends one."""
    if (ms := headers.get("retry-after-ms")) is not None:
        return float(ms) / 1000
    if (seconds := headers.get("retry-after")) is not None:
        return float(seconds)
    return None


def _to_error(status: int | None, body: dict[str, Any], transport_error: str | None, *,
              attempts: int) -> VendorError:
    if status is None:
        return Unavailable(f"Vendor unreachable after {attempts} attempt(s): {transport_error}")
    error = body.get("error", {})
    code, message = error.get("code"), error.get("message", f"HTTP {status}")
    details = {k: v for k, v in error.items() if k not in ("code", "message")}
    if status in RETRYABLE_STATUS:
        return Unavailable(f"{message} (HTTP {status}, {attempts} attempt(s))", status=status,
                           code=code, details=details)
    kind = {403: Forbidden, 404: NotFound, 409: Conflict, 412: PreconditionFailed}.get(status, Rejected)
    return kind(message, status=status, code=code, details=details)
