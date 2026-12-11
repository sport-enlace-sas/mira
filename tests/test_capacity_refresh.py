from threading import get_ident
from unittest.mock import AsyncMock, Mock, call

import pytest


async def test_worker_reads_account_capacity_off_the_server_event_loop(monkeypatch):
    from mira.ai import runtime
    from mira.config import MiraConfig
    from mira.dashboard import api
    from mira.platforms.server import _consume_review_jobs

    class JobClaimed(Exception):
        pass

    main_thread = get_ident()
    observed = []
    ai = Mock()

    def read_capacity():
        observed.append(get_ident())
        return 1

    ai.review_capacity.side_effect = read_capacity
    db = Mock()
    db.claim_next_review_job.side_effect = JobClaimed
    monkeypatch.setattr(runtime, "current", lambda: ai)
    monkeypatch.setattr(api, "_app_db", db)
    with pytest.raises(JobClaimed):
        await _consume_review_jobs(Mock(), "mira", MiraConfig(), worker=2)
    assert len(observed) == 1 and observed[0] != main_thread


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
        {"id": "another", "provider": "codex-cli", "enabled": True},
    ]
    primary = {"id": "primary", "auth_mode": "session"}
    secondary = {"id": "secondary", "auth_mode": "session"}
    store.routing_credentials_for.return_value = {
        "working": [primary, {"id": "commercial", "auth_mode": "api_key"}],
        "another": [secondary],
    }
    read = AsyncMock(side_effect=[first_error or {}, {}])
    monkeypatch.setattr(capacity_refresh, "provider_snapshot", read)
    await capacity_refresh.refresh_session_limits(store)

    store.routing_credentials_for.assert_called_once_with(["working", "another"])
    assert read.await_args_list == [
        call(store, "codex-cli", primary),
        call(store, "codex-cli", secondary),
    ]


async def test_catalog_discovers_astra_for_secondary_ready_accounts(store_for_catalog, monkeypatch):
    from mira.ai import catalog

    store, connection, primary, secondary, pending = store_for_catalog
    listed = [{"id": "astra", "source": "codex:model/list", "status": "listed"}]
    native = AsyncMock(return_value=listed)
    monkeypatch.setattr(catalog, "codex_models", native)
    await catalog.refresh_due_codex_catalogs(store)

    for account in (primary, secondary):
        assert store.state(f"catalog:{account}", {})["models"] == listed
    assert store.state(f"catalog:{pending}", {}) == {}
    assert store.connection(connection)["active_credential"] == primary
    assert native.await_count == 2


@pytest.fixture
def store_for_catalog(tmp_path):
    from mira.ai.models import ConnectionInput
    from mira.ai.store import AIStore, Vault
    from mira.dashboard.db import AppDatabase

    db = AppDatabase(str(tmp_path / "catalog.db"), admin_password="only-for-this-test")
    store = AIStore(db, tmp_path / "private")
    connection = store.save_connection(
        ConnectionInput(name="Accounts", provider="codex-cli").model_dump(), 1
    )
    vault = Vault(store)
    credentials = []
    for label in ("first", "second", "unverified"):
        auth = {"tokens": {"access_token": f"access-{label}", "refresh_token": f"refresh-{label}"}}
        credential = vault.stage(connection, "session", auth, 1)
        credentials.append(credential)
        if label != "unverified":
            secret, revision = vault.read(credential)
            vault.update(credential, revision, secret, {"status": "ready"})
    vault.activate(connection, credentials[0], 1)
    try:
        yield (store, connection, *credentials)
    finally:
        db._sqlite_conn.close()
