"""Exact Git inventory and flow-based review regression cases."""

from __future__ import annotations

import asyncio
import subprocess

import pytest

from mira.core.diff_parser import parse_diff
from mira.core.flow_orchestrator import domain_for_path, plan_flow_chunks
from mira.core.review_snapshot import fetch_review_snapshot, parse_exclusions
from mira.models import FileChangeType, FileDiff, HunkInfo, PRInfo


@pytest.mark.asyncio
async def test_snapshot_pins_pr_merge_base_and_excludes_only_trusted_generated_paths(
    tmp_path, monkeypatch
):
    repo = tmp_path / "source"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=MIRA Test", "-c", "user.email=mira@example.invalid", *args],
            cwd=repo,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()

    git("init", "-b", "base")
    snapshots = repo / "packages/database/migrations/meta"
    snapshots.mkdir(parents=True)
    artifact = snapshots / "0001_snapshot.json"
    artifact.write_text("{}\n")
    (repo / "payments.ts").write_text("const old = true\n")
    page = repo / "apps/web/app/providers/page.tsx"
    page.parent.mkdir(parents=True)
    page.write_text("export default function Page() {}\n")
    (repo / ".mira.yaml").write_text(
        "coverage:\n"
        "  exclude:\n"
        "    - pattern: packages/database/migrations/meta/*_snapshot.json\n"
        "      reason: Snapshot generado por script\n"
    )
    git("add", ".")
    git("commit", "-m", "Initial policy")
    merge_base = git("rev-parse", "HEAD")
    git("switch", "-c", "candidate")
    artifact.write_text('{"generated":true}\n')
    (repo / "payments.ts").write_text("const updated = false\n")
    (repo / ".mira.yaml").write_text("coverage:\n  exclude: []\n")
    git("commit", "-am", "PR change")
    head = git("rev-parse", "HEAD")
    git("switch", "base")
    (repo / "unrelated.ts").write_text("export const baseOnly = true\n")
    git("add", ".")
    git("commit", "-m", "Base advanced")
    base = git("rev-parse", "HEAD")

    spawn = asyncio.create_subprocess_exec

    async def local_fetch(*args, **kwargs):
        args = tuple(
            repo.as_uri() if part == "https://github.com/acme/repo.git" else part for part in args
        )
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", local_fetch)
    pr = PRInfo(
        "PR",
        "",
        "base",
        "candidate",
        "https://github.com/acme/repo/pull/42",
        42,
        "acme",
        "repo",
        head,
        base,
    )
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "cache"))
    snapshot = await fetch_review_snapshot(pr, "test-token")
    stored = await fetch_review_snapshot(pr, "test-token", archive=True)
    assert parse_diff(stored.diff) == parse_diff(snapshot.diff)

    async def offline(*args, **kwargs):
        raise AssertionError("Replay must use immutable local data")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", offline)
    replay = await fetch_review_snapshot(pr, "test-token", archive=True)
    assert parse_diff(replay.diff) == parse_diff(snapshot.diff)
    assert (
        snapshot.route_files
        == stored.route_files
        == replay.route_files
        == ("apps/web/app/providers/page.tsx",)
    )
    assert replay.paths == snapshot.paths and replay.merge_base == snapshot.merge_base
    assert snapshot.merge_base == merge_base
    assert {item.path for item in snapshot.paths} == {
        ".mira.yaml",
        "payments.ts",
        "packages/database/migrations/meta/0001_snapshot.json",
    }
    assert {file.path for file in parse_diff(snapshot.diff).files} == {".mira.yaml", "payments.ts"}
    assert snapshot.ignored_reason("packages/database/migrations/meta/0001_snapshot.json") == (
        "Snapshot generado por script"
    )


def test_grouped_review_keeps_all_changes_and_does_not_mix_payment_and_registration():
    lines = [f"+change_{index} = {index}\n" for index in range(200)]
    payment = FileDiff(
        path="apps/api/modules/payments/service.ts",
        change_type=FileChangeType.ADDED,
        hunks=[HunkInfo(0, 0, 1, len(lines), "@@ -0,0 +1,200 @@\n" + "".join(lines))],
    )
    registration = FileDiff(
        path="apps/web/registration/form.tsx",
        change_type=FileChangeType.MODIFIED,
        hunks=[HunkInfo(1, 1, 1, 1, "@@ -1,1 +1,1 @@\n-old\n+new\n")],
    )
    chunks = plan_flow_chunks([payment, registration], 400, len)
    assert {domain for domain, _ in chunks} == {"payments", "registration"}
    assert len([chunk for domain, chunk in chunks if domain == "payments"]) > 1

    preserved = [
        line + "\n"
        for domain, chunk in chunks
        if domain == "payments"
        for file in chunk.files
        for hunk in file.hunks
        for line in hunk.content.splitlines()
        if line.startswith("+")
    ]
    assert preserved == lines
    assert all(len({file.path for file in chunk.files}) == 1 for _, chunk in chunks)


def test_exclusion_policy_rejects_blanket_pattern_and_long_reason():
    with pytest.raises(ValueError, match="Invalid review exclusion"):
        parse_exclusions(b"coverage: {exclude: [{pattern: '**', reason: generated}]}")
    with pytest.raises(ValueError, match="Invalid review exclusion"):
        parse_exclusions(
            b"coverage: {exclude: [{pattern: generated.json, reason: 'only five words at a time'}]}"
        )


@pytest.mark.parametrize(
    "path",
    [
        "apps/backends/gannar-api/src/shared/services/email/email-template.service.ts",
        "apps/frontends/gannar-bo/src/app/settings/emails/email-editor.tsx",
        "packages/database/migrations/0175_transactional_email_templates.sql",
        "packages/trpc/src/schemas/email-monitor.schemas.ts",
    ],
)
def test_transactional_email_flow_groups_layers_together(path):
    assert domain_for_path(path) == "transactional-email"
