"""Locate whole source units in redacted, pinned blobs and page their numbered lines."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from functools import cache
from itertools import groupby
from pathlib import PurePosixPath

import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Parser, Query, QueryCursor

from mira.core.evidence_sources import git_source_lines
from mira.core.passes import _numbered_source_lines
from mira.core.related_review_context import RelatedContext

# Reserve space in each model call for the anchor, related files and earlier citations.
_PAGE_CHARS = 10_000
_PARSE_CHARS = 900_000
_TEST_CALL = re.compile(
    r"(?:(?:Deno|Bun)\.)?(?:it|test|specify)(?:\.(?:only|skip|todo|each|concurrent|serial|"
    r"failing|fails|skipIf|runIf|for))*\Z"
)
_JS = {".js", ".jsx", ".mjs", ".cjs"}
_TS = {".ts", ".mts", ".cts"}


@dataclass(frozen=True)
class Span:
    kind: str
    name: str
    start: int
    end: int


@dataclass
class SourceUnit:
    repository: str
    sha: str
    path: str
    lines: list[str]
    span: Span

    @property
    def key(self):
        return self.repository, self.sha, self.path, self.span

    def receipt(self, shown):
        span = self.span
        numbers = sorted(n for n in shown if span.start <= n <= span.end)
        ranges = []
        for _, entries in groupby(enumerate(numbers), lambda pair: pair[1] - pair[0]):
            run = [n for _, n in entries]
            ranges.append([run[0], run[-1]])
        receipt = {
            "repository": self.repository,
            "sha": self.sha,
            "path": self.path,
            "kind": span.kind,
            "line": span.start,
            "end_line": span.end,
            "read_ranges": ranges,
            "complete": ranges == [[span.start, span.end]],
        }
        if self.span.name:
            receipt["symbol"] = " ".join(self.span.name.split())[:200]
        if any("[redacted]" in self.lines[n - 1] for n in numbers):
            receipt["redacted"] = True
        return receipt


@cache
def _js_grammar(suffix):
    if suffix == ".tsx":
        grammar = tree_sitter_typescript.language_tsx()
    elif suffix in _TS:
        grammar = tree_sitter_typescript.language_typescript()
    else:
        grammar = tree_sitter_javascript.language()
    language = Language(grammar)
    query = Query(
        language,
        """
        [ (pair key: (property_identifier) value: (call_expression))
          (function_declaration) (generator_function_declaration) (method_definition)
          (variable_declarator value: (call_expression))
          (variable_declarator value: [(arrow_function) (function_expression) (generator_function)])
          (call_expression function: (identifier) arguments: (arguments . [(arrow_function) (function_expression)]))
          (call_expression arguments: (arguments . [(string) (template_string)]
              [(arrow_function) (function_expression)])) ] @unit
    """,
    )
    return language, query


def _js_spans(source, suffix):
    language, query = _js_grammar(suffix)
    root = Parser(language).parse(source.encode()).root_node
    for node in QueryCursor(query).captures(root).get("unit", ()):
        if node.has_error:
            continue
        name = node.child_by_field_name("name")
        if (
            node.type == "variable_declarator"
            and node.child_by_field_name("value").type == "call_expression"
        ):
            if not name or not re.match(
                rb"z\s*\.\s*(?:object|strictObject|discriminatedUnion|union|array)\b",
                node.child_by_field_name("value").text,
            ):
                continue
            label = name.text.decode()
            kind = "schema"
        elif node.type == "pair":
            # tRPC procedures are object properties. Bound the whole input,
            # permission check and resolver without pulling in sibling routes.
            value = node.child_by_field_name("value").text
            if not re.match(rb"[a-zA-Z_$][\w$]*Procedure\b", value):
                continue
            label = node.child_by_field_name("key").text.decode()
            kind = "function"
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            # For test.each(cases)('title', fn), the inner call identifies the framework.
            if function.type == "call_expression":
                function = function.child_by_field_name("function")
            arguments = node.child_by_field_name("arguments")
            fn = function.text.decode()
            if fn in {"beforeEach", "beforeAll", "afterEach", "afterAll"}:
                label, kind = fn, "hook"
            elif _TEST_CALL.fullmatch(fn):
                title = next(
                    (
                        n
                        for n in arguments.named_children
                        if n.type in {"string", "template_string"}
                    ),
                    None,
                )
                if not title:
                    continue
                label = title.text.decode()[1:-1]
                kind = "test"
            else:
                continue
        elif name:
            label = name.text.decode()
            kind = "function"
        else:
            continue
        parent = node.parent
        # A multi-declarator statement has unrelated siblings.
        if parent.type == "expression_statement" or (
            parent.type in {"lexical_declaration", "variable_declaration"}
            and parent.named_child_count == 1
        ):
            node = parent
        if node.parent and node.parent.type == "export_statement":
            node = node.parent
        if not node.has_error:
            yield Span(kind, label, node.start_point.row + 1, node.end_point.row + 1)


def enclosing_method_class(unit, source):
    """Resolve a generic method (e.g. execute) to its actual JS/TS owner."""
    suffix = PurePosixPath(unit.path).suffix.lower()
    if suffix not in _JS | _TS | {".tsx"} or len(source) > _PARSE_CHARS:
        return None
    language, query = _js_grammar(suffix)
    root = Parser(language).parse(source.encode()).root_node
    for node in QueryCursor(query).captures(root).get("unit", ()):
        if node.type != "method_definition" or node.start_point.row + 1 != unit.span.start:
            continue
        if node.end_point.row + 1 != unit.span.end or node.parent.type != "class_body":
            continue
        owner = node.parent.parent.child_by_field_name("name")
        if owner:
            return owner.text.decode()
    return None


def _spans(path, source):
    """Use syntax only for Python and JS/TS (including JSX/TSX). Other inputs can use file scope."""
    if len(source) > _PARSE_CHARS:
        return []
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".py":
        # Python treats standalone CR as a newline; Git numbers only LF delimiters.
        if re.search(r"\r(?!\n)", source):
            return []
        try:
            module = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            return []
        return [
            Span(
                "test" if node.name.startswith("test") else "function",
                node.name,
                min([node.lineno, *(d.lineno for d in node.decorator_list)]),
                node.end_lineno,
            )
            for node in ast.walk(module)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.end_lineno
        ]
    if suffix in _JS | _TS | {".tsx"}:
        return sorted(_js_spans(source, suffix), key=lambda span: span.start)
    return []


def select_units(tree, path, source, pointers, question, vocabulary, *, target, alternatives=None):
    lines = git_source_lines(source)
    if not lines:
        return []
    spans = [s for s in _spans(path, source) if 1 <= s.start <= s.end <= len(lines)]
    selected = {}
    prose_tests = []
    for span in spans:
        if alternatives is not None and (
            span.kind != "test" or (tree.repository, tree.sha, path, span) in alternatives
        ):
            continue
        if (
            span.name
            and len(span.name) <= len(question)
            and re.search(r"(?<![\w$])" + re.escape(span.name.casefold()) + r"(?![\w$])", question)
        ):
            selected[span] = None
        elif span.kind == "test" and target and vocabulary:
            # A review can describe a differently worded or translated test. Prefer its
            # title, then distinctive setup/assertion text inside the callback.
            title = set(re.findall(r"\w+", span.name.casefold()))
            body = " ".join(lines[span.start - 1 : min(span.start + 24, span.end)])
            body = re.sub(r"(?<=[a-z])(?=[A-Z])|[_-]", " ", body)
            words = set(re.findall(r"\w+", body.casefold()))
            rank = (len(title & vocabulary), len(words & vocabulary))
            if any(rank):
                prose_tests.append((rank, span))
    if prose_tests:
        best = max(rank for rank, _ in prose_tests)
        selected.update((span, None) for rank, span in prose_tests if rank == best)
    if alternatives is not None:
        return [SourceUnit(tree.repository, tree.sha, path, lines, span) for span in selected]
    for line in pointers:
        enclosing = [s for s in spans if s.start <= line <= s.end]
        if enclosing:
            selected[min(enclosing, key=lambda s: s.end - s.start)] = None
    if not selected and target:
        # An unsupported grammar, invalid source or a file-level anchor has no verified
        # function boundary. A file read has an independently verifiable extent.
        selected[Span("file", "", 1, len(lines))] = None
    return [SourceUnit(tree.repository, tree.sha, path, lines, span) for span in selected]


@dataclass
class UnitPage:
    refs: list[RelatedContext]
    # A long source line is contiguous slices in successive pages, in Unicode code points.
    fragment: tuple[int, int, int] | None = None  # start (inclusive), stop (exclusive), full length

    def record(self, dossier, covered, offsets, supplement=()):
        """Record only source actually present in this prompt. Return whether it adds evidence."""
        visible = {
            (ref.repository, ref.sha, ref.path, n): code
            for ref in dossier
            for n, code in _numbered_source_lines(ref)
        }
        changed = False
        for ref in self.refs:
            path = (ref.repository, ref.sha, ref.path)
            for n, code in _numbered_source_lines(ref):
                if visible.get((*path, n)) != code:
                    raise ValueError("Pinned source page did not fit in the verifier dossier")
                if n in covered[path]:
                    continue
                changed = True
                if self.fragment:
                    start, stop, length = self.fragment
                    if start != offsets.get((*path, n), 0):
                        raise ValueError("Noncontiguous pinned source line")
                    if stop < length:
                        offsets[*path, n] = stop
                        continue
                    offsets.pop((*path, n), None)
                covered[path].add(n)
        # A budgeted dossier may omit a supplement or carry only a quote from a
        # long line. Count a supplementary line only when its full text is visible.
        for ref in supplement:
            path = (ref.repository, ref.sha, ref.path)
            for n, code in _numbered_source_lines(ref):
                if n not in covered[path] and visible.get((*path, n)) == code:
                    covered[path].add(n)
                    changed = True
        return changed

    def description(self):
        if not self.fragment:
            return ""
        start, stop, length = self.fragment
        ref = self.refs[0]
        return (
            f"Line {ref.line} of {ref.path} is split across source pages. "
            f"This page shows characters {start + 1}-{stop} of {length}, in order. "
        )


def unit_pages(units, budget=_PAGE_CHARS):
    """Page every line of an identified unit, including arbitrarily long redacted lines."""
    page = []
    cost = 0
    for unit in units:
        span = unit.span
        rows = []
        header = len(unit.repository) + len(unit.path) + 60
        for n in range(span.start, span.end + 1):
            line = unit.lines[n - 1]
            prefix = f"{n}: "
            piece_size = budget - header - len(prefix) - 1
            if len(line) > piece_size:
                if rows:
                    page.append(_page_ref(unit, rows))
                if page:
                    yield UnitPage(page)
                page, rows, cost = [], [], 0
                for start in range(0, len(line), piece_size):
                    stop = min(start + piece_size, len(line))
                    ref = _page_ref(unit, [prefix + line[start:stop]])
                    yield UnitPage([ref], (start, stop, len(line)))
                continue
            item = prefix + line
            if cost + len(item) + 1 + (0 if rows else header) > budget:
                if rows:
                    page.append(_page_ref(unit, rows))
                yield UnitPage(page)
                page, rows, cost = [], [], 0
            if not rows:
                cost += header
            rows.append(item)
            cost += len(item) + 1
        if rows:
            page.append(_page_ref(unit, rows))
    if page:
        yield UnitPage(page)


def _page_ref(unit, rows):
    return RelatedContext(
        unit.repository,
        unit.sha,
        unit.path,
        "\n".join(rows),
        "reference",
        unit.span.name[:200],
        int(rows[0].split(":", 1)[0]),
    )
