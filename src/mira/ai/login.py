"""Short-lived, owner-bound official CLI login sessions. No custom OAuth client."""

from __future__ import annotations

import asyncio
import os
import pty
import re
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from mira.ai.store import AIStore, Vault, new_id
from mira.llm.codex_cli import _SAFE_ENV_KEYS, CodexCLIProvider

_ALLOWED = {
    "auth.openai.com",
    "chatgpt.com",
    "platform.openai.com",
    "claude.com",
    "claude.ai",
    "console.anthropic.com",
    "platform.claude.com",
    "auth.claude.com",
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_RAW_C1 = {0xDC00 + byte: byte for byte in range(0x80, 0xA0)}
_OAUTH_SINGLETONS = {
    "client_id",
    "response_type",
    "redirect_uri",
    "scope",
    "state",
    "code_challenge",
    "code_challenge_method",
}
# OSC 8 puts the actual link before its visible label. BEL or ST ends the header.
_TERMINAL_LINK = re.compile(
    r"(?:\x1b\]|\x9d)8;[^;\x00-\x1f\x7f-\x9f]*;"
    r"(?P<target>[^\x00-\x1f\x7f-\x9f]*)(?:\x07|\x1b\\|\x9c)"
    r"|(?P<plain>https://[^\s<>\x00-\x1f\x7f-\x9f]+)(?=[\s<>\x00-\x1f\x7f-\x9f])"
)


def _login_url(candidate: str, provider: str) -> str | None:
    if any(char.isspace() for char in candidate) or _CONTROL.search(unquote(candidate)):
        return None
    try:
        parsed = urlsplit(candidate)
        query = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _ALLOWED
        or parsed.username
        or parsed.password
        or parsed.fragment
        or any(len(query[key]) > 1 for key in _OAUTH_SINGLETONS & query.keys())
    ):
        return None
    # Claude's native authorization URL uses code=true to request manual code
    # display. This is a boolean option, not an authorization result or token.
    if (
        provider == "claude-cli"
        and parsed.hostname in {"claude.com", "claude.ai", "console.anthropic.com"}
        and parsed.path in {"/cai/oauth/authorize", "/oauth/authorize"}
        and query.get("code") == ["true"]
        and query.get("response_type") == ["code"]
    ):
        query.pop("code")
    if set(query) & {"code", "access_token", "refresh_token", "id_token", "token"}:
        return None
    return candidate


def _terminal_login_url(output: str, provider: str) -> str | None:
    latest = None
    in_label = False
    for match in _TERMINAL_LINK.finditer(output):
        target = match["target"]
        if target is not None:
            in_label = bool(target)  # An empty target closes the hyperlink.
        elif in_label:
            continue
        else:
            target = match["plain"].rstrip(".,)")
        if target and (link := _login_url(target, provider)):
            latest = link
    return latest


class LoginManager:
    def __init__(self, store: AIStore) -> None:
        self.store = store
        self.sessions: dict[str, dict] = {}

    def public(self, login_id: str, actor: int) -> dict:
        session = self.sessions.get(login_id)
        if not session or session["actor"] != actor:
            raise ValueError("Sign-in session not found for this user")
        return {
            k: session.get(k)
            for k in (
                "id",
                "connection_id",
                "status",
                "url",
                "user_code",
                "credential_id",
                "expires_at",
            )
        }

    def latest(self, connection_id: str, actor: int) -> dict | None:
        matches = [
            s
            for s in self.sessions.values()
            if s["connection_id"] == connection_id
            and s["actor"] == actor
            and s["expires_at"] > time.time()
        ]
        return (
            self.public(max(matches, key=lambda s: s["expires_at"])["id"], actor)
            if matches
            else None
        )

    async def start(self, connection_id: str, actor: int) -> dict:
        connection = self.store.connection(connection_id)
        provider = connection["provider"]
        if provider not in {"codex-cli", "claude-cli"}:
            raise ValueError("Import a key for this provider")
        if any(
            s["connection_id"] == connection_id
            and s["status"] == "pending"
            and s["expires_at"] > time.time()
            for s in self.sessions.values()
        ):
            raise ValueError("A sign-in is already in progress for this account")
        # Expired sessions contain no tokens and may be discarded.
        self.sessions = {
            key: value for key, value in self.sessions.items() if value["expires_at"] > time.time()
        }
        session: dict[str, Any] = {
            "id": new_id(),
            "actor": actor,
            "connection_id": connection_id,
            "status": "pending",
            "expires_at": time.time() + 600,
        }
        self.sessions[session["id"]] = session
        session["task"] = asyncio.create_task(self._run(session, provider))
        self.store.audit(actor, "login.started", connection_id)
        return self.public(session["id"], actor)

    async def submit(self, login_id: str, actor: int, code: str) -> dict:
        self.public(login_id, actor)
        session = self.sessions[login_id]
        if session["status"] != "pending" or session["expires_at"] < time.time():
            raise ValueError("The sign-in session has expired")
        if not code.strip() or len(code) > 4096 or "\n" in code or "\r" in code:
            raise ValueError("Invalid authorization code")
        if "fd" not in session:
            raise ValueError("The client is not ready yet")
        os.write(session["fd"], (code.strip() + "\n").encode())
        return self.public(login_id, actor)

    async def cancel(self, login_id: str, actor: int) -> None:
        self.public(login_id, actor)
        task = self.sessions[login_id]["task"]
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _run(self, session: dict, provider: str) -> None:
        process, master, slave = None, None, None
        try:
            async with self.store.session_lock("login:" + session["connection_id"]):
                self.store.connection(session["connection_id"])
                with tempfile.TemporaryDirectory(prefix="mira-login-") as temporary:
                    env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}
                    env.update(
                        HOME=temporary,
                        CODEX_HOME=temporary,
                        CLAUDE_CONFIG_DIR=temporary,
                        BROWSER="false",
                        NO_COLOR="1",
                        TERM="dumb",
                    )
                    command = (
                        ["codex", "login", "--device-auth"]
                        if provider == "codex-cli"
                        else ["claude", "auth", "login", "--claudeai"]
                    )
                    master, slave = pty.openpty()
                    os.set_blocking(master, False)
                    process = await asyncio.create_subprocess_exec(
                        *command,
                        stdin=slave,
                        stdout=slave,
                        stderr=slave,
                        env=env,
                        cwd=temporary,
                        start_new_session=True,
                    )
                    os.close(slave)
                    slave = None
                    session["fd"] = master
                    buffer = b""
                    async with asyncio.timeout(600):
                        while process.returncode is None:
                            try:
                                chunk = os.read(master, 8192)
                            except (BlockingIOError, OSError):
                                chunk = b""
                            buffer = (buffer + chunk)[-32768:]
                            # A PTY may split UTF-8 across reads or send raw C1 terminal controls.
                            text = buffer.decode(errors="surrogateescape").translate(_RAW_C1)
                            clean = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", text)
                            if public_url := _terminal_login_url(clean, provider):
                                session["url"] = public_url
                            if provider == "codex-cli":
                                match = re.search(r"\b[A-Z0-9]{4,5}-[A-Z0-9]{4,5}\b", clean)
                                if match:
                                    session["user_code"] = match.group()
                            await asyncio.sleep(0.15)
                        await process.wait()
                    if process.returncode != 0:
                        session["status"] = "failed"
                        return
                    path = Path(temporary) / (
                        "auth.json" if provider == "codex-cli" else ".credentials.json"
                    )
                    auth = CodexCLIProvider._read_auth(path)
                    if auth is None:
                        session["status"] = "failed"
                        return
                    credential_id = Vault(self.store).stage(
                        session["connection_id"], "session", auth, session["actor"]
                    )
                    session.update(status="connected", credential_id=credential_id)
                    self.store.audit(session["actor"], "login.completed", session["connection_id"])
        except asyncio.CancelledError:
            session["status"] = "cancelled"
            raise
        except Exception:
            session["status"] = "failed"
        finally:
            if process is not None:
                await CodexCLIProvider._terminate_process_tree(process)
            session.pop("fd", None)
            for fd in (master, slave):
                if fd is not None:
                    os.close(fd)
