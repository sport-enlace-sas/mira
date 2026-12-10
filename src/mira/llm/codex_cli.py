"""Codex CLI-backed provider using the local Codex OAuth session.

This provider intentionally keeps Mira's review contract unchanged: callers pass
Mira's existing chat messages/tool schemas and receive the same JSON strings the
OpenAI-compatible provider would have returned. The only difference is that the
model execution happens through ``codex exec`` and ``CODEX_HOME`` instead of an
HTTP API key.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from threading import Lock

from tenacity import (
    retry,
    retry_if_exception_type,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from mira.config import LLMConfig
from mira.exceptions import LLMError, NonRetriableLLMError
from mira.llm.utils import OUTPUT_LANGUAGE
from mira.subprocesses import terminate_process_tree

logger = logging.getLogger(__name__)

_SAFE_ENV_KEYS = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
    }
)

_AUTH_SYNC_LOCK = Lock()
_AUTH_SESSION_LOCK = Lock()


class CodexCLIProvider:
    """LLM provider that shells out to OpenAI Codex CLI.

    Auth is provided by Codex itself, normally via ``$CODEX_HOME/auth.json`` from
    ``codex login``. No OpenAI API key is read or sent by this provider.
    """

    supports_json_mode: bool = True
    supports_tool_calling: bool = False
    supports_temperature: bool = False
    supports_max_tokens: bool = False

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0

    @property
    def usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.total_prompt_tokens,
            "completion_tokens": self.total_completion_tokens,
            "total_tokens": self.total_prompt_tokens + self.total_completion_tokens,
        }

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4) if text else 0

    @property
    def effective_model(self) -> str:
        return self.config.model.strip()

    def _env(self, runtime_home: str, runtime_codex_home: str) -> dict[str, str]:
        """Build a minimal child environment without Mira service credentials."""
        env = {key: value for key, value in os.environ.items() if key in _SAFE_ENV_KEYS}
        env["HOME"] = runtime_home
        env["CODEX_HOME"] = runtime_codex_home
        return env

    @staticmethod
    def _read_auth(path: Path) -> dict | None:
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _last_refresh(auth: dict | None) -> str:
        value = auth.get("last_refresh", "") if auth else ""
        return value if isinstance(value, str) else ""

    @staticmethod
    def _write_auth(path: Path, auth: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        fd, temporary = tempfile.mkstemp(prefix=".auth-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(auth, handle)
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)

    @staticmethod
    def _sealed_auth() -> dict | None:
        auth_json = os.environ.get("MIRA_CODEX_AUTH_JSON", "")
        if not auth_json:
            return None
        try:
            parsed = json.loads(auth_json)
        except json.JSONDecodeError as exc:
            raise NonRetriableLLMError(
                "codex_auth_file_missing", path="MIRA_CODEX_AUTH_JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise NonRetriableLLMError("codex_auth_file_missing", path="MIRA_CODEX_AUTH_JSON")
        return parsed

    def _prepare_codex_home(self, invocation_root: str) -> str:
        """Create isolated invocation state from a persistent OAuth snapshot.

        Every invocation gets only ``auth.json``. When ``codex_home`` is set,
        that directory is the durable master copy and a newer sealed secret
        can seed it without overwriting a token Codex refreshed more recently.
        """
        destination = Path(invocation_root) / "codex-home"
        destination.mkdir(parents=True, mode=0o700)
        sealed_auth = self._sealed_auth()
        source_home = self.config.codex_home
        if source_home:
            persistent_auth = Path(source_home).expanduser() / "auth.json"
            current_auth = self._read_auth(persistent_auth)
            if sealed_auth is not None and (
                current_auth is None
                or self._last_refresh(sealed_auth) > self._last_refresh(current_auth)
            ):
                self._write_auth(persistent_auth, sealed_auth)
                current_auth = sealed_auth
            if current_auth is None:
                raise LLMError("codex_auth_file_missing", path=str(persistent_auth))
            self._write_auth(destination / "auth.json", current_auth)
            return str(destination)
        if sealed_auth is not None:
            self._write_auth(destination / "auth.json", sealed_auth)
            return str(destination)
        source_home = os.environ.get("CODEX_HOME")
        if source_home:
            source_auth = Path(source_home).expanduser() / "auth.json"
            if not source_auth.is_file():
                raise LLMError("codex_auth_file_missing", path=str(source_auth))
            parsed = self._read_auth(source_auth)
            if parsed is None:
                raise LLMError("codex_auth_file_missing", path=str(source_auth))
            self._write_auth(destination / "auth.json", parsed)
        return str(destination)

    def _persist_codex_auth(self, runtime_codex_home: str) -> None:
        """Merge a refreshed invocation token into the persistent master copy."""
        if not self.config.codex_home:
            return
        refreshed = self._read_auth(Path(runtime_codex_home) / "auth.json")
        if refreshed is None:
            return
        persistent_auth = Path(self.config.codex_home).expanduser() / "auth.json"
        with _AUTH_SYNC_LOCK:
            current = self._read_auth(persistent_auth)
            if current is None or self._last_refresh(refreshed) > self._last_refresh(current):
                self._write_auth(persistent_auth, refreshed)

    def _command(self, output_path: str) -> list[str]:
        codex_command = self.config.codex_command or "codex"
        if any(char in codex_command for char in (" ", "\t", "\n", ";", "|", "&")):
            raise ValueError(
                f"Invalid codex_command: {codex_command!r}. "
                "Set it to a single executable path/name without arguments."
            )
        cmd = [
            codex_command,
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            self.config.codex_sandbox,
            "--output-last-message",
            output_path,
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "-c",
            'shell_environment_policy.inherit="none"',
        ]
        if self.config.reasoning_effort and self.config.reasoning_effort != "off":
            cmd.extend(["-c", f'model_reasoning_effort="{self.config.reasoning_effort}"'])
        if self.config.model not in {"", "default", "codex-default"}:
            cmd.extend(["-m", self.config.model])
        cmd.append("-")
        return cmd

    _terminate_process_tree = staticmethod(terminate_process_tree)

    @asynccontextmanager
    async def _auth_session(self) -> AsyncIterator[None]:
        # A refresh token can rotate during execution. The next invocation
        # must read its snapshot only after the previous one persists it.
        while not _AUTH_SESSION_LOCK.acquire(blocking=False):
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            _AUTH_SESSION_LOCK.release()

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=1, max=5),
        retry=retry_if_exception_type(LLMError) & retry_if_not_exception_type(NonRetriableLLMError),
        reraise=True,
    )
    async def _run_codex(self, prompt: str) -> str:
        async with self._auth_session():
            return await self._run_codex_once(prompt)

    async def _run_codex_once(self, prompt: str) -> str:
        with tempfile.TemporaryDirectory(prefix="mira-codex-") as tmpdir:
            output_path = str(Path(tmpdir) / "last-message.txt")
            runtime_home = str(Path(tmpdir) / "runtime")
            Path(runtime_home).mkdir(mode=0o700)
            runtime_codex_home = self._prepare_codex_home(tmpdir)
            cmd = self._command(output_path)
            logger.debug("Running Codex CLI provider: %s", shlex.join(cmd[:-1] + ["<stdin>"]))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=self._env(runtime_home, runtime_codex_home),
                    cwd=runtime_home,
                    start_new_session=os.name == "posix",
                )
            except FileNotFoundError as exc:
                raise LLMError(
                    "codex_command_not_found", command=self.config.codex_command
                ) from exc

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(prompt.encode("utf-8")),
                    timeout=self.config.codex_timeout_seconds,
                )
            except TimeoutError as exc:
                await self._terminate_process_tree(proc)
                self._persist_codex_auth(runtime_codex_home)
                raise LLMError("codex_timeout", seconds=self.config.codex_timeout_seconds) from exc
            except BaseException:
                await self._terminate_process_tree(proc)
                self._persist_codex_auth(runtime_codex_home)
                raise

            self._persist_codex_auth(runtime_codex_home)

            stdout_text = stdout.decode("utf-8", errors="replace")
            self._account_cli_output(stdout_text)
            stderr_text = stderr.decode("utf-8", errors="replace")
            output_file = Path(output_path)
            last_message = output_file.read_text(encoding="utf-8") if output_file.exists() else ""

            if proc.returncode != 0:
                detail = "\n".join(
                    text.strip()
                    for text in (stderr_text, stdout_text, last_message)
                    if text.strip()
                )
                if any(
                    text in detail.lower()
                    for text in (
                        "refresh token was already used",
                        "refresh_token_reused",
                        "refresh_token_expired",
                        "refresh_token_invalidated",
                        "please log out and sign in again",
                        "401 unauthorized",
                        "not logged in",
                        "authentication failed",
                    )
                ):
                    raise NonRetriableLLMError("codex_auth_failed")
                raise LLMError(
                    "codex_exit_failed",
                    exit_code=proc.returncode,
                    detail=detail[-2000:],
                )

            return (last_message or stdout_text).strip()

    def _account_cli_output(self, output: str) -> None:
        """Optional structured usage hook for managed native clients."""

    @staticmethod
    def _messages_prompt(messages: list[dict]) -> str:
        parts = [
            "You are running as Mira's model backend through Codex CLI.",
            "Follow the Mira review instructions exactly. Do not mention Codex CLI.",
            OUTPUT_LANGUAGE,
            "Return only the requested final answer; no prose wrappers unless explicitly requested.",
            "",
            "## Mira messages",
        ]
        for i, message in enumerate(messages, 1):
            role = message.get("role", "user")
            content = message.get("content", "")
            parts.append(f"\n### Message {i}: {role}\n{content}")
        return "\n".join(parts)

    @classmethod
    def _tool_prompt(
        cls, messages: list[dict], tools: list[dict], force_tool: str | None = None
    ) -> str:
        tool = tools[0].get("function", {}) if tools else {}
        if force_tool:
            tool = next(
                (
                    t.get("function", {})
                    for t in tools
                    if t.get("function", {}).get("name") == force_tool
                ),
                tool,
            )
        tool_name = tool.get("name") or "submit_result"
        schema = tool.get("parameters") or {"type": "object"}
        return (
            cls._messages_prompt(messages)
            + "\n\n## Required output\n"
            + f"Return ONLY a JSON object containing the arguments for `{tool_name}`.\n"
            + "Do not wrap the JSON in markdown fences. Do not include explanatory text.\n"
            + "The JSON object must conform to this schema:\n"
            + json.dumps(schema, indent=2, sort_keys=True)
        )

    @classmethod
    def review_input_too_large(cls, messages: list[dict]) -> bool:
        from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

        # Codex protocol limits a single user submission, independently of
        # the model's token window. Account for the entire CLI wrapper.
        return len(cls._tool_prompt(messages, [SUBMIT_REVIEW_TOOL])) > 1_048_576

    def _extract_json_object(self, text: str) -> str:
        candidate = text.strip()
        if not candidate:
            raise LLMError("codex_empty_response")

        def is_object(value: str) -> bool:
            try:
                return isinstance(json.loads(value), dict)
            except Exception:
                return False

        if "```" in candidate:
            blocks = candidate.split("```")
            for block in blocks[1::2]:
                block = block.strip()
                if block.startswith("json"):
                    block = block[4:].strip()
                if is_object(block):
                    return block

        try:
            parsed_candidate = json.loads(candidate)
        except Exception:
            parsed_candidate = None
        else:
            if isinstance(parsed_candidate, dict):
                return candidate
            raise LLMError("codex_non_object_json", type=type(parsed_candidate).__name__)

        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end != -1 and end > start:
            obj = candidate[start : end + 1]
            try:
                parsed = json.loads(obj)
            except Exception as exc:
                raise LLMError(
                    "codex_malformed_json",
                    error=str(exc),
                    excerpt=candidate[:1000],
                ) from exc
            if isinstance(parsed, dict):
                return obj

        raise LLMError("codex_no_json_object", excerpt=candidate[:1000])

    async def complete(
        self,
        messages: list[dict[str, str]],
        json_mode: bool = True,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        prompt = self._messages_prompt(messages)
        if json_mode:
            prompt += (
                "\n\n## Required output\n"
                "Return ONLY one valid JSON object. No markdown fences or explanatory text."
            )
        raw = await self._run_codex(prompt)
        if not self.config.ai_managed:
            self.total_prompt_tokens += self.count_tokens(prompt)
        result = self._extract_json_object(raw) if json_mode else raw
        if not self.config.ai_managed:
            self.total_completion_tokens += self.count_tokens(result)
        return result

    async def complete_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict],
        temperature: float | None = None,
        force_tool: str | None = None,
    ) -> str:
        prompt = self._tool_prompt(messages, tools, force_tool=force_tool)
        raw = await self._run_codex(prompt)
        if not self.config.ai_managed:
            self.total_prompt_tokens += self.count_tokens(prompt)
        result = self._extract_json_object(raw)
        if not self.config.ai_managed:
            self.total_completion_tokens += self.count_tokens(result)
        return result

    async def complete_agentic(
        self,
        messages: list,
        tools: list[dict],
        temperature: float | None = None,
    ) -> dict:
        # Codex CLI does not expose Mira's incremental OpenAI-style tool calls.
        # Defer immediately so the caller performs exactly one forced review.
        return {"content": "", "tool_calls": []}

    async def review(self, messages: list[dict[str, str]], temperature: float | None = None) -> str:
        from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

        return await self.complete_with_tools(
            messages, tools=[SUBMIT_REVIEW_TOOL], temperature=temperature
        )

    async def walkthrough(self, messages: list[dict[str, str]]) -> str:
        from mira.llm.tool_schemas import SUBMIT_WALKTHROUGH_TOOL

        return await self.complete_with_tools(messages, tools=[SUBMIT_WALKTHROUGH_TOOL])
