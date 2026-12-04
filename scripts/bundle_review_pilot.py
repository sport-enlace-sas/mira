#!/usr/bin/env python3
"""Package Git objects for a private offline MIRA pilot without transporting GitHub auth."""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import tarfile
import tempfile
from collections import defaultdict
from pathlib import Path

from run_review_pilot import ROOT, capture, git, load, mirror, publish, validate_cohort

# Keep source and configuration useful for contextual reads. Changed objects
# are always included independently of their suffix or the exclusion policy.
CONTEXT_SUFFIXES = frozenset(
    [
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".py",
        ".go",
        ".java",
        ".rb",
        ".php",
        ".rs",
        ".c",
        ".h",
        ".cpp",
        ".cs",
        ".vue",
        ".svelte",
        ".graphql",
        ".gql",
        ".prisma",
        ".sql",
        ".sh",
        ".bash",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".proto",
        ".xml",
        ".md",
        ".mdx",
        ".html",
        ".css",
        ".scss",
        ".jsonc",
        ".tf",
        ".hcl",
        ".properties",
    ]
)
CONTEXT_NAMES = {".gitattributes", ".mira.yaml", ".mira.yml", "Makefile", "Dockerfile"}


def tree_entries(repository: Path, ref: str):
    ls = git(repository, "ls-tree", "-r", "-t", "-z", ref)
    for entry in ls.split(b"\0")[:-1]:
        info, raw_path = entry.split(b"\t", 1)
        mode, kind, object_id = info.decode("ascii").split()
        yield kind, object_id, Path(raw_path.decode("utf-8", "surrogateescape"))


def pack_objects(original: Path, destination: Path, objects: set[str]) -> None:
    with tempfile.TemporaryFile() as ids:
        ids.write(("\n".join(sorted(objects)) + "\n").encode())
        ids.seek(0)
        with tempfile.TemporaryFile() as pack:
            subprocess.run(
                ["git", "--git-dir", str(original), "pack-objects", "--stdout", "--window=10"],
                stdin=ids,
                stdout=pack,
                check=True,
            )
            pack.seek(0)
            subprocess.run(
                ["git", "--git-dir", str(destination), "index-pack", "--stdin"],
                stdin=pack,
                stdout=subprocess.DEVNULL,
                check=True,
            )


def ocr_ancestry(original: Path, case: dict) -> tuple[set[str], dict]:
    base = git(original, "merge-base", case["base"], case["head"]).decode().strip()
    if case.get("merge_base", base) != base:
        raise ValueError(f"Unexpected merge base for #{case['pr']}")
    head = case["head"]
    # Keep the true ancestry and cut each missing side branch at its real parent.
    commits = set(
        git(original, "rev-list", "--ancestry-path", f"{base}..{head}").decode().splitlines()
    )
    parents = set()
    if commits:
        rows = (
            git(original, "show", "--no-patch", "--format=%P", *sorted(commits))
            .decode()
            .splitlines()
        )
        parents = {sha for row in rows for sha in row.split()}
    boundary = {base} | (parents - commits)
    return commits | boundary, {
        "base": base,
        "head": head,
        "open": sorted(commits),
        "shallow": sorted(boundary),
    }


def add_ocr_ancestry(cases: list[dict], mirrors: Path, root: Path) -> list[Path]:
    objects: dict[str, set[str]] = defaultdict(set)
    for case in cases:
        repository = case["repository"]
        wanted, proof = ocr_ancestry(mirror(mirrors, repository), case)
        objects[repository].update(wanted)
        destination = mirror(root / "mirrors", repository)
        publish(destination / "ocr-ancestry" / f"{proof['base']}-{proof['head']}.json", proof)
    entries = []
    for repository, wanted in sorted(objects.items()):
        destination = mirror(root / "mirrors", repository)
        if not (destination / "objects").is_dir():
            subprocess.run(
                ["git", "init", "--bare", "--quiet", "--template=", str(destination)], check=True
            )
        pack_objects(mirror(mirrors, repository), destination, wanted)
        entries += [destination / "ocr-ancestry", destination / "objects/pack"]
    return entries


def pack_repository(
    original: Path,
    destination: Path,
    primary: set[str],
    consumers: set[str],
    touched: dict[str, set[str]],
) -> None:
    from mira.core.symbol_consumers import _EXTENSIONS

    destination.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    subprocess.run(
        ["git", "-c", "init.templateDir=", "init", "--bare", "--quiet", str(destination)],
        check=True,
    )
    revisions = sorted(primary | consumers)
    objects = set(revisions)
    for ref in revisions:
        objects.add(git(original, "rev-parse", f"{ref}^{{tree}}").decode().strip())
        for kind, object_id, path in tree_entries(original, ref):
            if (
                kind == "tree"
                or kind == "blob"
                and (
                    path.as_posix() in touched.get(ref, ())
                    or path.name in CONTEXT_NAMES
                    or ref in primary
                    and path.suffix in CONTEXT_SUFFIXES
                    or ref in consumers
                    and (path.name == "package.json" or path.suffix in _EXTENSIONS)
                )
            ):
                objects.add(object_id)
    pack_objects(original, destination, objects)
    (destination / "shallow").write_text("\n".join(revisions) + "\n")
    refs = destination / "refs/pilot"
    refs.mkdir(mode=0o700)
    for ref in revisions:
        (refs / ref).write_text(ref + "\n")


def write_archive(output: Path, root: Path, paths: list[Path]) -> None:
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    with tarfile.open(temporary, "w:gz", compresslevel=1) as archive:
        for path in paths:
            archive.add(path, path.relative_to(root))
    temporary.replace(output)
    with output.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    checksum = output.with_name(output.name + ".sha256")
    checksum.write_text(f"{digest}  {output.name}\n")
    print(f"{output}\n{checksum}")


def bundle(mirrors: Path, cohort_path: Path, output: Path, *, ancestry_only: bool = False) -> None:
    cohort = load(cohort_path)
    validate_cohort(cohort)
    if ancestry_only:
        with tempfile.TemporaryDirectory(prefix="mira-pilot-ocr-ancestry-") as temp:
            root = Path(temp)
            paths = add_ocr_ancestry(cohort["cases"], mirrors, root)
            write_archive(output, root, paths)
        return
    primary: dict[str, set] = defaultdict(set)
    consumers: dict[str, set] = defaultdict(set)
    touched: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    input_digests = {}
    for case in cohort["cases"]:
        repository = case["repository"]
        case["merge_base"] = (
            git(mirror(mirrors, repository), "merge-base", case["base"], case["head"])
            .decode()
            .strip()
        )
        snapshot, digest = capture(case, mirrors, [])
        input_digests[(repository, case["head"])] = digest
        primary[repository].update((case["base"], case["head"], case["merge_base"]))
        for path in snapshot.paths:
            for ref in (case["base"], case["head"], case["merge_base"]):
                touched[repository][ref].add(path.path)
                if path.previous_path:
                    touched[repository][ref].add(path.previous_path)
        for consumer, sha in case["consumer_heads"].items():
            consumers[consumer].add(sha)
    with tempfile.TemporaryDirectory(prefix="mira-pilot-export-") as temp:
        root = Path(temp)
        for repository in sorted(set(primary) | set(consumers)):
            pack_repository(
                mirror(mirrors, repository),
                mirror(root / "mirrors", repository),
                primary[repository],
                consumers[repository],
                touched[repository],
            )
        for case in cohort["cases"]:
            _snapshot, digest = capture(case, root / "mirrors", [])
            if digest != input_digests[(case["repository"], case["head"])]:
                raise ValueError(
                    f"Packed SHA has a different diff or coverage inventory for PR {case['pr']}"
                )
        add_ocr_ancestry(cohort["cases"], mirrors, root)
        publish(root / "cohort.json", cohort)
        write_archive(output, root, [root / "cohort.json", root / "mirrors"])


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cohort", type=Path, default=ROOT / "tests/benchmarks/private/review-latency-cohort.json"
    )
    parser.add_argument("--mirrors", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--ocr-ancestry-only", action="store_true")
    args = parser.parse_args()
    bundle(args.mirrors, args.cohort, args.output, ancestry_only=args.ocr_ancestry_only)


if __name__ == "__main__":
    main()
