"""Run the installed corporate OCR planner against a disposable frozen Git checkout."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from mira.ocr_delegation import OpenCodeReviewDelegation

CHECKOUT_CONTRACT = "frozen-git-ocr-v2"
FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _git_data(root: Path, env: dict, timeout: int, *args: str, stdin: bytes | None = None) -> bytes:
    command = subprocess.run(
        ["git", *args],
        cwd=root,
        env=env,
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    if command.returncode:
        raise RuntimeError("frozen_git_checkout")
    return command.stdout


def _materialize_checkout(
    root: Path, env: dict, timeout: int, mirror: Path, base: str, head: str
) -> None:
    def git(*args: str, stdin: bytes | None = None) -> bytes:
        return _git_data(root, env, timeout, *args, stdin=stdin)

    objects = (mirror / "objects").resolve(strict=True)
    if not objects.is_dir() or "\n" in str(objects) or "\r" in str(objects):
        raise RuntimeError("invalid_frozen_mirror")
    git("init", "--quiet", "--template=")
    (root / ".git/objects/info/alternates").write_text(str(objects) + "\n", encoding="utf-8")
    shallow = mirror / "shallow"
    boundaries = (
        set(shallow.read_text(encoding="ascii").splitlines()) if shallow.is_file() else set()
    )
    ancestry = mirror / "ocr-ancestry" / f"{base}-{head}.json"
    if ancestry.is_file():
        proof = json.loads(ancestry.read_text(encoding="ascii"))
        if (proof["base"], proof["head"]) != (base, head):
            raise RuntimeError("invalid_ancestry")
        boundaries.difference_update(proof["open"])
        boundaries.update(proof["shallow"])
    if any(not FULL_SHA.fullmatch(sha) for sha in boundaries):
        raise RuntimeError("invalid_shallow_boundary")
    if boundaries:
        (root / ".git/shallow").write_text("\n".join(sorted(boundaries)) + "\n", encoding="ascii")

    git("cat-file", "-e", f"{base}^{{commit}}")
    git("cat-file", "-e", f"{head}^{{commit}}")
    if git("merge-base", base, head).decode("ascii").strip() != base:
        raise RuntimeError("invalid_merge_base")
    git("update-ref", "--no-deref", "HEAD", head)
    git("read-tree", head)

    # The bundled mirrors retain complete trees and changed blobs, plus the
    # useful source for context. Missing unchanged assets are irrelevant to
    # OCR's ref comparison and must not cause an external fetch.
    files: list[tuple[bytes, bytes]] = []
    for entry in git("ls-tree", "-r", "-z", "--full-tree", head).split(b"\0")[:-1]:
        metadata, path = entry.split(b"\t", 1)
        mode, kind, blob = metadata.split()
        first = path.split(b"/", 1)[0].lower()
        if (
            mode in {b"100644", b"100755"}
            and kind == b"blob"
            and first not in {b".git", b".mira-ocr-home", b".opencodereview"}
        ):
            files.append((blob, path))
    if not files:
        return
    blobs = b"\n".join(sorted({blob for blob, _ in files})) + b"\n"
    present = {
        line.split()[0]
        for line in git("cat-file", "--batch-check", stdin=blobs).splitlines()
        if line.split()[1] == b"blob"
    }
    paths = b"".join(path + b"\0" for blob, path in files if blob in present)
    if paths:
        git("checkout-index", "--stdin", "-z", stdin=paths)


class FrozenOCRDelegation(OpenCodeReviewDelegation):
    """Use native preview/rule parsing and policy isolation, with only checkout replaced."""

    async def prepare(self, provider, pr):
        mirror = provider.ocr_mirror
        base = provider.ocr_merge_base()
        if not FULL_SHA.fullmatch(base) or not FULL_SHA.fullmatch(pr.head_sha):
            raise ValueError("OCR requires immutable base/head revisions")

        async def no_credential() -> str:
            return ""

        context = SimpleNamespace(_resolve_token=no_credential)
        self._frozen_mirror = mirror
        return await super().prepare(context, replace(pr, base_sha=base))

    def _env(self, _token: str, root: Path | None = None) -> dict[str, str]:
        env = super()._env("", root)
        settings = {
            "core.hooksPath": os.devnull,
            "core.attributesFile": os.devnull,
            "core.symlinks": "false",
            "submodule.recurse": "false",
            "fetch.recurseSubmodules": "false",
            "protocol.allow": "never",
            "core.useReplaceRefs": "false",
        }
        env.update(
            {
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_CONFIG_SYSTEM": os.devnull,
            }
        )
        env["GIT_CONFIG_COUNT"] = str(len(settings))
        for index, (key, value) in enumerate(settings.items()):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        return env

    async def _checkout(self, root, pr, _token):
        (root / ".mira-ocr-home").mkdir(mode=0o700)
        try:
            await asyncio.to_thread(
                _materialize_checkout,
                root,
                self._env("", root),
                self.timeout_seconds,
                self._frozen_mirror,
                pr.base_sha,
                pr.head_sha,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError from exc


def planner(review):
    return FrozenOCRDelegation(
        review.ocr_command,
        review.ocr_rule_path,
        review.ocr_timeout_seconds,
        review.ocr_max_rule_groups,
    )


def evidence(plan, *, expected: bool, merge_base: str | None) -> dict:
    plan_digest = None
    if plan and plan.status == "used":
        plan_digest = hashlib.sha256(
            json.dumps(
                {
                    "reviewed": sorted(plan.reviewed_paths),
                    "excluded": sorted(plan.excluded_paths),
                    "groups": sorted(
                        (sorted(group["files"]), group["rule"]) for group in plan.rule_groups
                    ),
                },
                ensure_ascii=True,
                sort_keys=True,
            ).encode()
        ).hexdigest()
    return {
        "expected": expected,
        "status": plan.status if plan else ("not_run" if expected else "disabled"),
        "version": plan.version if plan else "",
        "error": plan.error if plan else "",
        "duration_ms": plan.duration_ms if plan else None,
        "from_sha": merge_base,
        "reviewed_files": len(plan.reviewed_paths) if plan else None,
        "excluded_files": len(plan.excluded_paths) if plan else None,
        "rule_groups": len(plan.rule_groups) if plan else None,
        "checkout": CHECKOUT_CONTRACT,
        "plan_digest": plan_digest,
    }
