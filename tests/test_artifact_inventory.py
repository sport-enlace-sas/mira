"""Generated coverage exclusions can prove presence without disclosing content."""

import json
import subprocess

import pytest

from mira.core import pinned_finding_tree
from mira.core.artifact_inventory import artifact_evidence
from mira.core.pinned_finding_tree import PinnedFindingTree
from tests.test_saved_finding_verifier import OWN, candidate, save_objects

META = "packages/database/migrations/meta"
SNAPSHOT = f"{META}/0206_snapshot.json"
POLICY = [(f"{META}/*_snapshot.json", "Snapshot generado por script")]


def pinned(tmp_path, monkeypatch, files, exclusions=POLICY, patterns=()):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    sha = save_objects(tmp_path, OWN, files)
    return PinnedFindingTree(
        *OWN.split("/"),
        sha,
        "offline",
        exclude_patterns=patterns,
        exclusions=exclusions,
        read_repository_policy=False,
    )


def test_excluded_snapshot_needs_only_pinned_tree_metadata(tmp_path, monkeypatch):
    content = '{"not_for_review":true}\n'
    oid = subprocess.check_output(["git", "hash-object", "--stdin"], input=content.encode()).strip()
    open_git = pinned_finding_tree.pinned_git

    def inventory_only(*args):
        git = open_git(*args)

        def read(command, *args, **kwargs):
            assert command == "ls-tree"
            return git(command, *args, **kwargs)

        return read

    monkeypatch.setattr(pinned_finding_tree, "pinned_git", inventory_only)
    tree = pinned(tmp_path, monkeypatch, {SNAPSHOT: content})
    assert tree.read(SNAPSHOT) is None
    assert list(tree.matches(["not_for_review"], {SNAPSHOT})) == []
    assert tree.artifacts == {SNAPSHOT: (oid, len(content))}


def test_inventory_respects_independent_filters_and_policy(tmp_path, monkeypatch):
    waf = "infra/waf/snapshot.json"
    blocked = [
        ".private/snapshot.json",
        "infra/.hidden/snapshot.json",
        "vendor/snapshot.json",
        "certs/deploy.key",
        "internal/credentials.json",
        "generated/ghp_" + "X" * 36 + ".json",
        "confidential/snapshot.json",
        "manual/snapshot.json",
        "infra/no-policy.json",
    ]
    rules = [
        (waf, "Snapshot WAF generado"),
        ("manual/snapshot.json", "Internal policy"),
        *((path, "Generated output") for path in blocked[:-1]),
    ]
    tree = pinned(
        tmp_path,
        monkeypatch,
        dict.fromkeys([waf, *blocked], "{}"),
        rules,
        ["confidential/*"],
    )
    assert set(tree.artifacts) == {waf}
    assert set(tree.blobs) == {"infra/no-policy.json"}


@pytest.mark.parametrize(
    ("title", "body", "question"),
    [
        ("No metadata", f"Expected `{SNAPSHOT}`.", ""),
        ("No metadata", "", "Check 0206_snapshot.json."),
        ("Migration 0206 is missing its expected schema snapshot", "", ""),
        ("No metadata", "", "Check snapshot 206"),
        ("No metadata", "The 0206 schema snapshot is missing.", ""),
        ("No metadata", "", "Check the snapshot for 206"),
        ("No metadata", "Falta el snapshot de la migración 206.", ""),
    ],
)
def test_matches_only_the_requested_snapshot(tmp_path, monkeypatch, title, body, question):
    files = {SNAPSHOT: "{}\n", f"{META}/0205_snapshot.json": "prior"}
    tree = pinned(tmp_path, monkeypatch, files)
    finding = candidate(f"{META}/_journal.json")
    finding.title, finding.body = title, body
    assert json.loads(json.dumps(artifact_evidence(tree, finding, question))) == [
        {
            "path": SNAPSHOT,
            "sha": tree.sha,
            "size": 3,
            "oid": "0967ef424bce6791893e9a57bb952f80fd536e93",
        }
    ]


def test_short_references_must_identify_one_file(tmp_path, monkeypatch):
    other = "legacy/0206_snapshot.json"
    tree = pinned(
        tmp_path,
        monkeypatch,
        {
            SNAPSHOT: "{}",
            other: "old",
            "tests/0207_snapshot.json": "test",
            f"{META}/0207_snapshot.json": "{}",
        },
        [*POLICY, (other, "Generated snapshot")],
    )
    finding = candidate()
    assert artifact_evidence(tree, finding, "0206_snapshot.json and 0207_snapshot.json") == []
    assert artifact_evidence(tree, finding, "Snapshot 206 and snapshot 207") == []
    rows = artifact_evidence(tree, finding, f"Check `{SNAPSHOT}` and `{SNAPSHOT}`")
    assert [row["path"] for row in rows] == [SNAPSHOT]


def test_explicit_reference_does_not_hide_a_different_numbered_claim(tmp_path, monkeypatch):
    prior = f"{META}/0205_snapshot.json"
    tree = pinned(tmp_path, monkeypatch, {prior: "previous", SNAPSHOT: "current"})
    finding = candidate()
    finding.title = "Migration 0206 is missing its expected schema snapshot"
    finding.body = "The previous file is 0205_snapshot.json."
    assert [row["path"] for row in artifact_evidence(tree, finding, "")] == [prior, SNAPSHOT]
    finding.body = "The expected file is legacy/0206_snapshot.json."
    assert artifact_evidence(tree, finding, "") == []


def test_unrelated_or_invalid_references_do_not_enumerate_artifacts(tmp_path, monkeypatch):
    tree = pinned(tmp_path, monkeypatch, {SNAPSHOT: "{}"})
    for question in (
        "Show all snapshots",
        "Review migration 206",
        "Check snapshot at line 206",
        "Check snapshot 207",
        "https://example.invalid/0206_snapshot.json",
        "../0206_snapshot.json",
        "wrong/0206_snapshot.json",
        "0206_snapshot.json.bak",
        "0206_snapshot.json*",
        "*0206_snapshot.json",
    ):
        assert artifact_evidence(tree, candidate(), question) == [], question


def test_explicit_paths_return_sorted_pinned_metadata_even_for_empty_files(tmp_path, monkeypatch):
    files = {"generated/OpenAPI": "", "infra/waf.json": "{}", "infra/unrelated.json": "{}"}
    tree = pinned(
        tmp_path,
        monkeypatch,
        files,
        [("generated/*", "Generated docs"), ("infra/*.json", "Snapshot WAF generado")],
    )
    finding = candidate()
    finding.body = "Check `waf.json`."
    rows = artifact_evidence(tree, finding, "See generated/OpenAPI.")
    assert [(row["path"], row["size"]) for row in rows] == [
        ("generated/OpenAPI", 0),
        ("infra/waf.json", 2),
    ]
