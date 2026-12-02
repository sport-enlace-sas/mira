"""Prepare an exact Git snapshot without exposing GitHub auth to the test job."""

from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZIP_STORED, ZipFile

from mira.platforms.github.pr_target import PullTarget


def prepare_snapshot(client: Any, bucket: str, target: PullTarget, token: str) -> str:
    from botocore.exceptions import ClientError

    key = f"gannar-ci/{target.base}/{target.head}.zip"
    try:
        client.head_object(Bucket=bucket, Key=key)
        return key
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in {"403", "404", "NotFound", "NoSuchKey"}:
            raise

    # The authenticated fetch only writes Git objects into a disposable bare repo.
    # No repository code or hooks are run, and neither Git config nor token is archived.
    with TemporaryDirectory(prefix="mira-ci-") as directory:
        root = Path(directory)
        repo = root / "source.git"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        fetch_env = {
            **env,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
        }

        def git(*args: str, authenticated: bool = False) -> None:
            subprocess.run(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "http.followRedirects=false",
                    *args,
                ],
                env=fetch_env if authenticated else env,
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=120,
            )

        git("init", "--bare", str(repo))
        git(
            "-C",
            str(repo),
            "fetch",
            "--no-recurse-submodules",
            "--no-tags",
            f"https://github.com/{target.owner}/{target.repo}.git",
            f"{target.head}:refs/heads/mira-head",
            f"{target.base}:refs/heads/mira-base",
            authenticated=True,
        )
        bundle = root / "source.bundle"
        git("-C", str(repo), "bundle", "create", str(bundle), "mira-head", "mira-base")
        archive = root / "source.zip"
        with ZipFile(archive, "w", compression=ZIP_STORED) as output:
            output.write(bundle, "source.bundle")

        with archive.open("rb") as body:
            try:
                client.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*")
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in {"412", "PreconditionFailed"}:
                    raise
    return key
