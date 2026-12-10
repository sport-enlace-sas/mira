"""Read account metadata from the native clients without starting a model turn."""

from __future__ import annotations

import asyncio
import json
import math
import tempfile
import time
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from datetime import datetime
from pathlib import Path

import httpx

from mira.ai.catalog import codex_app_server
from mira.ai.credentials import ManagedClaude
from mira.ai.store import AIStore, ConflictError, Vault
from mira.config import LLMConfig

WEEK_MINUTES = 7 * 24 * 60
CACHE_SECONDS = 300
CLIENT_TIMEOUT = 20


def _email(value: object) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= 254
        and "@" in value
        and not any(c.isspace() or not c.isprintable() for c in value)
    ):
        return value
    return None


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


async def _codex_account(
    auth: dict, persist: Callable[[dict], None] | None
) -> tuple[str | None, dict | None]:
    email, weekly = None, None
    if persist is None:
        # The shared lease allows concurrent inference. This private copy cannot renew.
        auth["tokens"]["refresh_token"] = ""
    with suppress(OSError):  # Keep the identity if the rate-limit read times out.
        async with codex_app_server(auth, persist, timeout=CLIENT_TIMEOUT) as request:
            account = (await request("account/read", {"refreshToken": False})).get("account") or {}
            if account.get("type") != "chatgpt":
                return None, None
            email = _email(account.get("email"))
            with suppress(ValueError):
                limits = await request("account/rateLimits/read", {})
                expected_account = auth.get("tokens", {}).get("account_id")
                if expected_account and limits.get("accountId") not in (None, expected_account):
                    return email, None
                buckets = limits.get("rateLimitsByLimitId") or {}
                snapshot = buckets.get("codex") if buckets else limits.get("rateLimits")
                snapshot = snapshot or {}
                if snapshot.get("limitId") in (None, "codex"):
                    for key in ("primary", "secondary"):
                        window = snapshot.get(key) or {}
                        if window.get("windowDurationMins") == WEEK_MINUTES:
                            weekly = _weekly(window.get("usedPercent"), window.get("resetsAt"))
                            break

    return email, weekly


async def _claude_account(
    secret: dict, persist: Callable[[dict], None]
) -> tuple[str | None, dict | None]:
    client = ManagedClaude(LLMConfig(model="default"), secret, persist)
    command = client._command()
    command[command.index("--output-format") + 1] = "stream-json"
    command.extend(["--input-format", "stream-json", "--verbose"])
    email, weekly = None, None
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
                email = _email((initial.get("account") or {}).get("email"))
                usage = await control("get_usage", skip_behaviors=True)
                if usage.get("rate_limits_available"):
                    window = (usage.get("rate_limits") or {}).get("seven_day") or {}
                    weekly = _weekly(window.get("utilization"), window.get("resets_at"))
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
                    secret = {**secret, "auth": refreshed}
    # A newly isolated CLI home may not yet have a cached account profile.
    if not email:
        token = secret.get("oauth_token") or secret.get("auth", {}).get("claudeAiOauth", {}).get(
            "accessToken"
        )
        if token:
            with suppress(httpx.HTTPError, ValueError):
                async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
                    profile = await http.get(
                        "https://api.anthropic.com/api/oauth/profile",
                        headers={
                            "Authorization": f"Bearer {token}",
                            "anthropic-beta": "oauth-2025-04-20",
                        },
                    )
                    profile.raise_for_status()
                    account = profile.json().get("account") or {}
                    email = _email(account.get("email"))
    return email, weekly


def _fresh(snapshot: dict, now: float) -> bool:
    ttl = CACHE_SECONDS if snapshot.get("status") in {"ready", "api_key"} else 60
    reset = (snapshot.get("weekly") or {}).get("resets_at")
    return bool(snapshot) and now < snapshot["checked_at"] + ttl and (reset is None or now < reset)


async def _read_account(store: AIStore, provider: str, credential_id: str, readonly: bool) -> dict:
    vault = Vault(store)
    secret, revision = vault.read(credential_id)
    email, weekly = None, None
    status = "api_key"
    if not secret.get("api_key"):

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
                email, weekly = await _codex_account(secret["auth"], None if readonly else persist)
            else:
                email, weekly = await _claude_account(secret, persist)
        except ConflictError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # Native output and upstream errors may contain private account data.
            pass
        status = "unavailable"
        if email is not None or weekly is not None:
            status = "ready" if email is not None and weekly is not None else "partial"
    return {"status": status, "email": email, "weekly": weekly, "checked_at": time.time()}


async def _provider_snapshot(store: AIStore, provider: str, credential: dict) -> dict:
    credential_id = credential["id"]
    key = f"account-usage:{credential_id}"
    cached = store.state(key, {})
    if _fresh(cached, time.time()):
        return cached
    # Coalesce dashboard reads across workers. The credential lease also protects
    # native token renewal and cache writes against rotation or deletion.
    async with store.session_lock(key):
        cached = store.state(key, {})
        if _fresh(cached, time.time()):
            return cached
        readonly = (
            provider == "codex-cli" and (credential.get("expires_at") or 0) > time.time() + 300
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
                    "weekly": None,
                    "checked_at": cached.get("checked_at"),
                }
            result = await _read_account(store, provider, credential_id, readonly)
            store.set_state(key, result)
            return result


async def session_usage(store: AIStore, connection_id: str, credential_id: str) -> dict:
    credential = store.credential_metadata(credential_id)
    if credential["connection_id"] != connection_id:
        raise ValueError("This session does not belong to this connection")
    provider = store.connection(connection_id)["provider"]
    if provider not in {"claude-cli", "codex-cli"}:
        raise ValueError("Account lookup requires Claude or Codex")
    snapshot = await _provider_snapshot(store, provider, credential)
    now = time.time()
    tokens = await asyncio.to_thread(
        store.recorded_tokens, credential_id, now - WEEK_MINUTES * 60, now
    )
    return {**snapshot, "mira_tokens": tokens}
