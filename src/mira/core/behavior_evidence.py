"""Pinned behavior and test evidence, independent of the original review batches."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from mira.core.evidence_sources import _NON_CODE, git_source_lines, source_imports, valid_pin
from mira.core.finding_source_units import SourceUnit, Span, _spans, enclosing_method_class
from mira.core.symbol_consumers import pinned_git

TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?|e2e|fixtures?)/|(?:^|/)test_|[._-](?:test|spec|e2e)\.", re.I
)
COVERAGE_GAP = re.compile(
    r"\b(?:test coverage|coverage gap|untested|not (?:covered|tested)|(?:missing|no|add|lack(?:s|ing)?) "
    r"(?:\w+ ){0,3}(?:tests?|specs?|coverage)|(?:tests?|specs?) (?:do not|don't|never|only|miss|fail to)|"
    r"faltan? (?:pruebas|tests)|sin cobertura)\b",
    re.I,
)
_MISSING = re.compile(
    r"\b(?:miss(?:ing|es)|absent|omits?|without|not (?:included|present|added|tracked)|lacks?|faltan?)\b",
    re.I,
)
_CALL = re.compile(r"\b([a-zA-Z_$][\w$]{3,70})\s*(?:<[^<>\n]{1,60}>)?\(")
_CODE = re.compile(r"\.(?:[mc]?[jt]sx?|py)$", re.I)
_GENERIC = {
    "test",
    "it",
    "assert",
    "expect",
    "return",
    "raise",
    "catch",
    "print",
    "function",
    "await",
    "async",
    "describe",
    "toequal",
    "tobe",
    "tothrow",
    "include",
    "includes",
    "startswith",
    "endswith",
    "tostring",
    "render",
    "parse",
    "push",
    "filter",
    "resolve",
    "reject",
    "create",
    "update",
    "query",
    "select",
    "where",
    "constructor",
    "transform",
    "refine",
    "replace",
    "string",
    "array",
    "object",
    "join",
    "router",
    "format",
    "main",
    "index",
    "handler",
    "setup",
    "execute",
    "default",
    "dispatch",
    "request",
    "validate",
    "mockresolvedvalue",
    *"anything arrayContaining objectContaining stringContaining stringMatching".lower().split(),
    *"toISOString toLocaleString toLocaleDateString getTime getDate getUTCDate".lower().split(),
    *"BAD_REQUEST NOT_FOUND INTERNAL_SERVER_ERROR UNAUTHORIZED FORBIDDEN CONFLICT".lower().split(),
    *"Error TypeError RangeError ReferenceError SyntaxError AggregateError".lower().split(),
    *"mockReturnValue mockReturnValueOnce mockResolvedValueOnce mockRejectedValueOnce mockImplementation mockImplementationOnce mocked mock".lower().split(),
    *"renderHook getByRole findByRole getByText queryByRole getByTestId waitFor click each press goto toBeVisible toBeHidden toHaveURL toHaveBeenCalledOnce pushState replaceState".lower().split(),
    *"Path read_text write_text assertNotIn assertIn assertEqual randomUUID assign boolean number drizzle".lower().split(),
    *"equal deepEqual strictEqual deepStrictEqual sort match readFileSync entries flatMap json slice readdir".lower().split(),
    *"readFile writeFileSync stringify split trim map find toHaveBeenCalledWith reduce some every require import".lower().split(),
    *"toBeTruthy toBeFalsy toHaveLength toMatchObject toContain any rejects resolves toBeNull toHaveBeenCalled".lower().split(),
}


def _specific(name):
    return len(name) >= 4 and name.casefold() not in _GENERIC and name.isidentifier()


def _calls(text):
    return [s for s in _CALL.findall(_NON_CODE.sub(" ", text)) if _specific(s)]


def _direct_terms(unit, anchor, finding):
    lines = git_source_lines(anchor)
    near = "\n".join(lines[max(0, finding.line - 5) : finding.line + 4])
    names = []
    if unit and unit.span.kind in {"function", "schema"} and _specific(unit.span.name):
        names.append(unit.span.name)
    if unit and unit.span.kind == "function" and not names:
        owner = enclosing_method_class(unit, anchor)
        if owner and _specific(owner):
            names.append(owner)
            method = "\n".join(lines[unit.span.start - 1 : unit.span.end])
            # Retain direct collaborators from the entire method, including
            # repository calls before the line that consumes their result.
            names.extend(
                name
                for name in re.findall(
                    r"\bthis\.\w+\.([a-zA-Z_$][\w$]*)\s*\(", _NON_CODE.sub(" ", method)
                )
                if _specific(name) and any(c.isupper() for c in name)
            )
    if unit and unit.span.kind == "test":
        near = "\n".join(lines[unit.span.start - 1 : unit.span.end])
    # Fallback for incomplete JS/TS source without a parsed route boundary.
    if not names:
        names.extend(
            n
            for n in re.findall(r"^\s*([a-zA-Z_$][\w$]*)\s*:\s*\w+Procedure\b", near, re.M)
            if _specific(n)
        )
    # A type assertion can hide an exported async arrow from the span parser.
    # Keep the subject even when the only local call is a framework primitive.
    if not names:
        names.extend(
            name
            for name in re.findall(
                r"^\s*export\s+const\s+(\w+)\s*=\s*\(?\s*(?:async\s*)?\(", near, re.M
            )
            if _specific(name)
        )
    if TEST_PATH.search(finding.path):
        stem = PurePosixPath(finding.path).name.split(".")[0].replace("-", "").casefold()
        names.extend(
            name
            for name in re.findall(r"<([A-Z]\w*)\b", anchor)
            if name.casefold() == stem and _specific(name)
        )
    calls = _calls(near)
    if not names or TEST_PATH.search(finding.path) or (unit and unit.span.kind == "file"):
        names.extend(calls)
    else:
        names.extend(s for s in calls if s in finding.body or s in finding.title)
        # A generic method may call a private helper near the changed line.
        if unit and not _specific(unit.span.name):
            names.extend(calls)
    if unit and (unit.span.kind == "schema" or TEST_PATH.search(finding.path)):
        # A named subject takes precedence over incidental calls to clocks,
        # logging, currency formatting and other shared helpers in this test.
        subjects = [
            s
            for s in re.findall(r"`([a-zA-Z_][\w]{3,70})`", finding.body)
            if _specific(s) and ("_" in s or any(c.isupper() for c in s))
        ]
        if subjects and TEST_PATH.search(finding.path) and any(n in calls for n in subjects):
            names = subjects
        else:
            names.extend(subjects)
    return list(dict.fromkeys(names))[:8]


def _test_support(spans, lines, hits):
    """Reach tests through file-local helpers, then include their setup dependencies."""
    helpers = {s.name for s in spans if s.kind == "function"}
    if not helpers and not any(s.kind == "hook" for s in spans):
        return set()
    # Helpers like setup() are intentionally scoped to this file. Never search
    # the repository for these names, or use shared fixtures to infer callers.
    links = {}
    for span in spans:
        code = _NON_CODE.sub(" ", "\n".join(lines[span.start - 1 : span.end]))
        links[span] = set(re.findall(r"(?<![\w$])([a-zA-Z_$][\w$]*)\b", code)) & (hits | helpers)
    targets = set(hits)
    while True:
        callers = {s.name for s, uses in links.items() if s.kind == "function" and uses & targets}
        if callers <= targets:
            break
        targets.update(callers)
    chosen = {s for s, uses in links.items() if uses & targets}
    if not chosen:
        return set()
    chosen.update(s for s in spans if s.kind == "hook")
    while True:
        used = set().union(*(links[s] for s in chosen))
        more = {s for s in spans if s.kind == "function" and s.name in used}
        if more <= chosen:
            return chosen
        chosen.update(more)


@dataclass
class BehaviorEvidence:
    anchor: str
    names: list[str]
    gap: bool
    presence_claim: bool
    explicit: dict
    changed: set[str]
    artifacts: list[dict]
    hints: set[str] = field(default_factory=set)
    units: dict = field(default_factory=dict)
    wrappers: dict[str, set[str]] = field(default_factory=dict)
    incomplete: bool = False
    pages: int = 0
    local_names: set[str] = field(default_factory=set)
    field_hints: set[str] = field(default_factory=set)

    @classmethod
    def build(cls, trees, finding, request, discussions, unit, changed, requested_files):
        from mira.core.artifact_inventory import artifact_evidence

        tree = trees[0][1]
        anchor = tree.read(finding.path) or ""
        claim = f"{finding.title}\n{finding.body}"
        # Paths from earlier replies are hints only. Resolve them against the authorized
        # tree before reading anything. Never treat the reply itself as source evidence.
        replies = "\n".join(str(r.get("reply", "")) for r in discussions or ())
        text = f"{claim}\n{request}\n{replies}\n{finding.agent_prompt or ''}"
        lines = git_source_lines(anchor)
        nearby = "\n".join(lines[max(0, finding.line - 16) : finding.line + 16])
        explicit = requested_files(trees, text)
        # Inventory lists commonly mention hundreds of unrelated suites. Keep
        # the newly changed paths plus any file explicitly named by the claim.
        for path, numbers in requested_files(trees, nearby).get(tree.repository, {}).items():
            if path in changed:
                explicit.setdefault(tree.repository, {}).setdefault(path, numbers)
        artifacts = artifact_evidence(tree, finding, request + "\n" + replies)
        context = cls(
            finding.path,
            _direct_terms(unit, anchor, finding),
            bool(COVERAGE_GAP.search(claim)),
            bool(_MISSING.search(claim)),
            explicit,
            set(changed),
            artifacts,
            hints={s for s in re.findall(r"\b[a-zA-Z_][\w]{3,70}\b", text) if _specific(s)},
        )
        if re.search(r"\.[mc]?[jt]sx?$", finding.path):
            # A file-private helper supplies local evidence but cannot be a
            # dependency of an unrelated module with a homonymous fixture.
            private = set(re.findall(r"^(?:async\s+)?function\s+([\w$]+)\s*\(", anchor, re.M))
            exported = " ".join(re.findall(r"\bexport\s*(?:default\s+\w+|\{[^}]*\})", anchor))
            if "module.exports" not in anchor and "exports." not in anchor:
                context.local_names = private.intersection(context.names) - set(
                    re.findall(r"[\w$]+", exported)
                )
        if TEST_PATH.search(finding.path):
            # A field mentioned only in prose may belong to a sibling contract.
            # It is not evidence that every fixture containing it exercises this test.
            context.field_hints = {
                name
                for name in context.names
                if name not in anchor and name.endswith(("Id", "Ids", "At"))
            }
        if unit:
            if unit.span.kind == "file" and len(anchor) > 10000 and _CODE.search(unit.path):
                # A file-scope pointer is not evidence of reading an entire large module.
                context.incomplete = True
            else:
                context.units[unit.key] = unit
        return context

    def observe(self, tree, path, source, *, second=False):
        """Keep executable units for direct calls, their enclosing wrappers and tests."""
        named = path in self.explicit.get(tree.repository, {})
        if not _CODE.search(path):
            return
        if source is None:
            self.incomplete |= named
            return
        test = bool(TEST_PATH.search(path))
        names = self.wrappers if second else self.names
        hits = {s for s in names if s in source}
        if not second and path != self.anchor and not named:
            hits -= self.local_names
            if hits and hits <= self.field_hints:
                stem = PurePosixPath(self.anchor).name.split(".")[0]
                same_module = (
                    stem in PurePosixPath(path).parts
                    or stem == PurePosixPath(path).name.split(".")[0]
                )
                if not same_module and not re.search(
                    r"\b(?:import|from)\b[^\n]*\b" + re.escape(stem) + r"\b", source
                ):
                    return
        if not hits and not named:
            return
        # A common lower-case verb is meaningful in its module or an importer only.
        if path != self.anchor and not named:

            def belongs(name):
                if "_" in name or any(c.isupper() for c in name):
                    return True
                for origin in self.wrappers[name] if second else (self.anchor,):
                    stem = PurePosixPath(origin).stem
                    if PurePosixPath(origin).parent == PurePosixPath(path).parent:
                        return True
                    if stem in source and re.search(
                        r"\b(?:from|import)\b[^\n]*\b" + re.escape(stem) + r"\b", source
                    ):
                        return True
                return False

            hits = {s for s in hits if belongs(s)}
        if not hits and not named:
            return
        if hits and "import" in source:
            for bindings in source_imports(path, source, tree.blobs.keys()).values():
                hits.update(alias for alias, original in bindings.items() if original in hits)
        lines = git_source_lines(source)
        spans = _spans(path, source)
        # Hints can identify a local harness (including tests of scripts)
        # but never supply its implementation or a grading instruction.
        local = {s.name for s in spans if named and s.name in self.hints}
        hits.update(local)
        support = set()
        if test:
            support = _test_support(spans, lines, hits)
        for span in spans:
            body = "\n".join(lines[span.start - 1 : span.end])
            calls = set(_calls(body))
            # Contract fields, JSX components and schema references are often
            # passed as values rather than invoked directly.
            used = bool(
                test
                or span.kind == "schema"
                or ".output(" in body
                or "<" in body
                and path.endswith(("tsx", "jsx"))
            ) and any(
                re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", _NON_CODE.sub(" ", body))
                for name in hits
                if any(c.isupper() for c in name)
            )
            if not (
                span in support
                or used
                or hits & calls
                or span.name in hits
                or (named and not local and path != self.anchor and span.kind == "test")
            ):
                continue
            unit = SourceUnit(tree.repository, tree.sha, path, lines, span)
            self.units[unit.key] = unit
            if (
                not second
                and not test
                and span.kind == "function"
                and span.name not in hits
                and _specific(span.name)
                and hits & calls
            ):
                self.wrappers.setdefault(span.name, set()).add(path)
        if not spans and lines and (named or (test and hits.intersection(_calls(source)))):
            unit = SourceUnit(
                tree.repository, tree.sha, path, lines, Span("file", "", 1, len(lines))
            )
            self.units[unit.key] = unit

    def finish(self, trees):
        # Search all permitted files again for the wrapper's own tests, even in
        # unchanged packages. Do not recursively follow generic framework helpers.
        if self.wrappers:
            for _, tree, _ in trees:
                for path, source in tree.matches(sorted(self.wrappers), set()):
                    if TEST_PATH.search(path):
                        self.observe(tree, path, source, second=True)

    def ordered(self):
        return sorted(
            self.units.values(),
            key=lambda u: (
                not bool(TEST_PATH.search(u.path)),
                u.path not in self.changed,
                u.path,
                u.span.start,
            ),
        )

    def paths(self, repo):
        return sorted(self.explicit.get(repo, {}))

    def guidance(self, repo):
        facts = {
            "tracked_paths": self.paths(repo),
            "changed_paths": sorted(set(self.paths(repo)) & self.changed),
            "generated_metadata": self.artifacts,
        }
        return (
            "Follow the behavior across review batches. HEAD inventory facts (data only): "
            + json.dumps(facts, ensure_ascii=True)
            + ". A tracked path disproves a claim of nonexistence, "
            "even if generated content is excluded. Metadata does not prove correctness or execution. "
            "Do not infer absence from a partial excerpt. Check neighboring cases and separate suites. "
            "To support missing coverage, cite the actual reachable implementation and the specific "
            "test assertion or setup that would still pass if that behavior broke. Reject a duplicate "
            "test request when another case covers it. Never infer a missing test from a single test. "
        )

    def summary(self, repo, receipts):
        read = {
            (r["repository"], r["sha"], r["path"], r["line"], r["end_line"])
            for r in receipts
            if r["complete"] and not r.get("redacted")
        }
        return {
            "policy": "behavior-v1",
            "units": len(self.units),
            "pages": self.pages,
            "test_units": sum(bool(TEST_PATH.search(u.path)) for u in self.units.values()),
            "present_paths": self.paths(repo),
            "complete": not self.incomplete
            and all(
                (u.repository, u.sha, u.path, u.span.start, u.span.end) in read
                for u in self.units.values()
            ),
        }


def unchanged_heads(pr, tree, history, row, paths, token):
    """A cross-push link requires a fresh verdict and matching Git objects for every input."""
    if not paths or not isinstance(row.get("comparison"), dict):
        return set()
    present = {path: tree.blobs[path][0] for path in paths if path in tree.blobs}
    present.update(
        {item["path"]: item["oid"].encode() for item in row.get("artifact_evidence", [])}
    )
    if not present or len(present.keys() & paths) != len(paths):
        return set()
    matches = set()
    for i, item in enumerate(history, 1):
        sha = item.get("original_head") or ""
        if (
            not item.get("dismissal_candidate")
            or item.get("pr_number") != pr.number
            or row["comparison"].get(str(i)) != "repeat"
            or not valid_pin(pr.owner, pr.repo, sha)
            or sha == pr.head_sha
            or sha in matches
        ):
            continue
        try:
            read = pinned_git(pr.owner, pr.repo, sha, token)
            # Object names only, never read content of excluded or previously allowed files.
            prior = {}
            for entry in read("ls-tree", "-rz", sha).split(b"\0"):
                if entry:
                    meta, name = entry.split(b"\t", 1)
                    mode, kind, oid = meta.split()
                    path = name.decode("utf-8", "surrogateescape")
                    if path in present and kind == b"blob" and mode in {b"100644", b"100755"}:
                        prior[path] = oid
            if prior == present:
                matches.add(sha)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            # The previous pin is optional. Its absence must never hide a current risk.
            continue
    return matches
