from __future__ import annotations

import pytest

from seatops.app import build_context
from seatops.config import Settings
from seatops.connector import RetryPolicy

# Retries stay enabled in tests; they just wait milliseconds instead of seconds.
FAST_RETRY = RetryPolicy(max_attempts=5, base_delay=0.001, max_delay=0.004)


@pytest.fixture
async def ctx(tmp_path):
    """A complete SeatOps on a fresh copy of the demo world, with rate limiting out of the way."""
    context = build_context(Settings(data_dir=tmp_path), retry=FAST_RETRY,
                            vendor_options={"rate_capacity": 1_000_000, "seed": 1})
    yield context
    await context.aclose()
