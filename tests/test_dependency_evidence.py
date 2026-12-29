"""The final verification turn must prove the dependency contract at the reviewed SHA."""

import base64
import hashlib
import io
import json
import tarfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_saved_finding_verifier import OWN, candidate, decision, save_objects, verify

PATH = "apps/web/src/auth.ts"
JS = "import { signIn } from 'sample-auth/react';\nexport async function submit() { return signIn(); }"
ENTRY = "import { fetchData } from './client.js';\nexport function signIn() { return fetchData(); }"
HELPER = "export function fetchData() { return null; }"


def archive(extra=()):
    target = io.BytesIO()
    manifest = json.dumps(
        {
            "name": "sample-auth",
            "version": "5.0.0-beta.32",
            "exports": {"./react": {"import": "./react.js"}},
        }
    )
    with tarfile.open(fileobj=target, mode="w:gz") as tar:
        for name, src in [
            ("package/package.json", manifest),
            ("package/react.js", ENTRY),
            ("package/client.js", HELPER),
            ("package/unrelated.js", "never show"),
            *extra,
        ]:
            raw = src.encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(raw)
            tar.addfile(entry, io.BytesIO(raw))
    return target.getvalue()


def sources(raw, *, npm=False):
    digest = "sha512-" + base64.b64encode(hashlib.sha512(raw).digest()).decode()
    deps = {"dependencies": {"sample-auth": "5.0.0-beta.32"}}
    files = {PATH: JS, "apps/web/package.json": json.dumps(deps)}
    if npm:
        files["package-lock.json"] = json.dumps(
            {
                "packages": {
                    "apps/web": deps,
                    "node_modules/sample-auth": {"version": "5.0.0-beta.32", "integrity": digest},
                }
            }
        )
    else:
        files["pnpm-lock.yaml"] = f"""
lockfileVersion: '9.0'
importers:
  apps/web:
    dependencies:
      sample-auth:
        specifier: 5.0.0-beta.32
        version: 5.0.0-beta.32(react@19.0.0)
packages:
  sample-auth@5.0.0-beta.32:
    resolution: {{integrity: {digest}}}
"""
    return files


def inspect(monkeypatch, files, raw, path=PATH):
    from mira.core import dependency_evidence as deps

    monkeypatch.setattr(deps, "_download", lambda url: raw)
    tree = SimpleNamespace(read=files.get, repository=OWN, sha="a" * 40, blobs=files)
    return deps.collect(tree, candidate(path, 2), "What does signIn in sample-auth return?", [])


@pytest.mark.parametrize("npm", [True, False])
def test_exact_pin_and_internal_import(monkeypatch, npm):
    raw = archive()
    evidence = inspect(monkeypatch, sources(raw, npm=npm), raw)
    assert evidence.record["status"] == "verified"
    assert {r.path for r in evidence.package} == {"react.js", "client.js"}
    assert evidence.record["version"] == "5.0.0-beta.32"
    assert evidence.record["integrity"].startswith("sha512-")
    assert evidence.record["importer"] == PATH


def test_bad_pin_never_infers(monkeypatch):
    raw = archive()
    evidence = inspect(monkeypatch, sources(raw), raw + b"edited")
    assert not evidence.package and evidence.record["status"] == "integrity_mismatch"


def test_workspace_resolution_and_alias(monkeypatch):
    raw = archive()
    path = "apps/web/tests/auth.spec.ts"
    files = {
        **sources(raw),
        path: "import { submit } from '@/auth';\nit('works',()=>submit());",
        "apps/web/tsconfig.json": '{"compilerOptions":{"paths":{"@/*":["./src/*"]}}}',
    }
    evidence = inspect(monkeypatch, files, raw, path)
    assert evidence.record["importer"] == PATH
    assert {path, PATH} <= {r.path for r in evidence.local}


@pytest.mark.parametrize("entry", ["package/../outside.js", "package/client.js"])
def test_archive_traversal_and_duplicates_are_rejected(monkeypatch, entry):
    raw = archive([(entry, "bad")])
    evidence = inspect(monkeypatch, sources(raw), raw)
    assert not evidence.package and evidence.record["status"] == "invalid_package"


def test_never_fetches_manifest_urls_or_guesses(monkeypatch):
    from mira.core import dependency_evidence as deps

    monkeypatch.setattr(deps, "_download", lambda url: pytest.fail("untrusted lookup"))
    raw = archive()
    for change in (
        lambda s: s.replace("integrity:", "tarball: https://other.invalid/x, integrity:"),
        lambda s: s.replace("apps/web:", "apps/other:"),
        lambda s: s.replace("sha512-", "sha1-"),
    ):
        files = sources(raw)
        files["pnpm-lock.yaml"] = change(files["pnpm-lock.yaml"])
        tree = SimpleNamespace(read=files.get, repository=OWN, sha="a" * 40, blobs=files)
        assert not deps.collect(tree, candidate(PATH, 2), "What does signIn return?", []).package


def answer(local=True, package=True):
    cites = []
    if local:
        cites.append((OWN, PATH, 2, JS.splitlines()[1]))
    if package:
        cites.append(("npm:sample-auth@5.0.0-beta.32", "client.js", 1, HELPER))
    data = json.loads(
        decision(reason="The dependency returns null instead of rejecting.", cites=cites)
    )
    data["verdicts"][0]["basis"] = "local"
    return json.dumps(data)


@pytest.mark.parametrize("local", [True, False])
async def test_a_citation_must_cover_local_and_package_code(monkeypatch, local):
    from mira.core.saved_finding_verifier import check_dependency

    raw = archive()
    evidence = inspect(monkeypatch, sources(raw), raw)
    model = AsyncMock()
    model.complete_with_tools.return_value = answer(local, not local)
    row = await check_dependency(
        model, model, candidate(PATH, 2), "What does signIn return?", evidence
    )
    assert row["disposition"] == "pending"


@pytest.mark.parametrize("npm", [True, False])
async def test_pending_checker_reads_pinned_implementation(tmp_path, monkeypatch, npm):
    from mira.config import FilterConfig
    from mira.core import dependency_evidence as deps

    raw = archive()
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setattr(deps, "_download", lambda url: raw)
    finding = candidate(PATH, 2)
    finding.body = "signIn from sample-auth will reject."
    sha = save_objects(tmp_path, OWN, sources(raw, npm=npm))
    model = AsyncMock()
    missing = decision("plausible", "missing_context", "What does sample-auth signIn return?")

    async def reply(**kwargs):
        return answer() if HELPER in kwargs["messages"][0]["content"] else missing

    model.complete_with_tools.side_effect = reply
    scope = {"changed_paths": {PATH: None}, "exclude_patterns": FilterConfig().exclude_patterns}
    result = await verify(sha, finding, model, scope=scope)
    assert not any(
        "sha512-" in call.kwargs["messages"][0]["content"]
        for call in model.complete_with_tools.await_args_list
    )
    assert result["disposition"] == "rejected"
    assert result["dependency_evidence"]["citations"][0]["path"] == "client.js"
    assert all(ref["repository"] == OWN for ref in result["sources"])
    assert "never show" not in model.complete_with_tools.await_args.kwargs["messages"][0]["content"]


def test_registry_failure_keeps_question(monkeypatch):
    from mira.core import dependency_evidence as deps

    def offline(url):
        raise OSError("offline")

    monkeypatch.setattr(deps, "_download", offline)
    files = sources(archive())
    tree = SimpleNamespace(read=files.get, repository=OWN, sha="a" * 40, blobs=files)
    proof = deps.collect(tree, candidate(PATH, 2), "Does signIn reject?", [])
    assert proof.record["status"] == "package_unavailable" and not proof.package


def test_importer_links_matching_changed_registration_test(monkeypatch):
    from mira.core import dependency_evidence as deps

    raw = archive()
    files = sources(raw)
    files[PATH] += "\nexport class OfflineSignup extends Error {}"
    signup = "apps/web/tests/signup.spec.ts"
    files[signup] = (
        "// noise\n" * 2500 + "it('retries',()=>expect(signIn()).rejects.toThrow(OfflineSignup));"
    )
    files["apps/web/tests/cart.spec.ts"] = "it('cart',()=>pay());"
    tree = SimpleNamespace(read=files.get, repository=OWN, sha="a" * 40, blobs=files)
    monkeypatch.setattr(deps, "_download", lambda url: raw)
    finding = candidate(PATH, 3)
    finding.body = "The signup flow is missing an OfflineSignup test."
    evidence = deps.collect(
        tree, finding, "Does signup handle an offline retry?", [], changed_paths=files
    )
    assert evidence.package
    assert any(r.path == signup and "2501: it(" in r.excerpt for r in evidence.local)
    assert not any("cart" in r.path for r in evidence.local)


async def test_comments_are_not_proof(monkeypatch):
    from mira.core.saved_finding_verifier import check_dependency

    raw = archive()
    evidence = inspect(monkeypatch, sources(raw), raw)
    from dataclasses import replace

    evidence.local[0] = replace(evidence.local[0], excerpt="2: // illustrative comment")
    model = AsyncMock()
    model.complete_with_tools.return_value = answer().replace(
        JS.splitlines()[1], "// illustrative comment"
    )
    row = await check_dependency(model, model, candidate(PATH, 2), "Does signIn reject?", evidence)
    assert row["disposition"] == "pending"


def test_ambiguous_export_stays_unresolved():
    from mira.core.dependency_evidence import _entry

    assert not _entry(
        {"exports": {"./react": {"browser": "./browser.js", "default": "./server.js"}}}, "react"
    )


@pytest.mark.parametrize(
    "state,scope", [("accepted", {}), ("pending", {"missing_consumer_evidence": True})]
)
async def test_recheck_skips_decided_or_incomplete_scope(state, scope):
    from mira.core.saved_finding_verifier import recheck_pending_dependency

    model = AsyncMock()
    original = {"disposition": state, "reason": "Which provider call?"}
    row, evidence = await recheck_pending_dependency(
        model, model, None, candidate(PATH, 2), original, scope, []
    )
    assert row == original and evidence is None
    model.complete_with_tools.assert_not_awaited()


async def test_dependency_turn_rejects_unsupported_package_claim(monkeypatch):
    from mira.core import dependency_evidence as deps
    from mira.core.saved_finding_verifier import recheck_pending_dependency

    raw = archive()
    files = sources(raw)
    tree = SimpleNamespace(read=files.get, repository=OWN, sha="a" * 40, blobs=files)
    monkeypatch.setattr(deps, "_download", lambda url: raw)
    model = AsyncMock()
    model.complete_with_tools.return_value = answer()
    row, evidence = await recheck_pending_dependency(
        model,
        model,
        tree,
        candidate(PATH, 2),
        {"disposition": "pending", "reason": "Does signIn reject?"},
        {},
        [],
    )
    assert row["disposition"] == "discarded"
    assert evidence.record["citations"] == [{"path": "client.js", "line": 1}]
    assert evidence.record["sha"] == tree.sha
    assert "sample-auth@5.0.0-beta.32" in row["reason"]


@pytest.mark.parametrize("policy", ["default", "repository", "directory"])
def test_pin_metadata_respects_repository_exclusions(tmp_path, monkeypatch, policy):
    from mira.config import FilterConfig
    from mira.core import dependency_evidence as deps
    from mira.core.pinned_finding_tree import PinnedFindingTree

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    raw = archive()
    files = sources(raw)
    lock = "pnpm-lock.yaml"
    nested = "apps/web/" + lock
    files[nested] = files[lock].replace("apps/web:", ".:")
    sha = save_objects(tmp_path, OWN, files)
    patterns = FilterConfig().exclude_patterns
    if policy == "directory":
        patterns.append("apps/web/*.yaml")
    tree = PinnedFindingTree(
        *OWN.split("/"),
        sha,
        "local-fixture",
        exclude_patterns=patterns,
        exclusions=[(nested, "Excluded by repository")] if policy == "repository" else [],
        read_repository_policy=False,
    )
    assert not tree.read(lock) and not tree.read(nested)
    assert not list(tree.matches(["sha512-"], {nested, lock}))
    # A blocked nearest pin must not silently fall back to the valid root pin.
    monkeypatch.setattr(
        deps, "_download", lambda url: raw if policy == "default" else pytest.fail("excluded lock")
    )
    proof = deps.collect(tree, candidate(PATH, 2), "What does signIn return?", [])
    if policy == "default":
        assert proof.package and proof.record["lockfile"] == nested
    else:
        assert not proof.package
