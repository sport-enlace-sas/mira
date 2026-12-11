from unittest.mock import AsyncMock, Mock, call

import pytest


@pytest.mark.parametrize("first_error", [None, ValueError("session was removed")])
async def test_automatic_limits_include_secondary_sessions_without_an_open_dashboard(
    monkeypatch, first_error
):
    from mira.ai import capacity_refresh

    store = Mock()
    store.connections.return_value = [
        {"id": "disabled", "provider": "codex-cli", "enabled": False},
        {"id": "claude", "provider": "claude-cli", "enabled": True},
        {"id": "working", "provider": "codex-cli", "enabled": True},
    ]
    primary = {"id": "primary", "auth_mode": "session"}
    secondary = {"id": "secondary", "auth_mode": "session"}
    store.routing_credentials.return_value = [
        primary,
        {"id": "commercial", "auth_mode": "api_key"},
        secondary,
    ]
    read = AsyncMock(side_effect=[first_error or {}, {}])
    monkeypatch.setattr(capacity_refresh, "provider_snapshot", read)
    await capacity_refresh.refresh_session_limits(store)

    store.routing_credentials.assert_called_once_with("working")
    assert read.await_args_list == [
        call(store, "codex-cli", primary),
        call(store, "codex-cli", secondary),
    ]
