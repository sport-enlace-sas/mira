"""Per-account provider limits and per-credential metering, using local fixtures."""

import base64
import json
import sqlite3
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.ai import session_usage as usage
from mira.ai.models import ConnectionInput
from mira.ai.store import AIStore, Vault


@pytest.fixture
def store(tmp_path):
    db = sqlite3.connect(tmp_path / "app.sqlite")
    yield AIStore(SimpleNamespace(_backend="sqlite", _sqlite_conn=db), tmp_path / "private")
    db.close()


def connection(store, provider):
    return store.save_connection(ConnectionInput(name=provider, provider=provider).model_dump(), 1)


def session(workspace, member, serial):
    claims = {
        "https://api.openai.com/auth": {"chatgpt_account_id": workspace, "chatgpt_user_id": member}
    }
    jwt = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return {
        "tokens": {
            "access_token": f"mock.{jwt}.{serial}",
            "refresh_token": serial,
            "account_id": workspace,
        }
    }


def stage(store, cid, kind, value, status="ready"):
    vault = Vault(store)
    identifier = vault.stage(cid, kind, value, 1)
    secret, revision = vault.read(identifier)
    vault.update(identifier, revision, secret, {"status": status})
    return identifier


@pytest.mark.parametrize("known_reset", [True, False])
async def test_sparse_provider_refresh_retains_a_weekly_reserve_until_new_evidence(
    store, monkeypatch, known_reset
):
    cid = connection(store, "codex-cli")
    sid = stage(store, cid, "session", session("workspace-a", "member-1", "login"))
    now = time.time()
    short = {"scope": "account", "window_minutes": 300, "used_percent": 5, "resets_at": now + 600}
    weekly = {
        "scope": "account",
        "window_minutes": 10080,
        "used_percent": 96,
        "resets_at": now + 3600 if known_reset else None,
    }
    store.set_state(
        f"account-usage:{sid}",
        {
            "status": "ready",
            "checked_at": now - 61,
            "email": None,
            "windows": [{**short, "resets_at": now - 1}, weekly],
        },
    )
    native = AsyncMock(
        return_value={
            "status": "ready",
            "email": None,
            "weekly": None,
            "checked_at": now,
            "windows": [short],
            "stale": False,
        }
    )
    monkeypatch.setattr(usage, "_read_account", native)

    await usage._provider_snapshot(store, "codex-cli", store.credential_metadata(sid))
    assert store.credential_capacity(sid, "sol", now=now + 1, reserve_percent=5)[
        "blocked_until"
    ] == (now + 3600 if known_reset else now - 61 + usage.CACHE_SECONDS)

    native.return_value = {
        **native.return_value,
        "checked_at": now + 400,
        "windows": [short, {**weekly, "used_percent": 20}],
    }
    monkeypatch.setattr(usage.time, "time", lambda: now + 400)
    await usage._provider_snapshot(store, "codex-cli", store.credential_metadata(sid))
    assert (
        store.credential_capacity(sid, "sol", now=now + 401, reserve_percent=5)["blocked_until"]
        is None
    )


def test_routing_projects_only_ready_sessions_and_preserves_imported_billing_mode(store):
    cid = connection(store, "codex-cli")
    original = stage(store, cid, "session", session("workspace-a", "member-1", "first"))
    candidate = stage(store, cid, "session", session("workspace-a", "member-1", "second"))
    other_member = stage(store, cid, "session", session("workspace-a", "member-2", "third"))
    other_org = stage(store, cid, "session", session("workspace-b", "member-1", "fourth"))
    billed = stage(store, cid, "session", {"OPENAI_API_KEY": "synthetic-paid-key"})
    stage(store, cid, "session", session("w", "m", "paused"), status="paused")
    stage(store, cid, "api_key", "unverified", status="pending")
    assert not store.routing_credentials(cid)
    Vault(store).activate(cid, original, 1)
    # Simulate a pre-upgrade credential without a materialized routing record.
    store.execute("DELETE FROM ai_credential_routing WHERE credential_id=?", (billed,))
    by_id = {row["id"]: row for row in store.routing_credentials(cid)}
    assert list(by_id)[0] == original
    assert by_id.keys() == {original, candidate, other_member, other_org, billed}
    a = by_id[original]["account_key"]
    assert a == by_id[candidate]["account_key"]
    assert len({a, by_id[other_member]["account_key"], by_id[other_org]["account_key"]}) == 3
    assert "workspace-a" not in a and "member" not in a
    assert by_id[original]["auth_mode"] == "session"
    assert by_id[billed]["auth_mode"] == store.credential_auth_mode(billed) == "api_key"
    store.save_connection(
        ConnectionInput(name="off", provider="codex-cli", enabled=False).model_dump(), 1, cid
    )
    assert not store.routing_credentials(cid)


async def test_codex_capacity_uses_provider_durations_shared_by_account_and_exact_model(
    store, monkeypatch
):
    cid = connection(store, "codex-cli")
    first = stage(store, cid, "session", session("work", "member", "first"))
    same = stage(store, cid, "session", session("work", "member", "second"))
    other = stage(store, cid, "session", session("work", "teammate", "third"))
    now = time.time()

    @asynccontextmanager
    async def native(*args, **kwargs):
        async def request(method, params):
            if method == "account/read":
                return {"account": {"type": "chatgpt", "email": "verified@example.org"}}
            assert method == "account/rateLimits/read"
            return {
                "accountId": "work",
                "rateLimitsByLimitId": {
                    "codex": {
                        "primary": {
                            "usedPercent": 80,
                            "windowDurationMins": 300,
                            "resetsAt": now + 100,
                        },
                        "secondary": {
                            "usedPercent": 45,
                            "windowDurationMins": 10080,
                            "resetsAt": now + 3000,
                        },
                    },
                    "gpt-test": {
                        "primary": {
                            "usedPercent": 100,
                            "windowDurationMins": 60,
                            "resetsAt": now + 70,
                        }
                    },
                    "unrelated": {"primary": {"usedPercent": False, "windowDurationMins": 60}},
                },
            }

        yield request

    monkeypatch.setattr(usage, "codex_app_server", native)
    result = await usage.session_usage(store, cid, first)
    assert [
        (w["scope"], w["window_minutes"], w["remaining_percent"]) for w in result["windows"]
    ] == [("account", 300, 20), ("account", 10080, 55), ("gpt-test", 60, 0)]
    assert result["weekly"]["remaining_percent"] == 55 and result["stale"] is False
    assert store.credential_capacity(same, "gpt-test")["blocked_until"] == now + 70
    assert store.credential_capacity(same, "other-model")["remaining_percent"] == 20
    assert store.credential_capacity(other, "gpt-test")["remaining_percent"] is None
    assert store.credential_capacity(same, "gpt-test", now=now + 71)["blocked_until"] is None
    assert store.credential_capacity(same, "gpt-test", now=now + 600)["remaining_percent"] is None


async def test_failed_refresh_keeps_last_values_for_display_and_measured_tokens(store, monkeypatch):
    cid = connection(store, "codex-cli")
    cred = stage(store, cid, "session", session("work", "member", "sample"))
    then = time.time() - 900
    store.set_state(
        f"account-usage:{cred}",
        {
            "status": "ready",
            "email": "known@example.org",
            "checked_at": then,
            "weekly": {"remaining_percent": 0, "resets_at": then + 1200},
        },
    )
    store.save_run(
        {
            "id": "real",
            "created_at": time.time() - 1,
            "mode": "real",
            "steps": [
                {
                    "credential_id": cred,
                    "result": "success",
                    "usage": {"prompt_tokens": 40, "completion_tokens": 3},
                }
            ],
        }
    )
    monkeypatch.setattr(
        usage, "_codex_account", AsyncMock(side_effect=OSError("provider unavailable"))
    )
    result = await usage.session_usage(store, cid, cred)
    assert result["email"] == "known@example.org"
    assert result["checked_at"] == then and result["stale"] is True
    assert result["windows"][0]["remaining_percent"] == 0
    assert result["mira_tokens"] == {"input": 40, "output": 3, "attempts": 1, "reported": 1}
    assert store.credential_capacity(cred, "anything")["blocked_until"] is None


def test_claude_short_weekly_and_model_windows_are_validated_separately():
    windows = usage._claude_windows(
        {
            "rate_limits_available": True,
            "rate_limits": {
                "five_hour": {"utilization": 99.9, "resets_at": "2099-12-20T12:00:00+00:00"},
                "seven_day": {"utilization": 50},
                "seven_day_opus": {"utilization": 95},
                "model_scoped": [
                    {
                        "display_name": "Fable",
                        "utilization": 100,
                        "resets_at": "2099-12-22T12:00:00Z",
                    }
                ],
                "seven_day_sonnet": {"utilization": float("inf")},
                "extra_usage": {"is_enabled": False, "utilization": 100},
            },
        }
    )
    assert [(w["scope"], w["window_minutes"], w["used_percent"]) for w in windows] == [
        ("account", 300, 99.9),
        ("account", 10080, 50),
        ("opus", 10080, 95),
        ("Fable", None, 100),
    ]
    assert windows[0]["resets_at"] > time.time()
    assert (
        usage._claude_windows(
            {"rate_limits_available": False, "rate_limits": {"five_hour": {"utilization": 100}}}
        )
        == []
    )


async def test_commercial_providers_report_measured_usage_without_clis(store):
    cid = connection(store, "responses")
    key = stage(store, cid, "api_key", "commercial")
    store.save_run(
        {
            "id": "commercial-run",
            "created_at": time.time() - 1,
            "mode": "real",
            "steps": [
                {
                    "credential_id": key,
                    "result": "success",
                    "usage": {"prompt_tokens": 8, "completion_tokens": 2},
                }
            ],
        }
    )
    result = await usage.session_usage(store, cid, key)
    assert result["status"] == "api_key" and result["windows"] == [] and not result["stale"]
    assert result["mira_tokens"] == {"input": 8, "output": 2, "attempts": 1, "reported": 1}


def test_pool_reads_routing_metadata_and_capacity_in_batches(store, monkeypatch):
    cid = connection(store, "codex-cli")
    first = stage(store, cid, "session", session("work", "a", "one"))
    second = stage(store, cid, "session", session("work", "b", "two"))
    Vault(store).activate(cid, first, 1)
    store.set_state(
        f"account-usage:{second}",
        {
            "checked_at": time.time(),
            "status": "ready",
            "weekly": {"remaining_percent": 32, "resets_at": time.time() + 300},
        },
    )
    reads = []
    read = store.rows

    def count(statement, args=()):
        reads.append(statement)
        return read(statement, args)

    monkeypatch.setattr(store, "rows", count)
    credentials = store.routing_credentials(cid)
    assert len(reads) <= 2
    reads.clear()
    by_account = store.account_capacities([c["account_key"] for c in credentials], "model")
    assert len(reads) == 1
    assert [by_account[c["account_key"]]["remaining_percent"] for c in credentials] == [None, 32]


def test_scoped_duplicate_reports_prefer_new_values_for_each_window():
    now = 5000.0

    def report(checked, *windows):
        return {
            "status": "ready",
            "checked_at": checked,
            "windows": [
                {
                    "scope": scope,
                    "window_minutes": duration,
                    "used_percent": used,
                    "resets_at": reset,
                }
                for scope, duration, used, reset in windows
            ],
        }

    samples = [
        report(4990, ("account", 300, 85, 5200), ("account", 10080, 100, 5400)),
        report(4995, ("account", 10080, 65, 5500), ("Fable", None, 100, 5100)),
        report(4999, ("unrelated", 8, 100, 8000)),
    ]
    assert usage.effective_capacity(samples, "claude-fable-5-2", now) == {
        "remaining_percent": 0,
        "resets_at": 5100,
        "blocked_until": 5100,
    }
    assert usage.effective_capacity(samples, "claude-opus-5-5", now) == {
        "remaining_percent": 15,
        "resets_at": 5200,
        "blocked_until": None,
    }


def test_account_replacement_clears_provider_snapshot_without_losing_measured_history(store):
    cid = connection(store, "codex-cli")
    cred = stage(store, cid, "session", session("one", "member", "first"))
    store.set_state(
        f"account-usage:{cred}",
        {
            "status": "ready",
            "checked_at": time.time(),
            "email": "old@example.org",
            "weekly": {"remaining_percent": 0, "resets_at": time.time() + 600},
        },
    )
    vault = Vault(store)
    store.save_session_settings(cid, cred, {"monthly_amount": "200", "currency": "USD"}, 1)
    _, revision = vault.read(cred)
    changed = {"auth": session("two", "member", "second"), "renewable": True}
    vault.update(cred, revision, changed)
    assert store.state(f"account-usage:{cred}") is None
    assert store.state(f"session-settings:{cred}") is None
    assert store.credential_capacity(cred, "any")["remaining_percent"] is None


@pytest.mark.parametrize("opaque_first", [True, False])
def test_verified_profile_unifies_opaque_and_claimed_sessions_within_workspace(store, opaque_first):
    cid = connection(store, "codex-cli")
    member = stage(store, cid, "session", session("workspace", "person", "known"))
    opaque = stage(
        store,
        cid,
        "session",
        {
            "tokens": {
                "account_id": "workspace",
                "access_token": "opaque",
                "refresh_token": "opaque-r",
            }
        },
    )
    other = stage(store, cid, "session", session("other", "person", "elsewhere"))
    Vault(store).activate(cid, member, 1)
    before = {c["id"]: c["account_key"] for c in store.routing_credentials(cid)}
    vault = Vault(store)
    for cred in [opaque, member] if opaque_first else [member, opaque]:
        vault.remember_account(cred, "codex-cli", "workspace", "person@example.org")
    vault.remember_account(other, "codex-cli", "other", "person@example.org")
    members = {c["id"]: c for c in store.routing_credentials(cid)}
    assert (
        members[member]["account_key"]
        == members[opaque]["account_key"]
        != members[other]["account_key"]
    )
    assert set(members[member]["account_aliases"]) >= {before[member], before[opaque]}
    now = time.time()
    store.set_state(
        f"account-usage:{opaque}",
        {
            "status": "ready",
            "checked_at": now,
            "weekly": {"remaining_percent": 0, "resets_at": now + 70},
        },
    )
    assert store.credential_capacity(member, "m")["blocked_until"] == now + 70
    assert store.credential_capacity(other, "m")["blocked_until"] is None
    store.delete_credential(cid, opaque, 1)
    assert store.credential_capacity(member, "m")["account_key"] == members[member]["account_key"]


def test_many_connections_fetch_members_and_preserve_the_longest_concurrent_cooldown(
    store, monkeypatch
):
    ids = [connection(store, "codex-cli") for _ in range(3)]
    for i, cid in enumerate(ids):
        cred = stage(store, cid, "api_key", f"fixture-{i}")
        Vault(store).activate(cid, cred, 1)
    reads = []
    read = store.rows

    def counted(query, args=()):
        reads.append(query)
        return read(query, args)

    monkeypatch.setattr(store, "rows", counted)
    found = store.routing_credentials_for(ids)
    assert set(found) == set(ids) and all(len(group) == 1 for group in found.values())
    assert len(reads) == 1
    store.record_quota(["k1", "k2"], {"until": 1000, "reset_at": 1000})
    store.record_quota(["k1", "k2"], {"until": 800, "reset_at": None})
    assert store.state("k1") == store.state("k2") == {"until": 1000, "reset_at": 1000}


def test_exhaustion_without_reset_retries_when_the_observation_expires():
    report = {
        "status": "ready",
        "checked_at": 5000.0,
        "weekly": {"remaining_percent": 0, "resets_at": None},
    }
    assert usage.effective_capacity([report], "m", 5010.0) == {
        "remaining_percent": 0,
        "resets_at": None,
        "blocked_until": 5300.0,
    }
    assert usage.effective_capacity([report], "m", 5300.0)["blocked_until"] is None


def test_effective_reset_covers_every_exhausted_window():
    short = {"scope": "account", "window_minutes": 300, "used_percent": 100, "resets_at": 5030.0}
    weekly = {"scope": "account", "window_minutes": 10080, "used_percent": 100, "resets_at": None}
    report = {"status": "ready", "checked_at": 5000.0, "windows": [short, weekly]}
    assert usage.effective_capacity([report], "m", 5005.0) == {
        "remaining_percent": 0,
        "resets_at": None,
        "blocked_until": 5300.0,
    }
    weekly["resets_at"] = 5080.0
    assert usage.effective_capacity([report], "m", 5005.0) == {
        "remaining_percent": 0,
        "resets_at": 5080.0,
        "blocked_until": 5080.0,
    }


async def test_unreadable_metadata_preserves_local_metering_and_static_duplicates_share_account(
    store,
):
    cid = connection(store, "codex-cli")
    token = {"tokens": {"access_token": "opaque-static"}}
    one, two = (stage(store, cid, "session", token) for _ in range(2))
    assert (
        store.credential_capacity(one, "m")["account_key"]
        == store.credential_capacity(two, "m")["account_key"]
    )
    store.save_run(
        {
            "id": "complete",
            "mode": "real",
            "created_at": time.time() - 1,
            "steps": [
                {
                    "credential_id": one,
                    "result": "success",
                    "usage": {"prompt_tokens": 11, "completion_tokens": 2},
                }
            ],
        }
    )
    store.execute("UPDATE ai_credentials SET ciphertext=? WHERE id=?", ("broken", one))
    result = await usage.session_usage(store, cid, one)
    assert result["status"] == "unavailable" and not result["windows"]
    assert result["mira_tokens"]["input"] == 11 and result["mira_tokens"]["output"] == 2


def test_deleting_last_account_member_cleans_private_identity_and_quota(store):
    from mira.ai.store import CredentialNotFound

    cid = connection(store, "codex-cli")
    first, second = (
        stage(store, cid, "session", {"tokens": {"access_token": k, "refresh_token": k}})
        for k in ("one", "two")
    )
    for key in (first, second):
        Vault(store).remember_account(key, "codex-cli", "org", "same@example.org")
    group = store.credential_capacity(first, "m")
    assert set(group["account_aliases"]) == {first, second}
    store.record_quota(
        [f"account-quota:{key}:m" for key in group["account_aliases"]], {"until": time.time() + 120}
    )
    store.delete_credential(cid, first, 1)
    assert store.state(f"account-quota:{first}:m") is not None
    store.delete_credential(cid, second, 1)
    assert not store.rows("SELECT 1 FROM ai_account_profiles") and not store.rows(
        "SELECT 1 FROM ai_account_aliases"
    )
    assert (
        store.state(f"account-quota:{first}:m") is None
        and store.state(f"account-quota:{second}:m") is None
    )
    with pytest.raises(CredentialNotFound, match="Credential not found"):
        store.credential_metadata(second)


async def test_codex_renewal_precedes_the_review_admission_cutoff(store, monkeypatch):
    from mira.ai.capacity_refresh import refresh_session_limits

    cid = connection(store, "codex-cli")
    sid = stage(store, cid, "session", session("workspace", "member", "original"))
    Vault(store).activate(cid, sid, 1)
    now = time.time()
    monkeypatch.setattr(store, "assignments", lambda: {"self_critique": "reviews"})
    monkeypatch.setattr(
        store, "flow", lambda _: {"nodes": [{"connection_id": cid, "timeout": 900}]}
    )
    monkeypatch.setattr(usage.time, "time", lambda: now)
    native = AsyncMock(
        return_value={
            "status": "ready",
            "email": None,
            "plan": "pro",
            "windows": [],
            "checked_at": now,
        }
    )
    monkeypatch.setattr(usage, "_read_account", native)
    for remaining, readonly in [(3600, True), (1500, False), (1100, False)]:
        secret, rev = Vault(store).read(sid)
        token = secret["auth"]["tokens"]["access_token"]
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
        claims["exp"] = int(now + remaining)
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        secret["auth"]["tokens"]["access_token"] = f"mock.{encoded}.test"
        Vault(store).update(sid, rev, secret, {"renewable": True})
        store.set_state(f"account-usage:{sid}", {})
        await refresh_session_limits(store)
        native.assert_awaited_with(store, "codex-cli", sid, readonly)
