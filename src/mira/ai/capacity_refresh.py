"""Maintain session limit snapshots even when the AI dashboard is closed."""

import asyncio
import logging

from mira.ai.session_usage import _provider_snapshot as provider_snapshot
from mira.ai.store import AIStore

logger = logging.getLogger(__name__)


async def refresh_session_limits(store: AIStore) -> None:
    """Refresh one native account at a time, sharing the dashboard cache and leases."""
    connections = await asyncio.to_thread(store.connections)
    ids = [c["id"] for c in connections if c["enabled"] and c["provider"] == "codex-cli"]
    groups = await asyncio.to_thread(store.routing_credentials_for, ids)
    for credentials in groups.values():
        for credential in credentials:
            if credential["auth_mode"] != "session":
                continue
            try:
                await provider_snapshot(store, "codex-cli", credential)
            except Exception as error:
                # A removed credential or a failed provider cannot starve the next account.
                logger.warning("Session limits refresh skipped: %s", type(error).__name__)


async def maintain_session_limits(store: AIStore) -> None:
    while True:
        try:
            await refresh_session_limits(store)
        except Exception as error:
            logger.warning("Session limits refresh failed: %s", type(error).__name__)
        await asyncio.sleep(60)
