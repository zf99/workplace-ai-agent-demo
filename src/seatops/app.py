"""Wiring: builds the object graph every entry point (web, MCP, CLI, evals) shares."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .changes import APPROVER_ROLE, ChangeService
from .config import Settings, get_settings
from .connector import RetryPolicy, SpaceCloudClient
from .store import Store
from .vendor import APPROVER_IDS, SpaceCloud, create_app, seed_world


@dataclass
class AppContext:
    settings: Settings
    vendor: SpaceCloud  # the simulator: control plane and ground truth for tests
    http: httpx.AsyncClient
    client: SpaceCloudClient  # the connector: the only production path to the vendor
    store: Store
    changes: ChangeService

    def reset(self) -> None:
        """Back to the seeded demo world with empty history."""
        seed_world(self.vendor)
        self.store.wipe()
        self.store.set_roles(APPROVER_IDS, APPROVER_ROLE)

    async def aclose(self) -> None:
        await self.http.aclose()
        self.vendor.close()
        self.store.close()


def build_context(
    settings: Settings | None = None,
    *,
    retry: RetryPolicy | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    vendor_options: dict[str, Any] | None = None,
) -> AppContext:
    settings = settings or get_settings()
    vendor = SpaceCloud(settings.vendor_db, **(vendor_options or {}))
    store = Store(settings.app_db)

    # The vendor runs in-process; the connector still speaks real HTTP to it.
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(vendor)),
                             base_url="http://spacecloud.local")

    def record(event: dict[str, Any]) -> None:
        # Every write attempt and every failed or retried call goes on record;
        # successful first-try reads would only add noise.
        if event["method"] != "GET" or event["attempt"] > 1 or (event["status"] or 599) >= 400:
            store.audit("system:connector", "vendor.request", event)

    options: dict[str, Any] = {"on_event": record}
    if retry is not None:
        options["retry"] = retry
    if sleep is not None:
        options["sleep"] = sleep
    client = SpaceCloudClient(http, client_id=settings.vendor_client_id,
                              client_secret=settings.vendor_client_secret, **options)

    ctx = AppContext(settings=settings, vendor=vendor, http=http, client=client, store=store,
                     changes=ChangeService(store, client, settings))
    if vendor.is_empty():
        ctx.reset()
    elif not store.members_of(APPROVER_ROLE):
        # Existing seat data with a new decisions database: someone must be able to approve.
        store.set_roles(APPROVER_IDS, APPROVER_ROLE)
    return ctx
