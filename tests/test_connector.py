"""The connector against the simulated vendor: auth, retries, idempotency, typed errors."""

from __future__ import annotations

import httpx
import pytest

from seatops.connector import (
    Conflict,
    Forbidden,
    NotFound,
    PreconditionFailed,
    Rejected,
    RetryPolicy,
    SpaceCloudClient,
    Unavailable,
)
from seatops.vendor import Chaos, SpaceCloud, create_app, seed_world


class Rig:
    """A vendor and a connector with controllable clocks and a recording sleep."""

    def __init__(self, tmp_path, *, client_id="seatops-connector", secret="demo-secret",
                 scope="seats:read seats:write", **vendor_options):
        self.vendor_now = self.client_now = 1_000.0
        self.mono = 0.0
        self.vendor = SpaceCloud(tmp_path / "vendor.db", clock=lambda: self.vendor_now,
                                 monotonic=lambda: self.mono, **vendor_options)
        seed_world(self.vendor)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.vendor)),
                                      base_url="http://spacecloud.test")
        self.sleeps: list[float] = []
        self.events: list[dict] = []
        self.tokens_issued = 0
        issue = self.vendor.issue_token

        def counting(*args):
            self.tokens_issued += 1
            return issue(*args)

        self.vendor.issue_token = counting  # type: ignore[method-assign]
        self.client = SpaceCloudClient(
            self.http, client_id=client_id, client_secret=secret, scope=scope,
            retry=RetryPolicy(max_attempts=4, base_delay=0.1, max_delay=1.0, jitter=0.0),
            sleep=self._sleep, on_event=self.events.append, clock=lambda: self.client_now)

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 3))
        self.mono += seconds  # time passes for the vendor's rate limiter too

    def move(self, seat="F3-B-04", version=1, key="k1"):
        return self.client.set_employee_seat("E1002", seat, if_match=version, idempotency_key=key)


@pytest.fixture
async def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    await r.http.aclose()


# ----- auth ------------------------------------------------------------------


async def test_token_is_cached_and_refreshed_shortly_before_it_expires(tmp_path):
    rig = Rig(tmp_path, token_ttl=100)
    await rig.client.get_employee("E1002")
    await rig.client.get_employee("E1002")
    assert rig.tokens_issued == 1

    rig.client_now += 95  # inside the 10% safety margin before expiry
    await rig.client.get_employee("E1002")
    assert rig.tokens_issued == 2
    await rig.http.aclose()


async def test_a_rejected_token_is_refreshed_once_and_the_request_resent(tmp_path):
    rig = Rig(tmp_path, token_ttl=100)
    await rig.client.get_employee("E1002")
    rig.vendor_now += 500  # the vendor now considers the token expired; the client does not know

    employee = await rig.client.get_employee("E1002")

    assert employee["id"] == "E1002"
    assert rig.tokens_issued == 2
    assert [e.get("note") for e in rig.events if e["status"] == 401] == ["token_refreshed"]
    assert rig.sleeps == []  # a refresh is not a backoff
    await rig.http.aclose()


async def test_wrong_client_secret_is_forbidden(tmp_path):
    rig = Rig(tmp_path, secret="not-the-secret")
    with pytest.raises(Forbidden):
        await rig.client.get_employee("E1002")
    await rig.http.aclose()


async def test_a_read_only_client_cannot_write(tmp_path):
    rig = Rig(tmp_path, client_id="seatops-reporting", secret="demo-secret-ro", scope="seats:read")
    assert (await rig.client.get_employee("E1002"))["seat_id"] == "F1-A-02"
    with pytest.raises(Forbidden) as refusal:
        await rig.move()
    assert refusal.value.code == "insufficient_scope"
    assert rig.vendor.write_log() == []
    await rig.http.aclose()


# ----- retries ---------------------------------------------------------------


async def test_transient_errors_are_retried_with_exponential_backoff(rig):
    rig.vendor.script_write_faults("503", "503")

    write = await rig.move()

    assert (write.seat_id, write.version, write.replayed) == ("F3-B-04", 2, False)
    assert rig.sleeps == [0.1, 0.2]
    assert [(e["attempt"], e["status"]) for e in rig.events if e["method"] == "PUT"] == [
        (1, 503), (2, 503), (3, 200)]


async def test_rate_limit_waits_exactly_as_long_as_the_vendor_asks(tmp_path):
    rig = Rig(tmp_path, rate_capacity=2, rate_refill_per_sec=1)
    for _ in range(3):  # the third request finds the bucket empty
        await rig.client.get_employee("E1002")

    assert rig.sleeps == [1.0]  # Retry-After-Ms, not the 0.1s backoff
    limited = [e for e in rig.events if e["status"] == 429]
    assert len(limited) == 1 and limited[0]["retry_in_ms"] == 1000
    await rig.http.aclose()


async def test_a_write_without_an_idempotency_key_is_never_sent_twice(rig):
    rig.vendor.set_chaos(Chaos(error_rate=1.0))  # every request fails before it is processed

    with pytest.raises(Unavailable):
        await rig.client._request("PUT", "/v1/employees/E1002/seat", json={"seat_id": "F3-B-04"},
                                  if_match=1)
    assert rig.sleeps == [] and len(rig.events) == 1

    with pytest.raises(Unavailable):  # a read under the same conditions uses every attempt
        await rig.client.get_employee("E1002")
    assert len(rig.sleeps) == 3


async def test_giving_up_reports_the_outcome_as_unknown(rig):
    rig.vendor.set_chaos(Chaos(writes_until_outage=0))

    with pytest.raises(Unavailable) as failure:
        await rig.move()

    assert failure.value.retryable and failure.value.status == 503
    assert "4 attempt(s)" in str(failure.value)
    assert rig.vendor.write_log() == []


# ----- idempotency -----------------------------------------------------------


async def test_a_lost_response_is_replayed_instead_of_written_twice(rig):
    rig.vendor.script_write_faults("lost")  # the write commits; the response is a 504

    write = await rig.move()

    assert write.replayed and write.version == 2 and write.previous_seat_id == "F1-A-02"
    assert len(rig.vendor.write_log()) == 1
    assert rig.vendor.snapshot()["E1002"] == "F3-B-04"


async def test_repeating_a_finished_write_returns_the_original_result(rig):
    first = await rig.move()
    again = await rig.move()  # same key, same request, stale If-Match and all

    assert (again.version, again.replayed) == (first.version, True)
    assert len(rig.vendor.write_log()) == 1


async def test_an_idempotency_key_cannot_be_reused_for_a_different_request(rig):
    await rig.move(seat="F3-B-04", key="k1")
    with pytest.raises(Rejected) as refusal:
        await rig.move(seat="F3-B-05", version=2, key="k1")
    assert refusal.value.code == "idempotency_key_reused"


# ----- typed errors ----------------------------------------------------------


async def test_vendor_refusals_are_typed_and_not_retried(rig):
    with pytest.raises(NotFound):
        await rig.client.get_employee("E9999")
    with pytest.raises(NotFound):
        await rig.move(seat="F9-Z-99")

    with pytest.raises(Conflict) as taken:
        await rig.move(seat="F1-A-01")  # Priya Patel sits there
    assert taken.value.code == "seat_occupied" and taken.value.details["occupant_id"] == "E1001"

    with pytest.raises(PreconditionFailed) as stale:
        await rig.move(version=7)
    assert stale.value.details == {"current_version": 1, "current_seat_id": "F1-A-02"}

    assert rig.sleeps == [] and rig.vendor.write_log() == []
    assert not any(error.retryable for error in (taken.value, stale.value))
