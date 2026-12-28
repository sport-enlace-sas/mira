#!/usr/bin/env python3
"""Replay pinned MIRA review inputs from bare mirrors with GitHub writes trapped."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.benchmarks.review_pilot import (  # noqa: E402
    VERSIONS,
    attempt_totals,
    blind_bundle,
    case_id,
    evaluate,
    validate_cohort,
)

REPOSITORY = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)
PILOT_PAUSED_EXIT = 75


class PilotPaused(asyncio.CancelledError):
    """Operator resumes later without consuming an evaluation attempt."""


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def publish(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as file:
        json.dump(data, file, ensure_ascii=True, indent=2)
        file.write("\n")
        name = file.name
    Path(name).replace(path)


class PilotAttempts:
    def __init__(self, args, case: dict, profile: str, previous: dict | None):
        self.case = case_id(case)
        self.key = sha256(self.case.encode())
        self.profile = profile
        self.identity = {
            "case": self.case,
            "version": args.version,
            "app_revision": args.app_revision,
            "profile_digest": profile,
        }
        self.application_key = sha256(args.app_revision.encode())
        self.root = (
            args.output / "attempts" / args.version / self.key / profile / self.application_key
        )
        self.suspensions = args.output / "suspensions" / args.version / self.key
        if previous and not previous.get("attempt_ids"):
            name = "legacy-result"
            path = self.root / f"{name}.json"
            if not path.is_file():
                recorded = (args.output / args.version / f"{self.key}.json").stat().st_mtime
                elapsed = previous.get("elapsed_ms") or 0
                entered = recorded - elapsed / 1000
                check = previous.get("time_to_technical_check_ms")
                self.write(
                    name,
                    {
                        **previous,
                        "entered_at": entered,
                        "finished_at": recorded,
                        "clock_estimated": True,
                        "technical_check_at": entered + check / 1000
                        if previous["status"] == "complete" and check is not None
                        else None,
                    },
                )
        for path in self.suspensions.glob("*.json"):
            legacy = load(path)
            if legacy.get("attempt_id") or legacy.get("app_revision") != args.app_revision:
                continue
            name = f"legacy-suspension-{path.stem}"
            if not (self.root / f"{name}.json").is_file():
                self.write(
                    name,
                    {
                        **legacy,
                        "status": "suspended",
                        "entered_at": legacy["recorded_at"],
                        "finished_at": legacy["recorded_at"],
                        "clock_estimated": True,
                        # Former suspension evidence lacked the profile. Keep the
                        # observation and fail the cost gate instead of guessing.
                        "total_tokens": None,
                    },
                )

    def write(self, attempt: str, fields: dict) -> None:
        publish(self.root / f"{attempt}.json", {**fields, **self.identity, "attempt_id": attempt})

    def read(self) -> list[dict]:
        return [load(path) for path in self.root.glob("*.json")]

    def finalize(self, attempt: str, fields: dict) -> dict:
        self.write(attempt, fields)
        return attempt_totals(self.read())


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical(data) -> bytes:
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def mirror(root: Path, repo: str) -> Path:
    if not REPOSITORY.fullmatch(repo) or any(part in {".", ".."} for part in repo.split("/")):
        raise ValueError("Unexpected repository name")
    return root / (repo + ".git")


def git(repository: Path, *args: str, missing: bool = False) -> bytes:
    environment = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        [
            "git",
            "--git-dir",
            str(repository),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.quotePath=false",
            *args,
        ],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=180,
        check=False,
    )
    if result.returncode and not missing:
        raise ValueError(f"Bare mirror is missing an input for {repository.name} ({args[0]})")
    return result.stdout if not result.returncode else b""


def capture(case: dict, mirrors: Path, defaults: list[dict]):
    import yaml

    from mira.core.review_snapshot import ReviewSnapshot, parse_exclusions, parse_name_status
    from mira.core.review_surfaces import registered_web_files

    repository = mirror(mirrors, case["repository"])
    base, head = case["base"], case["head"]
    if git(repository, "rev-parse", "--is-bare-repository").strip() != b"true":
        raise ValueError("Pilot requires bare Git mirrors")
    merge_base = (
        case.get("merge_base") or git(repository, "merge-base", base, head).decode("ascii").strip()
    )
    policy_source = "none"
    policy = ()
    for name in (".mira.yaml", ".mira.yml"):
        entry = git(repository, "ls-tree", base, "--", name)
        if entry.startswith((b"100644 blob ", b"100755 blob ")):
            raw = git(repository, "show", f"{base}:{name}")
            policy = parse_exclusions(raw)
            if isinstance(data := yaml.safe_load(raw), dict) and "coverage" in data:
                policy_source = "repository"
            break
    if policy_source == "none" and defaults:
        policy_source = "deployment"
        policy = parse_exclusions(yaml.safe_dump({"coverage": {"exclude": defaults}}).encode())
    diff = (
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--full-index",
        "--find-renames",
        merge_base,
        head,
    )
    inventory = parse_name_status(git(repository, *diff, "--name-status", "-z"))
    snapshot = ReviewSnapshot("", inventory, policy, merge_base, policy_source)
    kept = {entry.path for entry in inventory if not snapshot.exclusion(entry)}
    removed = {
        path
        for entry in inventory
        if snapshot.exclusion(entry)
        for path in (entry.path, entry.previous_path)
        if path is not None and path not in kept
    }
    git_patch = git(
        repository, *diff, "--", *(f":(exclude,literal){path}" for path in sorted(removed))
    )
    consumers = {}
    for name, sha in case["consumer_heads"].items():
        consumer = mirror(mirrors, name)
        if git(consumer, "rev-parse", "--is-bare-repository").strip() != b"true":
            raise ValueError("Pilot requires bare Git mirrors for consumers")
        consumers[name] = git(consumer, "rev-parse", f"{sha}^{{tree}}").decode("ascii").strip()
    digest = sha256(
        canonical(
            {
                "repository": case["repository"],
                "base": base,
                "head": head,
                "merge_base": merge_base,
                "patch": sha256(git_patch),
                "inventory": [asdict(path) for path in inventory],
                "policy": policy,
                "consumers": consumers,
            }
        )
    )
    return ReviewSnapshot(
        git_patch.decode("utf-8", errors="replace"),
        inventory,
        policy,
        merge_base,
        policy_source,
        registered_web_files(git(repository, "ls-tree", "-rz", "--name-only", head)),
    ), digest


def _selected(cohort: dict, numbers: list[int] | None) -> list[dict]:
    rows = [case for case in cohort["cases"] if not numbers or case["pr"] in numbers]
    if not rows or (numbers and set(numbers) != {row["pr"] for row in rows}):
        raise ValueError("Requested PR is absent from the frozen cohort")
    return rows


def prepare_revisions(cases: list[dict], mirrors: Path) -> None:
    """Fetch only pinned git objects and only when explicitly invoked."""
    wanted: dict[str, set[str]] = {}
    for case in cases:
        wanted.setdefault(case["repository"], set()).update((case["base"], case["head"]))
        for repository, sha in case["consumer_heads"].items():
            wanted.setdefault(repository, set()).add(sha)
    for repository, refs in sorted(wanted.items()):
        directory = mirror(mirrors, repository)
        if not directory.exists():
            directory.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
            subprocess.run(["git", "init", "--bare", "--quiet", str(directory)], check=True)
        absent = [
            sha for sha in sorted(refs) if not git(directory, "cat-file", "-t", sha, missing=True)
        ]
        if absent:
            subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(directory),
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "credential.helper=",
                    "-c",
                    "credential.helper=!gh auth git-credential",
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--no-recurse-submodules",
                    f"https://github.com/{repository}.git",
                    *(f"{sha}:refs/pilot/{sha}" for sha in absent),
                ],
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                check=True,
                timeout=600,
            )


def local_provider(case: dict, mirrors: Path, entered: float, *, bot_name: str = "miracodeai"):
    from mira.models import PRInfo
    from mira.providers.base import BaseProvider

    class FrozenProvider(BaseProvider):
        def __init__(self):
            name = case["repository"]
            owner, repo = name.split("/")
            title = (
                git(mirror(mirrors, name), "show", "-s", "--format=%s", case["head"])
                .decode("utf-8", "replace")
                .strip()
            )
            self.info = PRInfo(
                title=title,
                description="",
                base_branch=case["base_ref"],
                head_branch=case["head"],
                url=f"https://github.com/{name}/pull/{case['pr']}",
                number=case["pr"],
                owner=owner,
                repo=repo,
                head_sha=case["head"],
                base_sha=case["base"],
            )
            self.refs = {name: {case["base"], case["head"]}}
            self.refs.update({repo: {sha} for repo, sha in case["consumer_heads"].items()})
            self.ocr_mirror = mirror(mirrors, name)
            self.snapshot = None
            self.digest = None
            self.comments: dict[int, str] = {}
            self.filed = []
            self.check_time = None
            self.check_conclusion = None

        def ocr_merge_base(self):
            if self.snapshot:
                return self.snapshot.merge_base
            return (
                case.get("merge_base")
                or git(self.ocr_mirror, "merge-base", case["base"], case["head"])
                .decode("ascii")
                .strip()
            )

        async def get_pr_info(self, url):
            if url != self.info.url:
                raise ValueError("Unexpected pilot PR identity")
            return self.info

        async def get_review_snapshot(self, pr_info, *, fallback_exclusions=None, archive=False):
            if pr_info.head_sha != case["head"] or pr_info.base_sha != case["base"]:
                raise ValueError("Unexpected pilot snapshot identity")
            self.snapshot, self.digest = await asyncio.to_thread(
                capture,
                case,
                mirrors,
                fallback_exclusions or [],
            )
            if archive:
                from mira.core.patch_archive import ArchivedPatch

                directory = Path(os.environ["MIRA_INDEX_DIR"])
                name = directory / "pilot-review-diff.gz"
                patch = self.snapshot.diff.encode("utf-8")
                with gzip.open(name, "wb", compresslevel=1) as stream:
                    stream.write(patch)
                return replace(self.snapshot, diff=ArchivedPatch(name, len(patch)))
            return self.snapshot

        async def get_pr_diff(self, pr_info):
            snapshot = await self.get_review_snapshot(pr_info)
            return snapshot.diff

        async def get_file_content(self, pr_info, path, ref):
            repository = f"{pr_info.owner}/{pr_info.repo}"
            aliases = {case["base_ref"]: case["base"], self.info.head_branch: case["head"]}
            if repository == case["repository"]:
                ref = aliases.get(ref, ref)
            if ref not in self.refs.get(repository, ()):
                raise ValueError("Unpinned source read")
            return (
                await asyncio.to_thread(
                    git, mirror(mirrors, repository), "show", f"{ref}:{path}", missing=True
                )
            ).decode("utf-8", "replace")

        async def get_repo_tree(self, pr_info, ref):
            repository = f"{pr_info.owner}/{pr_info.repo}"
            if repository == case["repository"] and ref == case["base_ref"]:
                ref = case["base"]
            if ref not in self.refs.get(repository, ()):
                raise ValueError("Unpinned tree read")
            paths = await asyncio.to_thread(
                git, mirror(mirrors, repository), "ls-tree", "-r", "--name-only", "-z", ref
            )
            return paths.decode("utf-8", "replace").split("\0")[:-1]

        async def get_default_head(self, owner, repo):
            return case["consumer_heads"][f"{owner}/{repo}"]

        async def find_consumer_uses(
            self, owner, repo, sha, package, symbols, *, exclude=(), ignored_path=None
        ):
            from mira.core.symbol_consumers import consumer_uses

            repository = f"{owner}/{repo}"
            same_repository = repository == case["repository"] and sha == case["head"]
            if not same_repository and case["consumer_heads"].get(repository) != sha:
                raise ValueError("Unpinned consumer lookup")
            target = Path(os.environ["MIRA_INDEX_DIR"]) / "_consumer_objects"
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
            location = target / sha256(f"{repository}@{sha}".casefold().encode())
            with suppress(FileExistsError):
                location.symlink_to(mirror(mirrors, repository).resolve(), target_is_directory=True)
            return await asyncio.to_thread(
                consumer_uses,
                owner,
                repo,
                sha,
                "",
                package,
                symbols,
                exclude=exclude,
                ignored_path=ignored_path,
            )

        async def start_check_run(self, pr_info, **kwargs):
            return 1

        async def finish_check_run(self, pr_info, run_id, conclusion, **kwargs):
            if self.check_time is None:
                self.check_time = int((time.monotonic() - entered) * 1000)
                self.check_conclusion = conclusion

        async def post_review(self, pr_info, result, bot_name="miracodeai"):
            self.filed = list(result.comments)
            return list(range(100, 100 + len(self.filed)))

        async def post_comment(self, pr_info, body):
            key = len(self.comments) + 1
            self.comments[key] = body
            return key

        async def find_bot_comment(self, pr_info, marker):
            return next((key for key, text in self.comments.items() if marker in text), None)

        async def update_comment(self, pr_info, comment_id, body):
            self.comments[comment_id] = body

        async def edit_audit_comment(
            self, pr_info, comment_id, rewrite, *, expected_author="", can_publish=None
        ):
            if (
                (pr_info.owner.casefold(), pr_info.repo.casefold(), pr_info.number)
                != (self.info.owner.casefold(), self.info.repo.casefold(), self.info.number)
                or comment_id not in self.comments
                or expected_author
                and expected_author.casefold().removesuffix("[bot]")
                != bot_name.casefold().removesuffix("[bot]")
            ):
                return False
            body = self.comments[comment_id]
            updated = rewrite(body)
            if updated is None:
                return False
            if updated != body:
                if can_publish is not None:
                    if (pr_info.base_sha, pr_info.head_sha) != (
                        self.info.base_sha,
                        self.info.head_sha,
                    ):
                        return None
                    if not can_publish():
                        return False
                self.comments[comment_id] = updated
            return True

        async def resolve_outdated_review_threads(self, pr_info):
            return 0

    return FrozenProvider()


@asynccontextmanager
async def production_priority(store, poll_seconds: float = 3):
    """Yield the pilot session even when a new push is still being debounced."""
    owner = asyncio.current_task()

    async def busy():
        pressure = await asyncio.to_thread(store.queue_pressure)
        if any(pressure.values()):
            store.pause = {"reason": "production_activity"}
            return True
        return False

    async def monitor():
        while True:
            await asyncio.sleep(poll_seconds)
            if await busy():
                owner.cancel()
                return

    if await busy():
        raise PilotPaused()
    guard = asyncio.create_task(monitor())
    try:
        yield
    finally:
        guard.cancel()
        await asyncio.gather(guard, return_exceptions=True)


def managed_runtime(args, shared_database: str | None):
    from mira.ai.credentials import CredentialBroker
    from mira.ai.runtime import AIRuntime
    from mira.ai.store import AIStore
    from mira.dashboard.db import AppDatabase

    if shared_database is None:
        database = AppDatabase(f"sqlite:///{args.managed_state.resolve()}")
        runtime = AIRuntime(AIStore(database))
        if not runtime.managed():
            raise ValueError("The isolated pilot session is not managed")
        return runtime, None

    from types import SimpleNamespace

    class BrokerStore(AIStore):
        def __init__(self):
            # The managed Railway schema already exists. Skip initialization so all
            # review, queue, index and trace writes remain on scratch storage.
            self.db = SimpleNamespace(_backend="postgres", _url=shared_database)
            self.root = Path("/data/mira/ai-private")
            self.overlay: dict = {}
            self.pause: dict | None = None
            self.quota_hints: list[dict] = []
            self.production_yield_ms = 0

        def state(self, key, default=None):
            if key in self.overlay:
                live = super().state(key, default)
                local = self.overlay[key]
                if key.startswith("quota:") and isinstance(live, dict):
                    return max((local, live), key=lambda item: item.get("until", 0))
                return local
            return super().state(key, default)

        def set_state(self, key, value):
            self.overlay[key] = value

        def save_run(self, run):
            raise RuntimeError("Pilot inference telemetry must remain in scratch storage")

        def rows(self, statement, args=()):
            with self.transaction() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(self.sql(statement), args)
                return cursor.fetchall()

        def queue_pressure(self):
            now = time.time()
            grouped = dict(
                self.rows(
                    "SELECT CASE WHEN status='pending' AND next_attempt_at<=? THEN 'claimable' "
                    "WHEN status='pending' THEN 'deferred' ELSE status END AS activity, COUNT(*) "
                    "FROM mira_review_jobs WHERE status IN ('pending','running','cancelling') "
                    "GROUP BY activity",
                    (now,),
                )
            )
            return {
                "claimable": grouped.get("claimable", 0),
                "running": grouped.get("running", 0),
                "cancelling": grouped.get("cancelling", 0),
                "deferred": grouped.get("deferred", 0),
            }

        def quota_pause(self):
            latest = sorted(
                point
                for item in self.quota_hints
                if (point := item.get("reset_at") or item.get("retry_at")) is not None
            )
            self.pause = {
                "reason": "provider_quota",
                "retry_at_epoch": latest[0] if latest else None,
            }

    class YieldingBroker(CredentialBroker):
        async def health(self, credential_id, status):
            # OAuth token renewal is handled by the real parent broker; pilot
            # diagnostics never change production credential health.
            return

        @asynccontextmanager
        async def provider(
            self, connection, config, credential_id=None, *, parallel_slot=None, wait=True
        ):
            from mira.ai.runtime import classify

            try:
                options = {"parallel_slot": parallel_slot} if parallel_slot is not None else {}
                if not wait:
                    options["wait"] = False
                async with (
                    production_priority(self.store),
                    super().provider(connection, config, credential_id, **options) as provider,
                ):
                    yield provider
            except Exception as error:
                if classify(error)[0] == "quota":
                    cursor = error
                    visited = set()
                    while cursor is not None and id(cursor) not in visited:
                        visited.add(id(cursor))
                        self.store.quota_hints.append(
                            {
                                "retry_at": getattr(cursor, "retry_at", None),
                                "reset_at": getattr(cursor, "reset_at", None),
                            }
                        )
                        cursor = cursor.__cause__ or cursor.__context__
                raise

    store = BrokerStore()
    if not (store.root / "vault.key").is_file() or store.state("mode") != "managed":
        raise ValueError("Railway managed broker is unavailable")
    runtime = AIRuntime(store)
    runtime.broker = YieldingBroker(store)
    return runtime, store


def historical_queue(store, case: dict) -> float | None:
    owner, repo = case["repository"].split("/")
    rows = store.rows(
        "SELECT j.created_at, a.created_at FROM mira_review_jobs j "
        "JOIN ai_runs a ON a.job_id = CAST(j.id AS TEXT) "
        "WHERE j.owner=? AND j.repo=? AND j.pr_number=? AND j.head_sha=? "
        "AND a.id LIKE ? AND j.created_at > 0 AND a.created_at >= j.created_at "
        "ORDER BY a.created_at LIMIT 1",
        (owner, repo, case["pr"], case["head"], "audit:%:1:%"),
    )
    return rows[0][1] - rows[0][0] if rows else None


def usage_total(runs: dict) -> tuple[int | None, int]:
    steps = [
        step
        for run in runs.values()
        for step in run["steps"]
        if step.get("result") == "success" or step.get("inference_ms", 0) > 0 or step.get("usage")
    ]
    if any(
        not all(
            type((step.get("usage") or {}).get(k)) is int
            for k in ("prompt_tokens", "completion_tokens")
        )
        or step.get("refresh_attempted")
        for step in steps
    ):
        return None, len(steps)
    return sum(
        step["usage"]["prompt_tokens"] + step["usage"]["completion_tokens"] for step in steps
    ), len(steps)


def narrative_usage(narrative_calls):
    costs = [call["tokens"] for call in narrative_calls]
    return sum(costs) if all(value is not None for value in costs) else None


def report_pause(
    ledger,
    attempt,
    entered_at,
    started,
    paused,
    trace=None,
    narrative_calls=(),
    technical=None,
    yield_ms=0,
):
    main, calls = usage_total(trace.runs) if trace else (0, 0)
    background = narrative_usage(narrative_calls)
    total = main + background if main is not None and background is not None else None
    report = {
        **paused,
        **ledger.identity,
        "attempt_id": attempt,
        "status": "suspended",
        "entered_at": entered_at,
        "finished_at": time.time(),
        "recorded_at": time.time(),
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "technical_check_at": (technical or {}).get("technical_check_at"),
        "total_tokens": total,
        "background_tokens": background,
        "review_calls": calls,
        "background_attempts": narrative_calls,
        "production_yield_ms": yield_ms,
        "technical_result": technical,
        "trace": trace.snapshot() if trace else None,
    }
    ledger.write(attempt, report)
    publish(ledger.suspensions / f"{attempt}.json", report)
    print(
        json.dumps(
            {
                key: value
                for key, value in report.items()
                if key not in {"trace", "background_attempts", "technical_result"}
            },
            ensure_ascii=True,
        ),
        flush=True,
    )


def technical_result(provider, result, entered_at):
    from mira.core.diff_parser import parse_diff

    manifest = (result.coverage_manifest if result else None) or {}
    captured = provider.snapshot
    eligible = set()
    if captured is not None:
        binary = {file.path for file in parse_diff(captured.diff).files if file.is_binary}
        eligible = {file.path for file in captured.paths if not captured.exclusion(file)} - binary
    expected_paths = {file.path for file in captured.paths} if captured else set()
    usable = result is not None and not result.all_chunks_failed and provider.check_time is not None
    verified = bool(
        usable
        and not (
            result.failed_chunks
            or result.security_failures
            or result.dependency_failures
            or getattr(result, "verification_pending", False)
            or manifest.get("related_pending")
        )
        and manifest.get("complete") is True
    )
    return {
        "has_result": usable,
        "checkpointable": verified,
        "input_digest": provider.digest,
        "effective_check": provider.check_conclusion,
        "technical_check_at": entered_at + provider.check_time / 1000 if verified else None,
        "check_attempt_duration_ms": provider.check_time,
        "comments": [
            {key: getattr(comment, key) for key in ("path", "line", "body", "title")}
            for comment in provider.filed
        ],
        "inventory_complete": manifest.get("inventory_complete") is True
        and {row["path"] for row in manifest["files"]} == expected_paths,
        "merge_base": captured.merge_base if captured else None,
        "eligible": sorted(eligible),
        "reviewed": [
            row["path"] for row in manifest.get("files", []) if row["status"] == "reviewed"
        ],
        "coverage": manifest.get("files", []),
        "related_context": manifest.get("related_context", []),
    }


def managed_profile(runtime):
    from mira.ai.models import FlowInput
    from mira.ai.runtime import quota_key

    flows = runtime.snapshot()
    profile = {}
    for scenario in ("review", "indexing", "security", "walkthrough"):
        flow = flows.get(scenario)
        if not flow:
            raise ValueError(f"Missing managed scenario: {scenario}")
        nodes = FlowInput.model_validate({key: flow[key] for key in ("name", "nodes", "edges")})
        routes = []
        for node in nodes.ordered_nodes():
            connection = runtime.store.connection(node.connection_id)
            active = connection["active_credential"]
            credential = runtime.store.credential_metadata(active) if active else {}
            quota = runtime.store.state(
                f"quota:{active}:{quota_key(connection['provider'], node.model)}", {}
            )
            routes.append(
                {
                    "provider": connection["provider"],
                    "model": node.model,
                    "reasoning": node.reasoning_effort,
                    "enabled": connection["enabled"],
                    "health": credential.get("status"),
                    "quota_until": quota.get("until")
                    if quota.get("until", 0) > time.time()
                    else None,
                }
            )
        profile[scenario] = routes
    return profile


def managed_quota_block(profile):
    blocked = {}
    for scenario, routes in profile.items():
        enabled = [route for route in routes if route["enabled"] and route["health"] == "ready"]
        if enabled and all(route["quota_until"] is not None for route in enabled):
            blocked[scenario] = min(route["quota_until"] for route in enabled)
    if blocked:
        return {
            "reason": "provider_quota",
            "retry_at_epoch": max(blocked.values()),
            "source": "managed_quota_state",
            "blocked_scenarios": blocked,
        }
    return None


async def finish_narrative(
    store, runtime, snapshot, writer, provider, config, case_key: str, calls, shared_store
):
    if not hasattr(store, "claim_review_report"):
        return
    from mira.ai.runtime import FlowProvider
    from mira.core.report_delivery import ReportMeter, attempt_report_delivery
    from mira.dashboard.models_config import llm_config_for

    while True:
        claim = await asyncio.to_thread(store.claim_review_report)
        if claim is None:
            pending = store.rows(
                "SELECT next_attempt_at FROM ai_review_reports WHERE status='pending' ORDER BY next_attempt_at LIMIT 1"
            )
            if not pending:
                break
            await asyncio.sleep(max(0.05, pending[0][0] - time.time()))
            continue
        job_id, attempt, report = claim
        meter = ReportMeter(writer)
        llm = FlowProvider(
            runtime, llm_config_for("walkthrough", config.llm), "walkthrough", snapshot
        )
        llm.shared.update(
            audit_trace=meter,
            adaptive_audit=True,
            background=True,
            job_id=str(job_id),
            pr_key=case_key,
        )
        try:
            await attempt_report_delivery(store, job_id, attempt, report, provider, llm, meter)
        finally:
            total, count = usage_total(meter.runs)
            calls.append({"attempt": attempt, "tokens": total, "calls": count})
        if shared_store is not None and any(
            run.get("status") != "success"
            and any(step.get("cause") == "quota" for step in run["steps"])
            for run in meter.runs.values()
        ):
            shared_store.quota_pause()
            raise PilotPaused()


def register_review_repositories(database, case: dict) -> None:
    for name in [case["repository"], *case["consumer_heads"]]:
        owner, repo = name.split("/")
        database.register_repo(owner, repo, installation_id=1)
        database.set_repo_visibility(owner, repo, True)
        database.set_repo_status(owner, repo, "ready")


async def replay(args, cohort: dict, shared_database: str | None, work: Path) -> None:
    from unittest.mock import patch

    from scripts.review_pilot_ocr import CHECKOUT_CONTRACT, FrozenOCRDelegation, evidence

    from mira.ai.api import get_store
    from mira.ai.audit import AuditWriter, ReviewTrace
    from mira.ai.runtime import FlowProvider
    from mira.config import load_config
    from mira.core.engine import ReviewEngine
    from mira.dashboard import api as dashboard
    from mira.dashboard.db import AppDatabase
    from mira.dashboard.models_config import llm_config_for

    config_file = args.config.read_bytes()
    config = load_config(args.config, trust_execution_settings=True)
    config.review.auto_resolve_conversations = False
    config.review.full_revalidation_on_synchronize = True
    config.review.exact_coverage = True
    # OSV's live registry and concurrent open PRs cannot be frozen with a diff.
    # Keep deterministic secret scanning and the normal model review/security passes.
    config.review.osv_scan = False
    config.review.overlap.enabled = False
    if hasattr(config.review, "adaptive_audit"):
        config.review.adaptive_audit = args.version == "candidate"
    elif args.version == "candidate":
        raise ValueError("Candidate source does not expose adaptive audit")
    runtime, shared_store = managed_runtime(args, shared_database)
    runtime.codex_parallel_requests = getattr(config.review, "codex_parallel_requests", 1)
    # Older frozen baselines predate account routing. Newer versions also
    # enforce an account-wide ceiling across all credential aliases.
    if hasattr(runtime, "account_router"):
        runtime.account_router.codex_slots = runtime.codex_parallel_requests
    snapshot = runtime.snapshot()
    required = {"review", "indexing", "security", "walkthrough"}
    if not required.issubset(snapshot):
        raise ValueError("Managed MIRA is missing required scenario assignments")
    connection_ids = {node["connection_id"] for flow in snapshot.values() for node in flow["nodes"]}
    sessions = {
        key: runtime.store.connection(key)["active_credential"] for key in sorted(connection_ids)
    }
    # Include topology and assigned model settings in the digest, never credential values.
    profile = sha256(
        canonical(
            {
                "configuration": sha256(config_file),
                "flows": snapshot,
                "session_fingerprint": sha256(canonical(sessions)),
                "ocr": {
                    "checkout": CHECKOUT_CONTRACT,
                    "binary": sha256(Path(config.review.ocr_command).read_bytes()),
                    "rules": sha256(Path(config.review.ocr_rule_path).read_bytes())
                    if config.review.ocr_rule_path
                    else None,
                }
                if config.review.ocr_delegation
                else None,
                "environment": args.environment_label,
            }
        )
    )
    for case in _selected(cohort, args.pr):
        identifier = case_id(case)
        key = sha256(identifier.encode())
        output = args.output / args.version / (key + ".json")
        previous = load(output) if output.is_file() else None
        if previous and (
            previous["profile_digest"] != profile or previous["app_revision"] != args.app_revision
        ):
            raise ValueError("Previous result used a different app revision or profile")
        ledger = PilotAttempts(args, case, profile, previous)
        if previous and (previous["status"] == "complete" or not args.retry_incomplete):
            totals = attempt_totals(ledger.read())
            publish(output, {**previous, **totals})
            continue

        entered = time.monotonic()
        entered_at = time.time()
        attempt = str(time.time_ns())
        ledger.write(attempt, {"status": "started", "entered_at": entered_at})
        scratch = args.output / "scratch" / args.version / key / profile / ledger.application_key
        checkpoint = scratch / "technical.private.json"
        saved = load(checkpoint) if checkpoint.is_file() else None
        if shared_store is not None:
            shared_store.pause = None
            shared_store.quota_hints.clear()
            shared_store.production_yield_ms = 0
            routes = managed_profile(runtime)
            phases = {"walkthrough"} if saved else {"review", "indexing", "security"}
            if quota := managed_quota_block(
                {key: value for key, value in routes.items() if key in phases}
            ):
                report_pause(ledger, attempt, entered_at, entered, quota)
                raise PilotPaused()
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        index_root = work / attempt
        index_root.mkdir(mode=0o700)
        os.environ["MIRA_INDEX_DIR"] = str(index_root)
        database = AppDatabase(str(scratch / "_app.db"))
        previous_db = dashboard._app_db
        dashboard._app_db = database
        store = get_store(database)
        writer = AuditWriter(store)
        try:
            job_id = int(key[:15], 16)
            trace = ReviewTrace(writer, job_id, len(ledger.read()), 1)
            provider = local_provider(case, args.mirrors, entered)
            llm = FlowProvider(runtime, llm_config_for("review", config.llm), "review", snapshot)
            llm.shared.update(
                audit_trace=trace,
                job_id=str(job_id),
                worker=1,
                pr_key=identifier,
                adaptive_audit=args.version == "candidate",
            )
            register_review_repositories(database, case)
            engine = ReviewEngine(
                config=config,
                llm=llm,
                provider=provider,
                trace=trace,
                **({"installation_id": 1} if args.version == "candidate" else {}),
                indexing_llm=llm.for_scenario("indexing"),
                security_llm=llm.for_scenario("security"),
                resume_checkpoints=True,
            )
            result = error = None
            technical = {}
            narrative_calls = []
            try:
                if saved:
                    technical = saved["technical"]
                    provider.comments = {int(key): body for key, body in saved["comments"].items()}
                    if hasattr(store, "recover_review_reports"):
                        await asyncio.to_thread(store.recover_review_reports)
                else:
                    # The engine imports the planner lazily. The override is
                    # scoped to this replay and delegates all real OCR work.
                    with patch("mira.ocr_delegation.OpenCodeReviewDelegation", FrozenOCRDelegation):
                        result = await engine.review_pr(provider.info.url, pr_info=provider.info)
                    technical = technical_result(provider, result, entered_at)
                    technical["ocr"] = evidence(
                        getattr(engine, "_ocr_plan", None),
                        expected=config.review.ocr_delegation,
                        merge_base=technical["merge_base"],
                    )
                    if technical["checkpointable"]:
                        publish(checkpoint, {"technical": technical, "comments": provider.comments})
                        ledger.write(
                            attempt,
                            {
                                "status": "started",
                                "entered_at": entered_at,
                                "technical_check_at": technical["technical_check_at"],
                            },
                        )
                await finish_narrative(
                    store,
                    runtime,
                    snapshot,
                    writer,
                    provider,
                    config,
                    identifier,
                    narrative_calls,
                    shared_store,
                )
            except asyncio.CancelledError:
                if shared_store is None or shared_store.pause is None:
                    raise
                await engine.cancel_background_tasks()
            except Exception as exc:
                error = type(exc).__name__
                await engine.cancel_background_tasks()
            finally:
                trace.finish(
                    "cancelled"
                    if shared_store and shared_store.pause
                    else "failed"
                    if error
                    else "completed"
                )

            if not technical:
                technical = technical_result(provider, result, entered_at)
                technical["ocr"] = evidence(
                    getattr(engine, "_ocr_plan", None),
                    expected=config.review.ocr_delegation,
                    merge_base=technical["merge_base"],
                )
            if shared_store is not None and shared_store.pause is None:
                quota_steps = any(
                    step.get("cause") == "quota"
                    for run in trace.runs.values()
                    for step in run["steps"]
                )
                if quota_steps and (error or not technical["checkpointable"]):
                    shared_store.quota_pause()
            yield_ms = shared_store.production_yield_ms if shared_store is not None else 0
            if shared_store is not None and shared_store.pause is not None:
                report_pause(
                    ledger,
                    attempt,
                    entered_at,
                    entered,
                    shared_store.pause,
                    trace,
                    narrative_calls,
                    technical if technical["checkpointable"] else None,
                    yield_ms,
                )
                raise PilotPaused()

            main_total, main_calls = usage_total(trace.runs)
            narrative_tokens = narrative_usage(narrative_calls)
            total = (
                main_total + narrative_tokens
                if main_total is not None and narrative_tokens is not None
                else None
            )
            finished = bool(technical.get("checkpointable") and error is None)
            status = "complete" if finished else "incomplete"
            telemetry = {
                "entered_at": entered_at,
                "finished_at": time.time(),
                "elapsed_ms": round((time.monotonic() - entered) * 1000),
                "technical_check_at": technical["technical_check_at"] if not saved else None,
                "status": status,
                "error": error,
                "effective_check": technical["effective_check"],
                "total_tokens": total,
                "background_tokens": narrative_tokens,
                "review_calls": main_calls,
                "background_attempts": narrative_calls,
                "production_yield_ms": yield_ms,
                "trace": trace.snapshot(),
            }
            totals = ledger.finalize(attempt, {**technical, **telemetry})
            report = {
                **ledger.identity,
                **technical,
                **telemetry,
                **totals,
                "base": case["base"],
                "head": case["head"],
                "consumer_heads": case["consumer_heads"],
                "latest_attempt": attempt,
                "latest_attempt_elapsed_ms": telemetry["elapsed_ms"],
                "historical_queue_age_seconds": await asyncio.to_thread(
                    historical_queue, shared_store, case
                )
                if shared_store is not None
                else None,
            }
            publish(output, report)
            print(f"{args.version} {case['pr']} {status}", flush=True)
            if shared_store is not None and (
                not finished or (totals["review_calls"] == 0 and technical["eligible"])
            ):
                raise RuntimeError(
                    "Pilot stopped after an incomplete case to protect live provider capacity"
                )
        finally:
            await writer.close()
            dashboard._app_db = previous_db
            database._sqlite_conn.close()


def _positive_id(value: str) -> int:
    result = int(value)
    if result < 1:
        raise ValueError("PR number must be positive")
    return result


def balanced_order(cases: list[dict]) -> list[dict]:
    groups = [
        [row for row in cases if row["repository"].endswith("/gannar-monorepo")],
        [row for row in cases if not row["repository"].endswith("/gannar-monorepo")],
    ]
    order = []
    for index in range(max(map(len, groups), default=0)):
        for group, rows in enumerate(groups):
            if index < len(rows):
                first = (index + group) % 2
                order.append(
                    {
                        "pr": rows[index]["pr"],
                        "case": case_id(rows[index]),
                        "arms": [VERSIONS[first], VERSIONS[1 - first]],
                    }
                )
    return order


def run_pairs(args, cohort):
    plan = balanced_order(_selected(cohort, args.pr))
    if args.plan_only:
        print(json.dumps(plan, ensure_ascii=True))
        return
    apps = {
        "baseline": (args.baseline_src, args.baseline_revision),
        "candidate": (args.candidate_src, args.candidate_revision),
    }
    for src, _ in apps.values():
        if not (src / "mira/__init__.py").is_file():
            raise ValueError("Each --*-src must point at a MIRA src directory")
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--cohort",
        str(args.cohort),
        "replay",
    ]
    common = [
        "--mirrors",
        str(args.mirrors),
        "--config",
        str(args.config),
        "--output",
        str(args.output),
        "--environment-label",
        args.environment_label,
    ]
    common += (
        ["--shared-broker"] if args.shared_broker else ["--managed-state", str(args.managed_state)]
    )
    if args.retry_incomplete:
        common.append("--retry-incomplete")
    for completed, item in enumerate(plan):
        for version in item["arms"]:
            src, revision = apps[version]
            outcome = subprocess.run(
                [
                    *command,
                    *common,
                    "--version",
                    version,
                    "--app-revision",
                    revision,
                    "--pr",
                    str(item["pr"]),
                ],
                env={**os.environ, "PYTHONPATH": str(src.resolve())},
                check=False,
            )
            if outcome.returncode:
                print(f"Completed pilot pairs before stopping: {completed}/{len(plan)}", flush=True)
                raise SystemExit(outcome.returncode)


def preflight(args, shared_database):
    import stat

    import yaml

    import mira
    from mira.config import ReviewConfig

    raw = args.config.read_bytes()
    config = yaml.safe_load(raw)
    ocr = Path(config.get("review", {}).get("ocr_command", "/usr/local/bin/ocr"))
    runtime, store = managed_runtime(args, shared_database)
    print(
        json.dumps(
            {
                "application_source": mira.__file__,
                "adaptive_audit_supported": "adaptive_audit" in ReviewConfig.model_fields,
                "config_path": str(args.config.resolve()),
                "config_sha256": sha256(raw),
                "ocr_installed": ocr.is_file(),
                "shared": store is not None,
                "vault_key_mode": oct(
                    stat.S_IMODE((runtime.store.root / "vault.key").stat().st_mode)
                ),
                "scenario_order": managed_profile(runtime),
                "queue": store.queue_pressure() if store else None,
            },
            ensure_ascii=True,
        )
    )


def write_blind_markdown(path, bundle):
    lines = [
        "# Blind review of MIRA findings",
        "",
        "Observations are numbered from zero. Record the review ID and observation number with each decision.",
        "",
    ]
    for card in sorted(bundle["cards"], key=lambda row: row["case"]):
        lines.extend([f"## Case {card['case']} · Review {card['run']}", ""])
        if not card["observations"]:
            lines.extend(["No observations.", ""])
        for index, item in enumerate(card["observations"]):
            title = " ".join((item.get("title") or "").split())
            source = f"{item.get('path')}:{item.get('line')}".replace("\x60", "'")
            lines.extend([f"### Observation {index} · {title}", "", f"\x60{source}\x60", ""])
            lines.extend("> " + line for line in (item.get("body") or "").splitlines())
            lines.append("")
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as file:
        file.write("\n".join(lines) + "\n")
        name = file.name
    Path(name).replace(path)


def scored_results(output: Path) -> list[dict]:
    results = []
    for version in VERSIONS:
        for path in sorted((output / version).glob("*.json")):
            run = load(path)
            root = (
                output
                / "attempts"
                / version
                / path.stem
                / run["profile_digest"]
                / sha256(run["app_revision"].encode())
            )
            attempts = [load(item) for item in root.glob("*.json")]
            totals = (
                attempt_totals(attempts)
                if attempts
                else {
                    "total_tokens": None,
                    "time_to_technical_check_ms": None,
                    "elapsed_ms": None,
                }
            )
            results.append({**run, **totals})
    return results


async def preview_ocr(args, cohort) -> bool:
    import yaml
    from scripts.review_pilot_ocr import evidence, planner

    from mira.config import ReviewConfig

    review = ReviewConfig.model_validate(yaml.safe_load(args.config.read_bytes())["review"])
    valid = True
    for case in _selected(cohort, args.pr):
        provider = local_provider(case, args.mirrors, time.monotonic())
        snapshot = await provider.get_review_snapshot(
            provider.info, fallback_exclusions=review.coverage_defaults.get(case["repository"])
        )
        plan = (
            await planner(review).prepare(provider, provider.info)
            if review.ocr_delegation
            else None
        )
        report = evidence(plan, expected=review.ocr_delegation, merge_base=snapshot.merge_base)
        print(
            json.dumps(
                {"case": case_id(case), "head": case["head"], "ocr": report}, ensure_ascii=True
            )
        )
        valid &= report["status"] == ("used" if review.ocr_delegation else "disabled")
    return valid


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cohort", type=Path, default=ROOT / "tests/benchmarks/private/review-latency-cohort.json"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("freeze", "replay", "paired", "preflight", "ocr-preview"):
        options = commands.add_parser(command)
        if command != "preflight":
            options.add_argument("--mirrors", type=Path, required=True)
            options.add_argument("--pr", type=_positive_id, action="append")
        if command == "freeze":
            options.add_argument(
                "--fetch", action="store_true", help="Fetch missing pinned Git objects using gh"
            )
            continue
        if command == "ocr-preview":
            options.add_argument("--config", type=Path, required=True)
            continue
        if command == "replay":
            options.add_argument("--version", choices=VERSIONS, required=True)
            options.add_argument("--app-revision", required=True)
        elif command == "paired":
            for version in VERSIONS:
                options.add_argument(f"--{version}-src", type=Path, required=True)
                options.add_argument(f"--{version}-revision", required=True)
            options.add_argument("--plan-only", action="store_true")
        if command != "preflight":
            options.add_argument("--environment-label", required=True)
            options.add_argument("--output", type=Path, required=True)
            options.add_argument("--retry-incomplete", action="store_true")
        options.add_argument("--config", type=Path, required=True)
        broker = options.add_mutually_exclusive_group(required=True)
        broker.add_argument(
            "--managed-state", type=Path, help="Path to an isolated managed MIRA SQLite store"
        )
        broker.add_argument(
            "--shared-broker",
            action="store_true",
            help="Railway only: use the native managed provider while the live review queue is idle",
        )
    for command in ("blind", "score"):
        options = commands.add_parser(command)
        options.add_argument("--output", type=Path, required=True)
        options.add_argument(
            "--review-forms", type=Path, help="Separate directory for the blind adjudication files"
        )
        if command == "score":
            options.add_argument("--adjudication", type=Path, required=True)
    args = parser.parse_args()
    cohort = load(args.cohort)
    validate_cohort(cohort)
    if args.command == "freeze":
        cases = _selected(cohort, args.pr)
        if args.fetch:
            prepare_revisions(cases, args.mirrors)
        for case in cases:
            snap, digest = capture(case, args.mirrors, [])
            print(f"{case['pr']}: {len(snap.paths)} changed paths; {digest}")
        return
    if args.command == "paired":
        run_pairs(args, cohort)
        return
    if args.command == "ocr-preview":
        if not asyncio.run(preview_ocr(args, cohort)):
            raise SystemExit(1)
        return
    if args.command in {"replay", "preflight"}:
        shared_database = os.environ.pop("DATABASE_URL", None)
        if args.shared_broker:
            if (
                not os.getenv("RAILWAY_DEPLOYMENT_ID")
                or not shared_database
                or not shared_database.startswith(("postgresql://", "postgres://"))
            ):
                parser.error(
                    "--shared-broker must run inside the Railway service with its managed PostgreSQL"
                )
        else:
            shared_database = None
            if not args.managed_state.is_file():
                parser.error("--managed-state must be an existing isolated SQLite database")
        for key in ("ADMIN_PASSWORD", "MIRA_PUBLIC_ORIGIN", "RAILWAY_PUBLIC_DOMAIN"):
            os.environ.pop(key, None)
        if args.command == "preflight":
            preflight(args, shared_database)
            return
        with tempfile.TemporaryDirectory(prefix="mira-review-pilot-") as folder:
            work = Path(folder)
            os.environ["MIRA_INDEX_DIR"] = str(work / "bootstrap")
            try:
                asyncio.run(replay(args, cohort, shared_database, work))
            except PilotPaused:
                raise SystemExit(PILOT_PAUSED_EXIT) from None
        return
    results = scored_results(args.output)
    forms = args.review_forms or args.output
    if args.command == "blind":
        private_key = forms / "blind-key.private.json"
        if private_key.exists():
            parser.error("Blind key already exists; use a separate output directory to regenerate")
        bundle, key = blind_bundle(cohort, results)
        if not bundle["cards"]:
            parser.error("At least one complete control pair is required for blind adjudication")
        publish(private_key, key)
        publish(forms / "blind-review.json", bundle)
        publish(forms / "blind-context.private.json", key["cases"])
        publish(forms / "adjudication.template.json", bundle["adjudication_template"])
        write_blind_markdown(forms / "blind-review.md", bundle)
    else:
        key = load(forms / "blind-key.private.json")
        publish(forms / "score.json", evaluate(cohort, results, key, load(args.adjudication)))


if __name__ == "__main__":
    main()
