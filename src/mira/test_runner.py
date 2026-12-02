"""On-demand Gannar quality runs on an isolated CodeBuild project."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from threading import BoundedSemaphore
from typing import Any

from mira.ci_snapshot import prepare_snapshot
from mira.platforms.github.pr_target import PullTarget

REPOSITORY = "sport-enlace-sas/gannar-monorepo"
_SNAPSHOT_SLOT = BoundedSemaphore(1)


class TestRunnerError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class TestRunner:
    __test__ = False

    def __init__(self, client: Any, project: str, s3: Any, bucket: str) -> None:
        self.client = client
        self.project = project
        self.s3 = s3
        self.bucket = bucket

    @classmethod
    def configured(cls) -> TestRunner | None:
        project = os.environ.get("MIRA_CI_CODEBUILD_PROJECT", "").strip()
        bucket = os.environ.get("MIRA_CI_SOURCE_BUCKET", "").strip()
        if not project or not bucket:
            return None
        import boto3
        from botocore.config import Config

        region = os.environ.get("MIRA_CI_AWS_REGION", "us-east-1")
        cfg = Config(connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 2})
        key = os.environ.get("MIRA_CI_AWS_ACCESS_KEY_ID")
        secret = os.environ.get("MIRA_CI_AWS_SECRET_ACCESS_KEY")
        if bool(key) != bool(secret):
            raise TestRunnerError("Faltan credenciales del ejecutor de tests")
        session = boto3.Session(
            aws_access_key_id=key,
            aws_secret_access_key=secret,
            aws_session_token=os.environ.get("MIRA_CI_AWS_SESSION_TOKEN"),
            region_name=region,
        )
        return cls(
            session.client("codebuild", config=cfg),
            project,
            session.client("s3", config=cfg),
            bucket,
        )

    def start(
        self, target: PullTarget, request_id: str, suite: str, actor: str, token: str
    ) -> dict:
        if f"{target.owner}/{target.repo}".lower() != REPOSITORY:
            raise TestRunnerError("Este ejecutor está configurado para Gannar", 409)
        if target.draft:
            raise TestRunnerError("Los tests internos requieren un PR fuera de borrador", 409)
        if target.base_ref not in {"dev", "main"}:
            raise TestRunnerError("Los tests internos están configurados para dev y main", 409)

        from botocore.exceptions import BotoCoreError, ClientError

        if not _SNAPSHOT_SLOT.acquire(blocking=False):
            raise TestRunnerError("Se está preparando otro snapshot. Inténtalo más tarde.", 409)
        try:
            key = prepare_snapshot(self.s3, self.bucket, target, token)
        except (BotoCoreError, ClientError, OSError, subprocess.SubprocessError) as exc:
            raise TestRunnerError(
                "No se pudo preparar el código exacto del PR para el ejecutor"
            ) from exc
        finally:
            _SNAPSHOT_SLOT.release()

        values = {
            "MIRA_CI_PR": str(target.number),
            "MIRA_CI_HEAD": target.head,
            "MIRA_CI_BASE": target.base,
            "MIRA_CI_BASE_REF": target.base_ref,
            "MIRA_CI_SUITE": suite,
            "MIRA_CI_ACTOR": actor,
        }
        try:
            result = self.client.start_build(
                projectName=self.project,
                sourceLocationOverride=f"{self.bucket}/{key}",
                idempotencyToken=request_id,
                environmentVariablesOverride=[
                    {"name": key, "value": value, "type": "PLAINTEXT"}
                    for key, value in values.items()
                ],
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "AccountLimitExceededException":
                raise TestRunnerError(
                    "El ejecutor está ocupado. Inténtalo más tarde.", 409
                ) from exc
            raise TestRunnerError("AWS no pudo iniciar los tests internos") from exc
        except BotoCoreError as exc:
            raise TestRunnerError("AWS no pudo iniciar los tests internos") from exc

        return self._public(result["build"])

    def recent(self) -> list[dict]:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            ids = self.client.list_builds_for_project(projectName=self.project)["ids"][:20]
            if not ids:
                return []
            builds = self.client.batch_get_builds(ids=ids)["builds"]
        except (BotoCoreError, ClientError) as exc:
            raise TestRunnerError("AWS no pudo consultar las ejecuciones internas") from exc
        by_id = {build["id"]: build for build in builds}
        return [self._public(by_id[build_id]) for build_id in ids if build_id in by_id]

    @staticmethod
    def _public(build: dict) -> dict:
        values = {
            item["name"]: item["value"]
            for item in build.get("environment", {}).get("environmentVariables", [])
            if item["name"]
            in {"MIRA_CI_PR", "MIRA_CI_HEAD", "MIRA_CI_BASE", "MIRA_CI_SUITE", "MIRA_CI_ACTOR"}
        }
        exported = {
            item["name"]: item["value"]
            for item in build.get("exportedEnvironmentVariables", [])
            if item["name"] in {"MIRA_TESTED_REVISION", "MIRA_TESTED_TREE"}
        }
        start, end = build.get("startTime"), build.get("endTime")
        return {
            "id": build["id"],
            "number": values.get("MIRA_CI_PR", ""),
            "head_sha": values.get("MIRA_CI_HEAD", ""),
            "base_sha": values.get("MIRA_CI_BASE", ""),
            "suite": values.get("MIRA_CI_SUITE", ""),
            "requested_by": values.get("MIRA_CI_ACTOR", ""),
            "status": build["buildStatus"],
            "phase": build.get("currentPhase", ""),
            "started_at": start.isoformat() if isinstance(start, datetime) else None,
            "duration_seconds": round((end - start).total_seconds()) if start and end else None,
            "tested_revision": exported.get("MIRA_TESTED_REVISION", ""),
            "tested_tree": exported.get("MIRA_TESTED_TREE", ""),
            "logs_url": build.get("logs", {}).get("deepLink", ""),
        }
