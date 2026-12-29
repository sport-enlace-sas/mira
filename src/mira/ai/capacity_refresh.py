"""Maintain session limit snapshots even when the AI dashboard is closed."""

import asyncio
import logging

from mira.ai.account_routing import SESSION_MARGIN_SECONDS
from mira.ai.session_usage import CACHE_SECONDS
from mira.ai.session_usage import _provider_snapshot as provider_snapshot
from mira.ai.store import AIStore

logger = logging.getLogger(__name__)


_POLL_SECONDS = 60


def _codex_refresh_window(store, providers):
    # Adaptive routing may borrow another Codex account. Allow for the
    # longest assigned Codex node plus one cached snapshot and poll interval.
    timeouts = [
        node.get("timeout", 120)
        for flow_id in set(store.assignments().values())
        if flow_id
        for node in store.flow(flow_id)["nodes"]
        if providers.get(node["connection_id"]) == "codex-cli"
    ]
    return max(timeouts, default=120) + SESSION_MARGIN_SECONDS + CACHE_SECONDS + _POLL_SECONDS


async def refresh_session_limits(store: AIStore) -> None:
    """Refresh one native account at a time, sharing the dashboard cache and leases."""
    connections = await asyncio.to_thread(store.connections)
    providers = {
        c["id"]: c["provider"]
        for c in connections
        if c["enabled"] and c["provider"] in {"codex-cli", "claude-cli"}
    }
    groups = await asyncio.to_thread(store.routing_credentials_for, list(providers))
    renew_before = None
    for connection_id, credentials in groups.items():
        for credential in credentials:
            if credential["auth_mode"] != "session" or credential.get("paused"):
                continue
            try:
                provider = providers[connection_id]
                if (
                    provider == "codex-cli"
                    and credential.get("renewable")
                    and credential.get("expires_at")
                ):
                    if renew_before is None:
                        renew_before = await asyncio.to_thread(
                            _codex_refresh_window, store, providers
                        )
                    await provider_snapshot(store, provider, credential, renew_before=renew_before)
                else:
                    await provider_snapshot(store, provider, credential)
            except Exception as error:
                # A removed credential or a failed provider cannot starve the next account.
                logger.warning("Session limits refresh skipped: %s", type(error).__name__)


async def maintain_session_limits(store: AIStore) -> None:
    while True:
        try:
            await refresh_session_limits(store)
        except Exception as error:
            logger.warning("Session limits refresh failed: %s", type(error).__name__)
        await asyncio.sleep(_POLL_SECONDS)
