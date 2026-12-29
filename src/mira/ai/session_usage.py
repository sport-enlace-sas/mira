"""Read account metadata from the native clients without starting a model turn."""

from __future__ import annotations

import asyncio
import json
import math
import re
import tempfile
import time
from collections.abc import Callable, Iterable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from pathlib import Path

from mira.ai.catalog import codex_app_server
from mira.ai.credentials import ManagedClaude
from mira.ai.store import AIStore, ConflictError, CredentialNotFound, Vault
from mira.config import LLMConfig

WEEK_MINUTES = 7 * 24 * 60
CACHE_SECONDS = 300
CLIENT_TIMEOUT = 20
ROUTING_RESERVE_PERCENT = 5


@dataclass
class _Account:
    email: str | None = None
    name: str | None = None
    plan: str | None = None
    workspace: str | None = None
    windows: list[dict] = field(default_factory=list)
    models: list[dict] = field(default_factory=list)


def _email(value: object) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= 254
        and "@" in value
        and not any(c.isspace() or not c.isprintable() for c in value)
    ):
        return value
    return None


def _name(value: object) -> str | None:
    if isinstance(value, str) and value.isprintable() and 1 <= len(value.strip()) <= 120:
        return value.strip()
    return None


def _plan(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9._ -]{0,39}", value):
        return value.strip()
    return None


def account_summary(snapshot: dict) -> dict:
    return {
        "name": _name(snapshot.get("account_name")),
        "email": _email(snapshot.get("email")),
        "plan": _plan(snapshot.get("plan")),
        "billing": "api_key" if snapshot.get("status") == "api_key" else None,
        "checked": "plan" in snapshot and snapshot.get("status") in {"ready", "partial", "api_key"},
        "checked_at": snapshot.get("account_checked_at") or snapshot.get("checked_at"),
    }


def _weekly(used: object, reset: object) -> dict | None:
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
        return None
    if isinstance(reset, str):
        try:
            timestamp = datetime.fromisoformat(reset)
            reset = timestamp.timestamp() if timestamp.tzinfo else None
        except (ValueError, OverflowError, OSError):
            reset = None
    if isinstance(reset, bool) or not isinstance(reset, (int, float)) or not math.isfinite(reset):
        reset = None
    if reset is not None and reset <= time.time():
        return None
    return {"remaining_percent": round(100 - used, 2), "resets_at": reset}


def _window(scope: str, duration: object, used: object, reset: object) -> dict | None:
    normalized = _weekly(used, reset)
    if not normalized:
        return None
    return {
        "scope": scope,
        "window_minutes": duration if type(duration) is int and duration > 0 else None,
        "used_percent": used,
        **normalized,
    }


def _scope(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ /:+-]{0,95}", value):
        return value
    return None


def _codex_windows(limits: dict) -> list[dict]:
    buckets = limits.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        single = limits.get("rateLimits")
        buckets = {single.get("limitId") or "codex": single} if isinstance(single, dict) else {}
    windows = []
    for bucket, snapshot in buckets.items():
        if not isinstance(snapshot, dict) or snapshot.get("limitId") not in (None, bucket):
            continue
        scope = "account" if bucket == "codex" else _scope(bucket)
        if not scope or (scope.casefold() == "account" and bucket != "codex"):
            continue
        for name in ("primary", "secondary"):
            value = snapshot.get(name)
            if isinstance(value, dict) and (
                window := _window(
                    scope,
                    value.get("windowDurationMins"),
                    value.get("usedPercent"),
                    value.get("resetsAt"),
                )
            ):
                windows.append(window)
    return windows


def _claude_windows(usage: dict) -> list[dict]:
    limits = usage.get("rate_limits")
    if usage.get("rate_limits_available") is not True or not isinstance(limits, dict):
        return []
    windows = []
    for key, scope, duration in (
        ("five_hour", "account", 300),
        ("seven_day", "account", WEEK_MINUTES),
        ("seven_day_opus", "opus", WEEK_MINUTES),
        ("seven_day_sonnet", "sonnet", WEEK_MINUTES),
        ("seven_day_oauth_apps", "OAuth apps", WEEK_MINUTES),
    ):
        value = limits.get(key)
        if isinstance(value, dict) and (
            window := _window(scope, duration, value.get("utilization"), value.get("resets_at"))
        ):
            windows.append(window)
    models = limits.get("model_scoped")
    for value in models if isinstance(models, list) else []:
        if not isinstance(value, dict):
            continue
        scope = _scope(value.get("display_name"))
        if (
            scope
            and scope.casefold() != "account"
            and (window := _window(scope, None, value.get("utilization"), value.get("resets_at")))
        ):
            windows.append(window)
    return windows


async def _codex_account(auth: dict, persist: Callable[[dict], None] | None) -> _Account:
    result = _Account()
    if persist is None:
        # The shared lease allows concurrent inference. This private copy cannot renew.
        auth["tokens"]["refresh_token"] = ""
    with suppress(OSError):  # Keep the identity if the rate-limit read times out.
        async with codex_app_server(auth, persist, timeout=CLIENT_TIMEOUT) as request:
            account = (await request("account/read", {"refreshToken": persist is not None})).get(
                "account"
            ) or {}
            if account.get("type") != "chatgpt":
                return result
            result.email = _email(account.get("email"))
            result.name = _name(account.get("displayName") or account.get("name"))
            result.plan = _plan(account.get("planType"))
            with suppress(ValueError):
                limits = await request("account/rateLimits/read", {})
                expected_account = auth.get("tokens", {}).get("account_id")
                if expected_account and limits.get("accountId") not in (None, expected_account):
                    return result
                result.workspace = _scope(limits.get("accountId"))
                result.windows = _codex_windows(limits)
    return result


async def _claude_account(secret: dict, persist: Callable[[dict], None]) -> _Account:
    client = ManagedClaude(LLMConfig(model="default"), secret, persist)
    command = client._command()
    command[command.index("--output-format") + 1] = "stream-json"
    command.extend(["--input-format", "stream-json", "--verbose"])
    result = _Account()
    with tempfile.TemporaryDirectory(prefix="mira-claude-usage-") as temporary:
        path = Path(temporary) / ".credentials.json"
        if secret.get("auth"):
            client._write_auth(path, secret["auth"])
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=client._env(temporary),
            cwd=temporary,
            start_new_session=True,
            limit=4 * 1024 * 1024,
        )

        async def control(subtype: str, **params: bool) -> dict:
            assert process.stdin is not None and process.stdout is not None
            envelope = {
                "type": "control_request",
                "request_id": subtype,
                "request": {"subtype": subtype, **params},
            }
            process.stdin.write((json.dumps(envelope) + "\n").encode())
            await process.stdin.drain()
            while line := await process.stdout.readline():
                event = json.loads(line)
                response = event.get("response") or {}
                if (
                    event.get("type") == "control_response"
                    and response.get("request_id") == subtype
                ):
                    return response.get("response") or {}
            return {}

        try:
            async with asyncio.timeout(CLIENT_TIMEOUT):
                initial = await control("initialize")
                if isinstance(initial.get("models"), list):
                    result.models = initial["models"]
                profile = initial.get("account") or {}
                result.email = _email(profile.get("email"))
                result.name = _name(profile.get("displayName") or profile.get("accountName"))
                result.plan = _plan(profile.get("subscriptionType"))
                # The SDK's "organization" is a display label. Only an explicitly
                # scoped ID can distinguish members with the same email across tenants.
                result.workspace = _scope(
                    profile.get("organizationUuid") or profile.get("organizationId")
                )
                result.windows = _claude_windows(await control("get_usage", skip_behaviors=True))
                # Let the client finish any in-flight credential writes on normal exit.
                assert process.stdin is not None
                process.stdin.close()
                with suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), 2)
        except (OSError, ValueError):
            # Keep independently reported fields if the CLI exits or times out mid-read.
            pass
        finally:
            await client._terminate_process_tree(process)
            refreshed = client._read_auth(path)
            if refreshed and secret.get("auth") and refreshed != secret["auth"]:
                oauth = refreshed.get("claudeAiOauth") or {}
                if oauth.get("accessToken"):
                    persist(refreshed)
    return result


def _fresh(snapshot: dict, now: float) -> bool:
    ttl = CACHE_SECONDS if snapshot.get("status") in {"ready", "api_key"} else 60
    checked = snapshot.get("last_attempt_at") or snapshot.get("checked_at")
    if not _recent(checked, now, ttl):
        return False
    if snapshot.get("stale"):
        return True
    windows = _stored_windows(snapshot)
    if (snapshot.get("weekly") or snapshot.get("windows")) and not windows:
        return False
    return all(window["resets_at"] is None or now < window["resets_at"] for window in windows)


def _recent(value: object, now: float, ttl: int) -> bool:
    return type(value) in (float, int) and 0 <= now - value < ttl


def _stored_windows(snapshot: dict) -> list[dict]:
    windows = snapshot.get("windows")
    if windows is None:
        # Preserve weekly observations written by older workers during rollout.
        previous = snapshot.get("weekly")
        if not isinstance(previous, dict):
            return []
        remaining = previous.get("remaining_percent")
        if type(remaining) not in (float, int) or not 0 <= remaining <= 100:
            return []
        windows = [
            {
                "scope": "account",
                "window_minutes": WEEK_MINUTES,
                "used_percent": 100 - remaining,
                "resets_at": previous.get("resets_at"),
            }
        ]
    if not isinstance(windows, list):
        return []
    normalized = []
    for value in windows:
        if not isinstance(value, dict):
            continue
        scope, used, reset = (
            _scope(value.get("scope")),
            value.get("used_percent"),
            value.get("resets_at"),
        )
        if not scope or type(used) not in (float, int) or not 0 <= used <= 100:
            continue
        duration = value.get("window_minutes")
        normalized.append(
            {
                "scope": scope,
                "window_minutes": duration if type(duration) is int and duration > 0 else None,
                "used_percent": used,
                "remaining_percent": round(100 - used, 2),
                "resets_at": reset
                if type(reset) in (float, int) and math.isfinite(reset)
                else None,
            }
        )
    return normalized


def effective_capacity(
    snapshots: Iterable[dict], model: str, now: float, *, reserve_percent: int = 0
) -> dict:
    """Use the latest fresh observation of each applicable provider window."""
    model_name = model.casefold()
    model_parts = re.split(r"[-./:\[\]]+", model_name)
    latest = {}
    for report in chain.from_iterable(
        (snapshot, *snapshot.get("retained_limits", []))
        if reserve_percent and isinstance(snapshot, dict)
        else (snapshot,)
        for snapshot in snapshots
    ):
        if not isinstance(report, dict):
            continue
        checked = report.get("checked_at")
        known = report.get("status") in {"ready", "partial"} and not report.get("stale")
        fresh = known and _recent(checked, now, CACHE_SECONDS)
        if not fresh and (
            not reserve_percent
            or type(checked) not in (float, int)
            or not 0 < checked <= now
            or not (known or report.get("stale"))
        ):
            continue
        for window in _stored_windows(report):
            scope = window["scope"].casefold()
            if scope not in {"account", model_name} and not (
                scope in {"fable", "opus", "sonnet", "haiku"} and scope in model_parts
            ):
                continue
            key = scope, window["window_minutes"]
            rank = checked, window["used_percent"], window["resets_at"] or 0
            if key not in latest or rank > latest[key][0]:
                latest[key] = rank, window, fresh
    applicable = [
        (rank[0], window)
        for rank, window, fresh in latest.values()
        if window["resets_at"] is None or window["resets_at"] > now
        if fresh
        or (
            window["remaining_percent"] <= reserve_percent
            and (window["resets_at"] or rank[0] + CACHE_SECONDS) > now
        )
    ]
    limiting = min(
        (window for _, window in applicable),
        key=lambda w: (100 - w["used_percent"], -(w["resets_at"] or 0)),
        default={},
    )
    exhausted = [
        (checked, w["resets_at"])
        for checked, w in applicable
        if w["used_percent"] >= 100 - reserve_percent
    ]
    blocked_until = max(
        (reset or checked + CACHE_SECONDS for checked, reset in exhausted), default=None
    )
    # A missing reset supplies a local recheck deadline only. Restoring full
    # access requires every exhausted window to reset.
    reset_known = all(reset is not None for _, reset in exhausted)
    return {
        "remaining_percent": limiting.get("remaining_percent"),
        "resets_at": (blocked_until if exhausted else limiting.get("resets_at"))
        if reset_known
        else None,
        "blocked_until": blocked_until,
    }


def _weekly_from(windows: list[dict]) -> dict | None:
    for window in windows:
        if window["scope"] == "account" and window["window_minutes"] == WEEK_MINUTES:
            return {
                "remaining_percent": window["remaining_percent"],
                "resets_at": window["resets_at"],
            }
    return None


def _retain_missing_limits(current: dict, previous: dict) -> list[dict]:
    """A partial response cannot clear a previously reported active limit."""

    def key(window: dict) -> tuple[str, int | None]:
        return window["scope"].casefold(), window["window_minutes"]

    reported = {key(window) for window in _stored_windows(current)}
    retained = {}
    now = current["checked_at"]
    for source in [*previous.get("retained_limits", []), previous]:
        checked = source.get("checked_at")
        if type(checked) not in (int, float) or not 0 < checked <= now:
            continue
        for window in _stored_windows(source):
            scope = key(window)
            if (
                scope not in reported
                and (window["resets_at"] or checked + CACHE_SECONDS) > now
                and window["remaining_percent"] <= ROUTING_RESERVE_PERCENT
                and checked >= retained.get(scope, {}).get("checked_at", 0)
            ):
                retained[scope] = {
                    "status": "ready",
                    "stale": True,
                    "checked_at": checked,
                    "windows": [window],
                }
    return list(retained.values())


async def _read_account(store: AIStore, provider: str, credential_id: str, readonly: bool) -> dict:
    vault = Vault(store)
    secret, revision = vault.read(credential_id)
    account = _Account()
    status = "api_key"
    if provider in {"codex-cli", "claude-cli"} and not secret.get("api_key"):

        def persist(auth: dict) -> None:
            if provider == "codex-cli":
                tokens = auth.get("tokens") or {}
                access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
            else:
                tokens = auth.get("claudeAiOauth") or {}
                access, refresh = tokens.get("accessToken"), tokens.get("refreshToken")
            if access and (refresh or not secret.get("renewable")):
                vault.update(credential_id, revision, {**secret, "auth": auth})

        try:
            if provider == "codex-cli":
                account = await _codex_account(secret["auth"], None if readonly else persist)
            else:
                account = await _claude_account(secret, persist)
        except ConflictError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # Native output and upstream errors may contain private account data.
            pass
        status = "unavailable"
        if account.email or account.name or account.plan or account.windows:
            status = "ready" if account.email and account.windows else "partial"
        if account.email and account.workspace:
            vault.remember_account(
                credential_id, provider, account.workspace, account.email.casefold()
            )
    checked_at = time.time()
    return {
        "status": status,
        "email": account.email,
        "account_name": account.name,
        "plan": account.plan,
        "account_checked_at": checked_at,
        "weekly": _weekly_from(account.windows),
        "windows": account.windows,
        "checked_at": checked_at,
        "stale": False,
    }


async def _provider_snapshot(
    store: AIStore, provider: str, credential: dict, *, renew_before: int = 300
) -> dict:
    credential_id = credential["id"]
    key = f"account-usage:{credential_id}"
    cached = store.state(key, {})
    if "plan" in cached and _fresh(cached, time.time()):
        return {"stale": False, **cached, "windows": _stored_windows(cached)}
    # Coalesce dashboard reads across workers. The credential lease also protects
    # native token renewal and cache writes against rotation or deletion.
    async with store.session_lock(key):
        cached = store.state(key, {})
        if "plan" in cached and _fresh(cached, time.time()):
            return {"stale": False, **cached, "windows": _stored_windows(cached)}
        readonly = (
            provider == "codex-cli"
            and (credential.get("expires_at") or 0) > time.time() + renew_before
        )
        async with AsyncExitStack() as lease:
            try:
                async with asyncio.timeout(2):
                    await lease.enter_async_context(
                        store.session_lock(credential_id, shared=readonly)
                    )
            except TimeoutError:
                return {
                    "status": "busy",
                    "email": cached.get("email"),
                    "account_name": cached.get("account_name"),
                    "plan": cached.get("plan"),
                    "weekly": cached.get("weekly"),
                    "windows": _stored_windows(cached),
                    "checked_at": cached.get("checked_at"),
                    "stale": bool(_stored_windows(cached)),
                }
            try:
                result = await _read_account(store, provider, credential_id, readonly)
            except (ConflictError, CredentialNotFound):
                raise
            except (OSError, ValueError):
                # The local metering ledger remains usable during a vault outage.
                result = {
                    "status": "unavailable",
                    "email": None,
                    "windows": [],
                    "weekly": None,
                    "stale": False,
                    "checked_at": time.time(),
                }
            # Account replacement during a managed refresh invalidates its snapshot.
            if cached:
                cached = store.state(key, {})
            previous_email = _email(cached.get("email"))
            same_profile = (
                not result["email"]
                or not previous_email
                or result["email"].casefold() == previous_email.casefold()
            )
            if result["status"] != "api_key" and same_profile:
                result["email"] = result["email"] or previous_email
                result["account_name"] = _name(result.get("account_name")) or _name(
                    cached.get("account_name")
                )
                result["plan"] = _plan(result.get("plan")) or _plan(cached.get("plan"))
                if retained := _retain_missing_limits(result, cached):
                    result["retained_limits"] = retained
                previous = _stored_windows(cached)
                if not result["windows"] and previous:
                    result.update(
                        windows=previous,
                        weekly=_weekly_from(previous),
                        stale=True,
                        last_attempt_at=result["checked_at"],
                        checked_at=cached.get("checked_at"),
                    )
            store.set_state(key, result)
            return result


async def session_usage(store: AIStore, connection_id: str, credential_id: str) -> dict:
    credential = store.credential_metadata(credential_id)
    if credential["connection_id"] != connection_id:
        raise ValueError("This session does not belong to this connection")
    provider = store.connection(connection_id)["provider"]
    if provider in {"claude-cli", "codex-cli"}:
        snapshot = await _provider_snapshot(store, provider, credential)
    else:
        snapshot = {
            "status": "api_key",
            "email": None,
            "weekly": None,
            "windows": [],
            "stale": False,
            "checked_at": time.time(),
        }
    now = time.time()
    tokens = await asyncio.to_thread(
        store.recorded_tokens, credential_id, now - WEEK_MINUTES * 60, now
    )
    return {
        **{key: value for key, value in snapshot.items() if key != "retained_limits"},
        "mira_tokens": tokens,
    }
