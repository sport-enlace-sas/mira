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
    *"URLSearchParams useMutation useQuery useUtils strict toLowerCase toUpperCase values".lower().split(),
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


# A returned field can connect two components without any imports (e.g. HTTP).
# Do not promote it to a callable, or pull every fixture into the closure.
_FIELD = re.compile(r"(?<![\w$])([a-z][a-zA-Z0-9_]{5,69})\s*:(?!:)")
_INFRA = {
    "apps",
    "packages",
    "modules",
    "services",
    "components",
    "repositories",
    "usecases",
    "usecase",
    "repository",
    "service",
    "test",
    "spec",
    "controller",
    "default",
    "save",
    "unit",
    "controllers",
    "schemas",
    "tests",
    "router",
    "routers",
    "shared",
    "common",
    "backend",
    "frontend",
    "backends",
    "frontends",
    "server",
    "client",
    "index",
    "gannar",
}


def _domain(path):
    return {part for part in re.split(r"[^a-z0-9]+", path.lower()) if len(part) >= 4} - _INFRA


def _fields(lines, line):
    if not 0 < line <= len(lines):
        return ()
    names = _FIELD.findall(_NON_CODE.sub(" ", lines[line - 1][:1200]))
    return tuple(
        dict.fromkeys(
            n for n in names if _specific(n) and (any(c.isupper() for c in n) or "_" in n)
        )
    )[:2]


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
    callback_hosts: set[str] = field(default_factory=set)
    fields: tuple[str, ...] = ()
    windows: dict = field(default_factory=dict)
    windows_seen: int = 0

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
            fields=_fields(lines, finding.line),
            hints={s for s in re.findall(r"\b[a-zA-Z_][\w]{3,70}\b", text) if _specific(s)},
        )
        if re.search(r"\.[mc]?[jt]sx?$", finding.path):
            # A file-private helper supplies local evidence but cannot be a
            # dependency of an unrelated module with a homonymous fixture.
            private = set(re.findall(r"^(?:async\s+)?function\s+([\w$]+)\s*\(", anchor, re.M))
            private.update(
                re.findall(
                    r"^const\s+([\w$]+)\s*=\s*(?:async\s*)?\([^()\n]*\)[^=\n]*=>", anchor, re.M
                )
            )
            exported = " ".join(re.findall(r"\bexport\s*(?:default\s+\w+|\{[^}]*\})", anchor))
            if "module.exports" not in anchor and "exports." not in anchor:
                context.local_names = private.intersection(context.names) - set(
                    re.findall(r"[\w$]+", exported)
                )
        if unit and unit.span.kind == "function" and not TEST_PATH.search(finding.path):
            method = "\n".join(lines[unit.span.start - 1 : unit.span.end])
            # Only callback hosts fan out to unrelated operations. Repository
            # reads must keep their direct tests, regardless of directory.
            context.callback_hosts = set(
                re.findall(
                    r"\bthis\.\w+\.([a-zA-Z_$][\w$]*)\s*\(\s*(?:async\s*)?\([^()\n]*\)\s*=>",
                    _NON_CODE.sub(" ", method),
                )
            ) & set(context.names)
            context.callback_hosts.discard(unit.span.name)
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

    def _trace_fields(self, tree, path, source, test):
        if (
            not self.fields
            or path == self.anchor
            or not any(n in source for n in self.fields)
            or not _domain(self.anchor).intersection(_domain(path))
        ):
            return
        lines = git_source_lines(source)
        # Retain up to two distinct uses per file and four per role across the
        # entire search. Discard candidates before the next blob is opened.
        choices = []
        for i, line in enumerate(lines, 1):
            if len(line) > 400 or not any(n in line for n in self.fields):
                continue
            text = _NON_CODE.sub(" ", line)
            for name in self.fields:
                if not re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", text):
                    continue
                start, stop = max(1, i - 5), min(len(lines), i + 6)
                if sum(len(x) for x in lines[start - 1 : stop]) > 1800:
                    continue
                # Prefer values being derived, rendered or asserted over a
                # request simply forwarding a field of the same name.
                derived = re.search(
                    r"\b" + re.escape(name) + r"\s*(?:=(?!=)|\.(?:map|filter|reduce)\()", text
                )
                guarded = re.search(r"\b(?:if|expect|assert|return)\b|\?\.", text)
                score = 0 if derived else 1 if guarded else 2 if "." + name in text else 3
                choices.append((score, i, name, start, stop))
                break
        self.windows_seen += len(choices)
        selected = []
        for score, i, name, start, stop in sorted(choices):
            if any(start <= b and stop >= a for a, b in selected):
                continue
            rank = (test, score, len(selected), path not in self.changed, tree.repository, path, i)
            span = Span("contract_window", name, start, stop)
            self.windows[rank] = SourceUnit(tree.repository, tree.sha, path, lines, span)
            role = [k for k in self.windows if k[0] == test]
            if len(role) > 4:
                del self.windows[max(role)]
            selected.append((start, stop))
            if len(selected) >= 2:
                break

    def observe(self, tree, path, source, *, second=False):
        """Keep executable units for direct calls, their enclosing wrappers and tests."""
        named = path in self.explicit.get(tree.repository, {})
        if not _CODE.search(path):
            return
        if source is None:
            self.incomplete |= named
            return
        test = bool(TEST_PATH.search(path))
        if not second:
            self._trace_fields(tree, path, source, test)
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
        # A shared service is a dependency of this operation. Follow the
        # service's implementation and the operation's consumers, without
        # recursing from an unrelated sibling use of the service to its tests.
        if (
            not second
            and not named
            and path != self.anchor
            and hits
            and hits <= self.callback_hosts
            and not _domain(self.anchor).intersection(_domain(path))
        ):
            for span in spans:
                if span.name in hits and span.kind == "function":
                    unit = SourceUnit(tree.repository, tree.sha, path, lines, span)
                    self.units[unit.key] = unit
            return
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
                or ".input(" in body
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

    def _route_contracts(self, trees):
        # Resolve a procedure's actual input and its same-file guards in
        # one extra pass. Never expand all procedures in a router barrel.
        contracts = {}
        for u in self.units.values():
            if u.span.kind != "function" or TEST_PATH.search(u.path):
                continue
            code = _NON_CODE.sub(" ", "\n".join(u.lines[u.span.start - 1 : u.span.end]))
            for name in re.findall(r"\.input\(\s*([a-zA-Z_$][\w$]*)\s*\)", code):
                if _specific(name) and any(c.isupper() for c in name):
                    contracts.setdefault((u.repository, name), set()).update(_domain(u.path))
        for _, tree, _ in trees:
            targets = {k[1]: v for k, v in contracts.items() if k[0] == tree.repository}
            if not targets:
                continue
            for path, source in tree.matches(sorted(targets), set()):
                if not source or not _CODE.search(path):
                    continue
                names = {
                    n for n, domains in targets.items() if n in source and domains & _domain(path)
                }
                if not names:
                    continue
                lines = git_source_lines(source)
                spans = _spans(path, source)
                chosen = set()
                for span in spans:
                    if span.kind == "schema" and span.name in names:
                        chosen.add(span)
                    elif span.kind == "test" and TEST_PATH.search(path):
                        code = _NON_CODE.sub(" ", "\n".join(lines[span.start - 1 : span.end]))
                        if names.intersection(re.findall(r"\b\w+\b", code)):
                            chosen.add(span)
                for span in tuple(chosen):
                    if span.kind == "schema":
                        code = _NON_CODE.sub(" ", "\n".join(lines[span.start - 1 : span.end]))
                        tokens = set(re.findall(r"\b\w+\b", code))
                        chosen.update(s for s in spans if s.kind == "schema" and s.name in tokens)
                for span in sorted(chosen, key=lambda s: s.start):
                    unit = SourceUnit(tree.repository, tree.sha, path, lines, span)
                    self.units[unit.key] = unit

    def finish(self, trees):
        self._route_contracts(trees)
        for window in self.windows.values():
            self.units[window.key] = window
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
                u.span.kind != "contract_window",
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
            "Trace the actual path in this revision. Look for a counterexample in callers, guards, "
            "tests and related contract fields. A field match is a lead only. Check how its value is "
            "produced and consumed before deciding. If blocked, name the specific missing symbol. "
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
            "progressive": {
                "fields": list(self.fields),
                "windows": len(self.windows),
                "candidates": self.windows_seen,
            },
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
