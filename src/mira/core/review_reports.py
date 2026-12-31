"""Immutable per-SHA reports for review history, finding evolution, and impact."""

from __future__ import annotations

import enum
import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from urllib.parse import quote

from mira.core.ci_snapshot import CIStatus
from mira.core.diff_parser import parse_diff
from mira.core.public_finding_brief import read_brief
from mira.core.review_surfaces import (
    app_root_for_path,
    changed_navigation_targets,
    navigation_helpers_by_app,
)
from mira.models import (
    FileDiff,
    KeyIssue,
    OverlapFinding,
    ReviewComment,
    ReviewResult,
    ThreadDecision,
    WalkthroughConfidenceScore,
    WalkthroughResult,
)
from mira.providers.formatting import parse_bot_comment_metadata

_REPORT_KIND_RE = re.compile(r"[^a-z0-9_-]+")
_SCOPE_RE = re.compile(r"[^a-z0-9._-]+")
_NEXT_PAGE_RE = re.compile(r"(?:^|/)app/(.+)/page\.(?:[jt]sx?)$")
_NEXT_ROOT_PAGE_RE = re.compile(r"(?:^|/)app/page\.(?:[jt]sx?)$")
_PAGES_PAGE_RE = re.compile(r"(?:^|/)pages/(.+)\.(?:[jt]sx?)$")


def make_report_marker(kind: str, scope: str) -> str:
    """Return an exact marker that can only match one report kind and SHA."""
    safe_kind = _REPORT_KIND_RE.sub("-", kind.strip().lower()).strip("-") or "report"
    safe_scope = _SCOPE_RE.sub("-", scope.strip().lower()).strip("-") or "unknown"
    return f"<!-- mira-report:{safe_kind}:{safe_scope} -->"


_NARRATIVE_START = "<!-- mira-narrative:start -->"
_NARRATIVE_END = "<!-- mira-narrative:end -->"
_NARRATIVE_BYTES = 5_500
_AUDIT_RECORD_BOUNDARY = "\n<details>\n<summary>🧾 Audit record, files and timings</summary>\n"
_PRIVATE_EVIDENCE_NOTE = "The evidence from another repository is in the coverage manifest."
_FLOW_LABELS = {
    "payments": "Payments",
    "registration": "Registration",
    "identity": "Identity",
    "authorization": "Authorization",
    "affiliates": "Affiliates",
    "reporting": "Reporting",
    "infrastructure": "Infrastructure",
    "transactional-email": "Transactional email",
    "shared": "Shared changes",
}


def audit_comment_marker(head_sha: str, base_sha: str = "") -> str:
    return make_report_marker("walkthrough", f"{head_sha}.{base_sha}" if base_sha else head_sha)


def narrative_flow_label(flow_id: str) -> str:
    return _FLOW_LABELS.get(flow_id, flow_id.replace("-", " ").replace("_", " ").capitalize())


def _flow_diagrams_lines(flows: list[dict], *, retrying: bool, failed: bool, url: str) -> list[str]:
    lines = ["", "### Behavior diagrams by flow"]
    for flow in flows:
        name = _single_line(narrative_flow_label(flow["id"]), 75)
        cases = flow.get("cases") or []
        if not cases:
            status = (
                "Ready in the full report"
                if flow.get("ready_in_view")
                else "Awaiting technical coverage"
                if flow.get("status") == "blocked"
                else "No applicable flow"
                if flow.get("reason")
                else "Failed"
                if failed
                else "Retry scheduled"
                if retrying
                else "Pending"
            )
            reason = " · " + _single_line(flow["reason"], 140) if flow.get("reason") else ""
            lines.append(f"- **{name}** · {status}{reason}")
            continue
        lines.extend(["", "<details>", f"<summary>{name} · Ready</summary>", ""])
        for case in cases:
            lines.extend(
                [
                    f"**{_single_line(case['title'], 100)}**",
                    "",
                    "```mermaid",
                    case["diagram"],
                    "```",
                    "",
                ]
            )
        lines.extend(["</details>", ""])
    if url:
        lines.extend(["", f"[Open the full narrative report]({url})"])
    return lines


_CODE_INVENTORY = re.compile(
    r"^(?:(?:the|a|an|shared|updated|new)\s+)?(?:[\w-]+\s+){0,3}"
    r"(?:facades?|schemas?|type (?:definitions?|aliases)|shared contracts?|test fixtures?|"
    r"mappers?|adapters?)\s+(?:adds?|exports?|exposes?|introduces?|registers?)\s+"
    r"(?P<objects>[a-z ,.-]+)\.?$",
    re.I,
)
# Unknown words can describe a policy, condition or consumer. Keep those sentences visible.
_CODE_OBJECT_WORDS = {
    "a",
    "an",
    "the",
    "and",
    "new",
    "shared",
    "sample",
    "test",
    "type",
    "types",
    "definitions",
    "aliases",
    "response",
    "responses",
    "error",
    "errors",
    "fields",
    "fixtures",
    "entry",
    "points",
    "category",
    "categories",
    "audit",
    "classification",
    "listing",
    "helper",
    "helpers",
    "validation",
}
_READER_OUTCOME = re.compile(
    r"\b(?:users?|staff|operators?|members?|players?|customers?|reviewers?|merchants?|"
    r"clients?|consumers?|callers?|visitors?|subscribers?|administrators?)\s+"
    r"(?:(?:now|previously|already|still|also)\s+)?"
    r"(?:can|cannot|could|will|may|must|receive[sd]?|see[s]?|get[s]?|open[s]?|submit[s]?|"
    r"are|were|no longer)\b",
    re.I,
)


def _is_code_inventory(sentence: str) -> bool:
    match = _CODE_INVENTORY.fullmatch(sentence)
    if not match:
        return False
    words = re.findall(r"[a-z]+", match["objects"].lower())
    return bool(words) and _CODE_OBJECT_WORDS.issuperset(words)


def _summary_for_cover(value: str) -> tuple[str, str]:
    """Fold explicit code inventories only when a reader's outcome stands on its own."""
    if re.search(r"\b(?:e\.g|i\.e|etc|Inc|Ltd|Corp|Dr|Fig|(?:[A-Z]\.)+[A-Z]|\d+)\.\s+", value):
        return value, ""
    sentences = re.split(
        r"(?<=[.!?])\s+(?=[A-Z])|;\s+(?=(?i:(?:(?:the|updated|new)\s+)?(?:documentation|release notes|guide))\b)",
        value,
    )
    visible = [sentence for sentence in sentences if not _is_code_inventory(sentence)]
    if len(visible) == len(sentences) or not any(
        _READER_OUTCOME.search(s)
        and not re.match(r"(?:To verify|To check|Verify|Check|Try)\b", s, re.I)
        for s in visible
    ):
        return value, ""
    return " ".join(s[:1].upper() + s[1:] for s in visible), value


def narrative_status_lines(
    summary: str,
    diagram: str | None,
    *,
    diagram_requested: bool,
    retrying: bool,
    failed: bool = False,
    flows: list[dict] | None = None,
    report_url: str = "",
    overlaps: list[dict] | None = None,
    overlap_status: str = "",
    product_summary: str = "",
) -> list[str]:
    """Render the replaceable portion of a completed technical comment."""
    summary_status = (
        "Ready" if summary else "Failed" if failed else "Retry scheduled" if retrying else "Pending"
    )
    diagram_status = (
        "Ready"
        if diagram
        else "Disabled"
        if not diagram_requested
        else "Failed"
        if failed
        else "Retry scheduled"
        if retrying
        else "Pending"
    )
    product, full_description = _summary_for_cover(summary or product_summary)
    if product:
        intro = _public_prose(product, 700)
    elif failed:
        intro = "The behavior summary is unavailable for this revision."
    else:
        intro = "The behavior summary is being prepared."
    technical_label = "Technical diagram" if flows else "Flow diagram"
    label = "🗺️ Flow diagrams and report status" if diagram or flows else "📝 Report status"
    start = [
        intro,
        "",
        "<details>",
        f"<summary>{label}</summary>",
        "",
        f"**Narrative:** {summary_status} · **{technical_label}:** {diagram_status}",
    ]
    if overlaps or overlap_status in {"failed", "pending"}:
        start.extend(["", "> ⚠️ **Potential overlap with other open PRs:**"])
        if overlap_status == "failed":
            start.append("> Comparison unavailable.")
        elif overlap_status == "pending":
            start.append("> Comparison retry scheduled.")
        for item in (overlaps or [])[:3]:
            start.append(f"> - #{int(item['number'])} · {_public_prose(item['reason'], 180)}")
    end = ["", "</details>"]
    if report_url:
        end[0:0] = ["", f"[Open the full narrative report]({report_url})"]

    def fits(extra: list[str]) -> bool:
        return len("\n".join([*start, *extra, *end]).encode()) <= _NARRATIVE_BYTES

    if diagram:
        technical = [
            "",
            "<details>",
            "<summary>Flow diagram</summary>",
            "",
            "```mermaid",
            diagram,
            "```",
            "",
            "</details>",
        ]
        if fits(technical):
            start.extend(technical)
    if flows:
        cases = _flow_diagrams_lines(flows, retrying=retrying, failed=failed, url="")
        if fits(cases):
            start.extend(cases)
        else:
            statuses = [
                {**f, "cases": [], "ready_in_view": bool(f.get("cases") or f.get("ready_in_view"))}
                for f in flows
            ]
            cases = _flow_diagrams_lines(statuses, retrying=retrying, failed=failed, url="")
            if fits(cases):
                start.extend(cases)
    if full_description:
        detail = [
            "",
            "**Full change description**",
            "",
            _public_prose(full_description, _NARRATIVE_BYTES),
        ]
        if fits(detail):
            start.extend(detail)
        elif not report_url:
            original = _public_prose(full_description, _NARRATIVE_BYTES)
            if len("\n".join([original, *start[1:], *end]).encode()) <= _NARRATIVE_BYTES:
                start[0] = original
            else:
                excerpt = [
                    "",
                    "**Extended change description (excerpt)**",
                    "",
                    _public_prose(full_description, 700),
                ]
                if fits(excerpt):
                    start.extend(excerpt)
    return [*start, *end]


def _references_manifest(record: str, manifest_id: str) -> bool:
    identifier = re.escape(manifest_id)
    return bool(
        re.search(
            rf"^\[Open complete coverage manifest\]\(https?://[^)\s]+/advisory-jobs/coverage/{identifier}\)"
            rf"(?: · \[Machine-readable evidence\]\([^)\s]+\))?$|^Complete coverage manifest: `{identifier}` \(Mira dashboard\)$",
            record,
            re.M,
        )
    )


def replace_narrative_section(
    body: str, head_sha: str, lines: list[str], *, base_sha: str = "", manifest_id: str = ""
) -> str | None:
    """Only edit the registered narrative region of a matching SHA pair."""
    first_line, _, _ = body.partition("\n")
    if first_line != audit_comment_marker(head_sha, base_sha):
        return None
    if manifest_id and not _references_manifest(
        body.partition(_AUDIT_RECORD_BOUNDARY)[2], manifest_id
    ):
        return None
    start = "\n" + _NARRATIVE_START + "\n"
    end = "\n" + _NARRATIVE_END + "\n"
    if body.count(start) != 1 or body.count(end) != 1:
        return None
    before, _, remainder = body.partition(start)
    _, present, after = remainder.partition(end)
    section = "\n".join(lines)
    if not present or len(section.encode("utf-8")) > _NARRATIVE_BYTES:
        return None
    updated = before + start + section + end + after
    return updated if len(updated.encode("utf-8")) <= 64_000 else None


def _single_line(value: str, limit: int = 180) -> str:
    text = " ".join((value or "").split())
    text = text.replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _public_prose(value: str, limit: int) -> str:
    """Render generated prose as text. Only the renderer supplies links and controls."""
    value = _single_line(value, limit)
    # GitHub also autolinks bare addresses, issue references and account mentions.
    value = re.sub(
        r"(?i)\b(?:https?|ftp)(?=://)|\bwww(?=\.)|#(?=\d)", lambda m: m[0] + "\u200b", value
    )
    escapes = "\\`*_![]~"
    return "".join("\\" + ch if ch in escapes else ch for ch in value).replace("@", "@\u200b")


def _thread_title(body: str) -> str:
    title = parse_bot_comment_metadata(body or "")["title"]
    if title:
        return title
    for line in (body or "").splitlines():
        value = line.strip()
        if not value or value.startswith(("⚠️", "🐛", "💡", "🔒", "⚡", "🛑")):
            continue
        if value.startswith("**") and value.endswith("**"):
            value = value.strip("* ")
        return _single_line(value)
    return "Historical finding"


_STATUS_LABELS = {
    "new": "New",
    "regressed": "Regressed",
    "fixed_by_code": "Fixed by code",
    "still_present": "Still present",
    "rejected_false_positive": "Rejected false positive",
    "outdated_or_moved": "Outdated or moved",
    "resolved_before_audit": "Resolved before this audit",
    "unverifiable": "Unverifiable",
}
_STATUS_ICONS = {
    "new": "🆕",
    "regressed": "🔴",
    "fixed_by_code": "✅",
    "still_present": "⚠️",
    "rejected_false_positive": "🚫",
    "outdated_or_moved": "↪️",
    "resolved_before_audit": "◻️",
    "unverifiable": "❓",
}


def _finding_key(path: str, title: str) -> tuple[str, str]:
    normalized_title = " ".join(re.findall(r"[a-z0-9]+", title.lower()))
    return path.replace("\\", "/").lower(), normalized_title


def _public_thread_evidence(
    decision: ThreadDecision, public_titles: dict[tuple[str, int, str], str] | None
) -> tuple[str, int, str, str]:
    title = _thread_title(decision.body)
    public = (public_titles or {}).get(_decision_key(decision.path, decision.line, title))
    return (
        decision.path,
        decision.line,
        public or title,
        _PRIVATE_EVIDENCE_NOTE if public else decision.evidence,
    )


def _group_evolution(
    *,
    decisions: list[ThreadDecision],
    new_findings: list[ReviewComment],
    unverifiable_threads: list[ThreadDecision],
    historical_resolved_threads: list[ThreadDecision] | None = None,
    public_titles: dict[tuple[str, int, str], str] | None = None,
) -> dict[str, list[tuple[str, int, str, str]]]:
    grouped: dict[str, list[tuple[str, int, str, str]]] = {status: [] for status in _STATUS_LABELS}
    historical_by_key = {
        _finding_key(decision.path, _thread_title(decision.body)): decision
        for decision in (historical_resolved_threads or [])
    }
    for finding in new_findings:
        key = _finding_key(finding.path, finding.title)
        title = (public_titles or {}).get(
            _decision_key(finding.path, finding.line, finding.title), finding.title
        )
        previous = historical_by_key.pop(key, None)
        if previous is None and title != finding.title:
            previous = historical_by_key.pop(_finding_key(finding.path, title), None)
        status = "regressed" if previous else "new"
        evidence = (
            f"Matches previously resolved thread {previous.thread_id}."
            if previous
            else "current audit"
        )
        grouped[status].append((finding.path, finding.line, title, evidence))
    for decision in [*decisions, *unverifiable_threads]:
        status = decision.status or ("fixed_by_code" if decision.fixed else "still_present")
        if status not in grouped:
            status = "unverifiable"
        grouped[status].append(_public_thread_evidence(decision, public_titles))
    for decision in historical_by_key.values():
        grouped["resolved_before_audit"].append(_public_thread_evidence(decision, public_titles))
    return grouped


def _render_evolution_section(
    *,
    head_sha: str,
    previous_sha: str,
    grouped: dict[str, list[tuple[str, int, str, str]]],
    manifest_url: str = "",
) -> list[str]:
    parts = ["### Finding evolution", ""]
    if previous_sha:
        parts.append(f"Scope: `{previous_sha[:12]}` → `{head_sha[:12]}`")
    else:
        parts.append(f"Scope: `{head_sha[:12]}` · **First recorded audit**")
    parts.append("")

    non_empty = [(status, entries) for status, entries in grouped.items() if entries]
    if not non_empty:
        parts.append("No finding changed state in this audit.")
        return parts

    for status, entries in non_empty:
        parts.append(f"- {_STATUS_ICONS[status]} **{_STATUS_LABELS[status]}:** {len(entries)}")

    detailed: list[tuple[str, tuple[str, int, str, str]]] = []
    for status, entries in non_empty:
        detailed.extend((status, entry) for entry in entries)
    if detailed:
        parts.extend(["", "<details>", "<summary>Finding evidence</summary>", ""])
        size = 0
        for index, (status, (path, line, title, evidence)) in enumerate(detailed):
            location = f"{path}:{line}" if line > 0 else path
            suffix = f" — {_single_line(evidence)}" if evidence else ""
            row = f"- {_STATUS_ICONS[status]} `{_code_span(location)}` — {_single_line(title)}{suffix}"
            size += len(row.encode()) + 1
            if size > 5500:
                destination = (
                    f"[full review]({manifest_url})" if manifest_url else "PR review threads"
                )
                parts.append(
                    f"- {len(detailed) - index} additional finding records are in the {destination}."
                )
                break
            parts.append(row)
        parts.extend(["", "</details>"])
    return parts


def build_evolution_report(
    *,
    head_sha: str,
    previous_sha: str,
    decisions: list[ThreadDecision],
    new_findings: list[ReviewComment],
    unverifiable_threads: list[ThreadDecision],
    historical_resolved_threads: list[ThreadDecision] | None = None,
) -> str:
    """Render a compact comparison without mutating older reports."""
    grouped = _group_evolution(
        decisions=decisions,
        new_findings=new_findings,
        unverifiable_threads=unverifiable_threads,
        historical_resolved_threads=historical_resolved_threads,
    )
    parts = [make_report_marker("evolution", head_sha), "## Mira Finding Evolution", ""]
    parts.extend(
        _render_evolution_section(
            head_sha=head_sha,
            previous_sha=previous_sha,
            grouped=grouped,
        )[2:]
    )

    parts.extend(
        [
            "",
            "> Ambiguous or unverifiable findings are never presented as code fixes.",
        ]
    )
    return "\n".join(parts)


class ImpactMagnitude(enum.Enum):
    MINIMAL = "minimal"
    MODERATE = "moderate"
    MAJOR = "major"


@dataclass(frozen=True)
class LogicChange:
    path: str
    before: str = ""
    after: str = ""
    description: str = ""


@dataclass
class ImpactReport:
    head_sha: str
    magnitude: ImpactMagnitude
    changed_paths: list[str] = field(default_factory=list)
    visual_routes: list[str] = field(default_factory=list)
    route_evidence: dict[str, str] = field(default_factory=dict)
    route_urls: dict[str, str] = field(default_factory=dict)
    changed_pages: list[tuple[str, str]] = field(default_factory=list)
    endpoints: list[str] = field(default_factory=list)
    external_integrations: list[str] = field(default_factory=list)
    background_processes: list[str] = field(default_factory=list)
    data_config_paths: list[str] = field(default_factory=list)
    logic_changes: list[LogicChange] = field(default_factory=list)

    def surface_rows(self) -> list[tuple[str, str]]:
        """Return a small, deduplicated functional surface summary."""
        rows: list[tuple[str, str]] = []
        if self.visual_routes:
            routes: list[str] = []
            for route in self.visual_routes[:3]:
                if route in self.route_urls:
                    routes.append(f"[{_link_text(route)}](<{self.route_urls[route]}>)")
                else:
                    routes.append(f"`{_code_span(route)}`")
            if len(self.visual_routes) > 3:
                routes.append(f"+{len(self.visual_routes) - 3} more")
            rows.append(("User-facing routes", ", ".join(routes)))
        if self.endpoints:
            shown = [f"`{_code_span(value)}`" for value in self.endpoints[:3]]
            if len(self.endpoints) > 3:
                shown.append(f"+{len(self.endpoints) - 3} more")
            rows.append(("Public API", ", ".join(shown)))
        if self.external_integrations:
            shown = [f"`{_code_span(value)}`" for value in self.external_integrations[:3]]
            if len(self.external_integrations) > 3:
                shown.append(f"+{len(self.external_integrations) - 3} more")
            rows.append(("External integration", ", ".join(shown)))
        if self.background_processes:
            shown = [f"`{_code_span(value)}`" for value in self.background_processes[:3]]
            if len(self.background_processes) > 3:
                shown.append(f"+{len(self.background_processes) - 3} more")
            rows.append(("Background processing", ", ".join(shown)))
        if self.data_config_paths:
            count = len(self.data_config_paths)
            rows.append(
                ("Data / configuration", f"{count} relevant file{'s' if count != 1 else ''}")
            )
        return rows

    def technical_evidence_lines(self, limit: int = 8) -> list[str]:
        changes = [change for change in self.logic_changes if not _is_low_signal_path(change.path)]
        if not changes:
            return []
        parts = ["<details>", f"<summary>Technical evidence ({len(changes)} files)</summary>", ""]
        for change in changes[:limit]:
            line = f"- `{_code_span(change.path)}`"
            if change.description:
                line += f" — {_single_line(change.description, 220)}"
            parts.append(line)
        if len(changes) > limit:
            parts.append(f"- _…and {len(changes) - limit} more files_")
        parts.extend(["", "</details>"])
        return parts

    def to_markdown(self) -> str:
        parts = [
            make_report_marker("impact", self.head_sha),
            "## Mira Change Impact",
            "",
            f"Scope: `{self.head_sha[:12]}` · magnitude: **{self.magnitude.value}**",
            "",
            "> Static analysis only · **runtime-unverified**. Routes are affected surfaces, "
            "not proof that a deployed page rendered successfully.",
            "",
            "### Affected surfaces",
            "",
        ]
        rows = self.surface_rows()
        if rows:
            parts.extend(["| Surface | Impact |", "|---|---|"])
            parts.extend(f"| {surface} | {impact} |" for surface, impact in rows)
        else:
            parts.append(
                "No user-facing route, public API, or external integration was identified."
            )
        technical_evidence = self.technical_evidence_lines()
        if technical_evidence:
            parts.extend(["", *technical_evidence])
        return "\n".join(parts)


def _code_span(value: str, limit: int = 180) -> str:
    text = " ".join((value or "").split()).replace("`", "'").replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _link_text(value: str) -> str:
    return _single_line(value).replace("[", "\\[").replace("]", "\\]")


def _coverage_path(path: str) -> str:
    # Git allows backticks and line breaks in filenames. A code span with a
    # dynamic fence keeps the displayed path complete and inert in Markdown.
    path = path.replace("\r", "\\r").replace("\n", "\\n")
    fence = "`" * (max(map(len, re.findall(r"`+", path)), default=0) + 1)
    return f"{fence} {path} {fence}"


def _github_source(repository: str, sha: str, path: str, line: int, *, label: str = "") -> str:
    """Format a pinned file location. Incomplete references cannot certify a rejection."""
    if not (
        isinstance(repository, str)
        and isinstance(sha, str)
        and isinstance(path, str)
        and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository)
        and repository.rsplit("/", 1)[1] not in {".", ".."}
        and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha or "", re.I)
        and path
        and not any(part in {"", ".", ".."} for part in path.split("/"))
        and type(line) is int
        and line > 0
    ):
        return ""
    label = _link_text(label or f"{repository}@{sha[:12]} · {path}:{line}")
    return f"[{label}](https://github.com/{repository}/blob/{sha}/{quote(path)}#L{line})"


def _decision_key(path: str, line: int, title: str) -> tuple[str, int, str]:
    return path, line, " ".join(title.casefold().split())


def mark_unanchorable_verdicts(verification: dict, dropped: list[ReviewComment]) -> None:
    """Keep a proven finding actionable when GitHub cannot anchor its range."""
    dropped_keys = {_decision_key(c.path, c.line, c.title): c for c in dropped}
    for row in verification.get("verdicts") or []:
        if not isinstance(row, dict) or not (
            row.get("disposition") == "accepted"
            or (not row.get("disposition") and row.get("stage") == "self_critique_verified")
        ):
            continue
        comment = dropped_keys.get(
            _decision_key(row.get("path", ""), row.get("line", 0), row.get("title") or "")
        )
        if comment is not None:
            row["publication_status"] = "unanchorable"
            row["publication_reason"] = (
                "Verified, but GitHub cannot anchor this range in the PR diff."
            )
            row["severity"] = comment.severity.name.lower()
            if comment.end_line:
                row["end_line"] = comment.end_line


@dataclass
class _FindingDecision:
    path: str
    line: int
    title: str
    reason: str
    severity: str = ""
    sources: tuple[str, ...] = ()
    display_title: str = ""
    unanchorable: bool = False
    category: str = ""

    @property
    def key(self) -> tuple[str, int, str]:
        return _decision_key(self.path, self.line, self.title)

    def markdown(self, label: str, byte_budget: int) -> str:
        location = f"{self.path}:{self.line}" if self.line > 0 else self.path
        line = f"- **{label}** · {_link_text(self.display_title or self.title)} · `{_code_span(location)}`"
        if self.reason:
            line += " — " + _link_text(self.reason)
        remaining = byte_budget - len(line.encode()) - 80
        for index, source in enumerate(self.sources):
            remaining -= len(source.encode()) + 4
            if remaining < 0:
                omitted = len(self.sources) - index
                line += f" · {omitted} more source{'s' if omitted != 1 else ''} in the manifest"
                break
            line += (" · " if index == 0 else ", ") + source
        return line


_DECISION_LABELS = {
    "new": "New findings",
    "prior": "Open prior findings",
    "pending": "Pending evidence",
    "discarded": "Discarded with evidence",
}


def _finding_decisions(
    manifest: dict,
    comments: list[ReviewComment],
    prior: list[ThreadDecision],
    previously_resolved: set[str],
    held: list[ReviewComment],
) -> tuple[dict[str, list[_FindingDecision]], dict[tuple[str, int, str], str]]:
    # The reviewer and the verifier can name the same candidate. Use its exact
    # position as well as its title: distinct findings can share a line.
    findings: dict[tuple[str, int, str], tuple[str, _FindingDecision]] = {}
    for comment in held:
        entry = _FindingDecision(
            comment.path, comment.line, comment.title, "Additional evidence is needed."
        )
        findings[entry.key] = ("pending", entry)

    accepted: dict[tuple[str, int, str], _FindingDecision] = {}
    public_titles: dict[tuple[str, int, str], str] = {}
    verification = manifest.get("finding_verification") or {}
    own_repository = manifest["repository"].casefold()
    linked = {
        key: row["thread_history"]["thread_id"]
        for key, row in _queue_rows(verification).items()
        if (row.get("thread_delivery") or {}).get("linked")
        and (row.get("thread_history") or {}).get("thread_id")
    }

    foreign_context_read = any(
        isinstance(ref, dict)
        and ref.get("path")
        and ref.get("sha")
        and ref.get("repository")
        and str(ref["repository"]).casefold() != own_repository
        and ref.get("kind") != "pending"
        for refs in (manifest.get("related_context") or [], verification.get("sources") or [])
        for ref in refs
    )

    def restrict_public_prose(entry: _FindingDecision, label: str, reason: str) -> None:
        # Preserve the original title and rationale in the authenticated manifest.
        # Different claims at the same anchor need distinct public references.
        reference = hashlib.sha256(entry.key[2].encode()).hexdigest()[:12]
        entry.display_title = f"{label} ({reference})"
        entry.reason = reason
        public_titles[entry.key] = entry.display_title

    for row in verification.get("verdicts", []):
        if not isinstance(row, dict) or not row.get("title") or not row.get("path"):
            continue
        sources = []
        private_refs = []
        pinned = False
        for ref in row.get("sources") or []:
            if not isinstance(ref, dict):
                continue
            repository = ref.get("repository") or ""
            link = _github_source(
                repository, ref.get("sha", ""), ref.get("path", ""), ref.get("line", 0)
            )
            pinned = pinned or bool(link)
            if str(repository).casefold() != own_repository:
                private_refs.append(ref)
            elif link and link not in sources:
                sources.append(link)
        reason = row.get("reason") or ""
        entry = _FindingDecision(
            row["path"],
            row.get("line") or 0,
            row["title"],
            reason,
            sources=tuple(sources),
            category=str(row.get("category") or ""),
        )
        # A grader can read a private consumer and cite only the local anchor.
        inspected_foreign = any(
            isinstance(ref, dict)
            and ref.get("repository")
            and str(ref["repository"]).casefold() != own_repository
            for ref in row.get("inspected_sources") or []
        )
        if private_refs or inspected_foreign or (row.get("queue_status") and foreign_context_read):
            restrict_public_prose(entry, "Cross-repository finding", _PRIVATE_EVIDENCE_NOTE)
            if row.get("queue_status") == "confirmed" and (
                brief := read_brief(
                    manifest["repository"], manifest["head_sha"], entry.path, entry.line, row
                )
            ):
                # Keep the restriction flag: all original prose and patches stay private.
                public_titles[entry.key] = entry.display_title = brief["title"]
                entry.reason = brief["reason"]
        disposition = row.get("disposition")
        if disposition == "accepted" or (
            not disposition and row.get("stage") == "self_critique_verified"
        ):
            accepted[entry.key] = entry
            if row.get("publication_status") == "unanchorable":
                publication_reason = (
                    row.get("publication_reason")
                    or "Verified, but GitHub cannot anchor the comment."
                )
                entry.reason = f"{publication_reason} {entry.reason}".strip()
                entry.unanchorable = True
                entry.severity = (row.get("severity") or "").lower()
                findings[entry.key] = ("pending", entry)
            else:
                findings.pop(entry.key, None)
        else:
            # Older "unsupported" grades have no per-finding source. Neither
            # those nor a failed lookup demonstrate that the claim was false.
            group = (
                "discarded"
                if disposition == "discarded" and pinned and reason.strip()
                else "pending"
            )
            findings[entry.key] = (group, entry)

    for comment in comments:
        entry = _FindingDecision(
            comment.path,
            comment.line,
            comment.title,
            comment.body,
            comment.severity.name.lower(),
            category=comment.category,
        )
        if verdict := accepted.get(entry.key):
            entry.reason = verdict.reason or entry.reason
            entry.sources = verdict.sources
            entry.display_title = verdict.display_title
        findings[entry.key] = ("prior" if entry.key in linked else "new", entry)

    # An interrupted verifier may leave no citations for a draft that already
    # saw private source. A pending lookup without source never exposed that data.
    if foreign_context_read:
        for group, item in findings.values():
            if group == "pending" and not (item.sources or item.unanchorable or item.display_title):
                restrict_public_prose(
                    item,
                    "Unverified candidate",
                    "See the coverage manifest for the candidate details.",
                )

    represented = {thread_id for key, thread_id in linked.items() if key in findings}
    for thread in prior:
        if thread.thread_id in represented:
            continue
        status = thread.status or ("fixed_by_code" if thread.fixed else "still_present")
        if thread.thread_id in previously_resolved or status in {
            "fixed_by_code",
            "resolved_before_audit",
        }:
            continue
        metadata = parse_bot_comment_metadata(thread.body)
        entry = _FindingDecision(
            thread.path,
            thread.line,
            _thread_title(thread.body),
            thread.evidence,
            metadata["severity"],
            category=metadata["category"],
        )
        if entry.key in public_titles:
            entry.display_title = public_titles[entry.key]
            entry.reason = _PRIVATE_EVIDENCE_NOTE
        group = "pending" if status == "unverifiable" else "prior"
        if status == "rejected_false_positive":
            if entry.key in findings and findings[entry.key][0] == "new":
                continue
            verified_sources = tuple(
                link
                for ref in thread.sources
                if ref.get("repository") == manifest["repository"]
                and ref.get("sha") == manifest["head_sha"]
                if (
                    link := _github_source(
                        ref["repository"], ref["sha"], ref.get("path", ""), ref.get("line", 0)
                    )
                )
            )
            group = "discarded" if verified_sources and thread.evidence.strip() else "pending"
            entry.sources = verified_sources
        findings[entry.key] = (group, entry)

    groups: dict[str, list[_FindingDecision]] = {key: [] for key in _DECISION_LABELS}
    for group, item in findings.values():
        groups[group].append(item)
    return groups, public_titles


def _unresolved_lookup(verification: dict) -> bool:
    return verification.get("status") in {"partial", "unavailable", "budget_exhausted"} and not any(
        row.get("disposition") for row in verification.get("verdicts", []) if isinstance(row, dict)
    )


def _queue_rows(verification: dict) -> dict[tuple[str, int, str], dict]:
    return {
        _decision_key(
            row["path"], row.get("line") or 0, row.get("candidate_label", row["title"])
        ): row
        for row in verification.get("verdicts", [])
        if isinstance(row, dict)
        and row.get("path")
        and row.get("queue_status")
        and row.get("title")
    }


def _pending_counts(
    manifest: dict, groups: dict[str, list[_FindingDecision]]
) -> tuple[int, int, int]:
    """Count queue outcomes only where they actually overlap pending evidence."""
    pending = {item.key for item in groups["pending"] if not item.unanchorable}
    rows = _queue_rows(manifest.get("finding_verification") or {})
    pending.difference_update(key for key, row in rows.items() if row.get("technical_block"))
    # The initial queue has counts only. Once projected, a prior thread can
    # absorb a candidate that is no longer part of the pending group.
    counts = (
        Counter(row["queue_status"] for key, row in rows.items() if key in pending)
        if rows
        else (manifest.get("finding_queue") or {}).get("counts", {})
    )
    automatic = counts.get("queued", 0) + counts.get("running", 0)
    return len(pending), automatic, counts.get("inconclusive", 0)


def _technical_assessment(
    manifest: dict,
    groups: dict[str, list[_FindingDecision]],
    *,
    failed_chunks: int,
    total_chunks: int,
    security_failed: bool,
    dependency_failed: bool,
    failure_notice: str,
) -> tuple[int, str, tuple[str, ...]]:
    """Assess confidence and approval independently from the same revision evidence."""
    counts = manifest["counts"]
    reviewed = counts["reviewed"]
    limits: list[tuple[int, str]] = []
    approval_reasons: list[str] = []

    def block(code: str, explanation: str, score: int = 3) -> None:
        approval_reasons.append(code)
        limits.append((score, explanation))

    if not reviewed:
        block("no_files_reviewed", "No files were reviewed", 1)
    if not manifest["inventory_complete"]:
        block("inventory_incomplete", "the file inventory is incomplete")
    for status in ("pending", "failed"):
        if count := counts[status]:
            block(f"files_{status}", f"{count} file{'s' if count != 1 else ''} {status}")
    if not manifest.get("complete") and not (approval_reasons or manifest.get("related_pending")):
        block("coverage_incomplete", "coverage is incomplete")
    if failed_chunks:
        block("chunks_failed", f"{failed_chunks} of {total_chunks} review chunks failed")
    if failure_notice:
        block("review_failed", "the review failed")
    if security_failed:
        block("security_failed", "the security pass did not finish")
    if dependency_failed or manifest.get("related_pending"):
        block("dependencies_incomplete", "dependency or consumer evidence is incomplete")
    promotion = manifest.get("promotion_review") or {}
    if promotion.get("scope_changed"):
        block("scope_changed", "the release candidate changed and needs a new pin")
    if count := promotion.get("unresolved_source"):
        block("unresolved_source", f"{count} open source discussions on identical code")
    if promotion.get("history_unavailable"):
        block("history_unavailable", "the promotion history could not be checked")
    if conflicts := promotion.get("conflicts"):
        count = len(conflicts)
        block(
            "promotion_conflicts", f"{count} conflicting prior decision{'s' if count != 1 else ''}"
        )
    verification = manifest.get("finding_verification") or {}
    queue_counts = (manifest.get("finding_queue") or {}).get("counts", {})
    automated = queue_counts.get("queued", 0) + queue_counts.get("running", 0)
    blocked = (manifest.get("finding_queue") or {}).get("technical_blocks", 0)
    human = queue_counts.get("inconclusive", 0) - blocked
    if verification.get("prior_inventory") == "unavailable":
        block(
            "prior_inventory_unavailable", "the inventory of prior PR threads could not be checked"
        )
    if automated:
        block(
            "verification_running",
            f"finding verification in progress ({finding_progress_text(queue_counts, blocked)})",
        )
    if blocked:
        block(
            "verification_blocked",
            f"technical limits blocked verification of {blocked} candidate{'s' if blocked != 1 else ''}",
        )
    if human:
        block(
            "human_review",
            f"{human} {'question needs' if human == 1 else 'questions need'} human review",
        )
    if (
        manifest.get("verification_pending")
        and not (automated or human or blocked)
        and verification.get("prior_inventory") != "unavailable"
    ):
        block(
            "verification_pending",
            "the verifier needs more evidence"
            if groups["pending"]
            else "the finding verifier did not finish",
        )
    if _unresolved_lookup(verification):
        block("lookup_incomplete", "the finding verifier's source lookup was incomplete")
    unanchorable = [item for item in groups["pending"] if item.unanchorable]
    if unanchorable:
        count = len(unanchorable)
        block(
            "unanchorable",
            f"GitHub cannot anchor {count} verified finding{'s' if count != 1 else ''}",
        )
    pending, verifying, possible = _pending_counts(manifest, groups)
    # Only subtract candidates already accounted for by a blocking queue count.
    count = pending - min(automated, verifying) - min(human, possible)
    if count > 0:
        block(
            "missing_evidence",
            f"{count} {'candidate needs' if count == 1 else 'candidates need'} evidence",
        )
    if groups["prior"]:
        count = len(groups["prior"])
        block(
            "prior_findings",
            f"{count} prior {'finding needs' if count == 1 else 'findings need'} attention",
        )
    # Ordinary suggestions and nitpicks remain advisory. A confirmed queue
    # verdict must still block even if a prior thread absorbed its display row.
    if queue_counts.get("confirmed") or any(
        item.severity in {"warning", "blocker"} or item.category.casefold() == "security"
        for item in groups["new"]
    ):
        approval_reasons.append("confirmed_findings")
    active = groups["new"] + groups["prior"] + unanchorable
    blockers = sum(item.severity == "blocker" for item in active)
    warnings = sum(item.severity == "warning" for item in active)
    if blockers:
        limits.append((2, f"{blockers} open blocker{'s' if blockers != 1 else ''}"))
    elif warnings >= 3:
        limits.append((3, f"{warnings} open warnings"))
    elif groups["new"]:
        count = len(groups["new"])
        limits.append((4, f"{count} new finding{'s' if count != 1 else ''} to review"))
    elif queue_counts.get("confirmed") and not active:
        limits.append((4, "confirmed findings need review"))
    reasons = [text for score, text in limits]
    if reviewed:
        reasons.insert(0, f"{reviewed} file{'s' if reviewed != 1 else ''} reviewed")
    if not limits:
        reasons.append("no open findings")
    score = min((score for score, _ in limits), default=5)
    return score, ", ".join(reasons) + ".", tuple(approval_reasons)


@dataclass
class TechnicalVerdict:
    score: int
    reason: str
    groups: dict[str, list[_FindingDecision]]
    public_titles: dict[tuple[str, int, str], str]
    approval_reasons: tuple[str, ...]

    @property
    def approval_allowed(self) -> bool:
        return not self.approval_reasons

    @property
    def approval_label(self) -> str:
        return "MIRA approval: ELIGIBLE" if self.approval_allowed else "MIRA approval: BLOCKED"

    def record(self) -> dict:
        return {
            "score": self.score,
            "reason": self.reason,
            "approval_allowed": self.approval_allowed,
            "approval_reasons": list(self.approval_reasons),
            "counts": {key: len(items) for key, items in self.groups.items()},
        }

    def new_findings(self, comments: list[ReviewComment]) -> list[ReviewComment]:
        keys = {item.key for item in self.groups["new"]}
        unique = {}
        for comment in comments:
            key = _decision_key(comment.path, comment.line, comment.title)
            if key in keys:
                unique.setdefault(key, comment)
        return list(unique.values())

    def public_review(self, result: ReviewResult) -> ReviewResult:
        if not self.public_titles:
            return result
        manifest = result.coverage_manifest or {}
        link = (
            f"[Open the full evidence]({manifest['url']})."
            if manifest.get("url")
            else f"See coverage manifest `{manifest.get('id', '')}` in the Mira dashboard."
        )
        comments = []
        local_briefs = {
            key: brief
            for key, row in _queue_rows(manifest.get("finding_verification") or {}).items()
            if row.get("queue_status") == "confirmed"
            and (
                brief := read_brief(
                    manifest["repository"], manifest["head_sha"], row["path"], row["line"], row
                )
            )
        }
        for comment in result.comments:
            key = _decision_key(comment.path, comment.line, comment.title)
            title = self.public_titles.get(key)
            if title is not None:
                comment = replace(
                    comment,
                    title=title,
                    body=local_briefs[key]["reason"]
                    if key in local_briefs
                    else f"The evidence is in another repository. {link}",
                    agent_prompt=None,
                    suggestion=None,
                    existing_code="",
                )
            comments.append(comment)
        # Summaries and key issues are independently generated text; they can
        # repeat the same restricted evidence without naming its source.
        summary = f"Technical approval confidence {self.score}/5. {self.reason} {link}"
        issues = []
        for issue in result.key_issues:
            candidates = [c for c in comments if c.path == issue.path]
            if candidates:
                target = min(candidates, key=lambda c: abs(c.line - issue.line))
                issues.append(KeyIssue(target.title, issue.path, issue.line))
        return ReviewResult(
            comments=comments,
            key_issues=issues,
            summary=summary if result.summary else "",
            pr_summary_block=summary if result.pr_summary_block else "",
        )


def assess_technical_review(
    manifest: dict,
    *,
    comments: list[ReviewComment],
    prior: list[ThreadDecision],
    previously_resolved: set[str],
    held: list[ReviewComment],
    failed_chunks: int,
    total_chunks: int,
    security_failed: bool,
    dependency_failed: bool,
    walkthrough_confidence: WalkthroughConfidenceScore | None,
    failure_notice: str = "",
) -> TechnicalVerdict:
    groups, public_titles = _finding_decisions(manifest, comments, prior, previously_resolved, held)
    score, reason, approval_reasons = _technical_assessment(
        manifest,
        groups,
        failed_chunks=failed_chunks,
        total_chunks=total_chunks,
        security_failed=security_failed,
        dependency_failed=dependency_failed,
        failure_notice=failure_notice,
    )
    if walkthrough_confidence is not None and walkthrough_confidence.score < score:
        score = walkthrough_confidence.score
        reason += (
            " The walkthrough also identified concerns."
            if public_titles
            else " " + _single_line(walkthrough_confidence.reason, 450)
        )
    return TechnicalVerdict(score, reason, groups, public_titles, approval_reasons)


def prior_finding_records(
    threads: list[ThreadDecision], previously_resolved: set[str]
) -> list[dict]:
    return [
        {
            "thread_id": t.thread_id,
            "path": t.path,
            "line": t.line,
            "title": _thread_title(t.body),
            "severity": parse_bot_comment_metadata(t.body)["severity"],
            "status": t.status or ("fixed_by_code" if t.fixed else "still_present"),
            "reason": t.evidence,
            "sources": list(t.sources),
            "previously_resolved": t.thread_id in previously_resolved,
        }
        for t in threads
    ]


def _decision_lines(
    groups: dict[str, list[_FindingDecision]], manifest: dict, *, byte_budget: int
) -> list[str]:
    decision_labels = dict(_DECISION_LABELS)
    if any(
        (row.get("thread_delivery") or {}).get("linked")
        for row in _queue_rows(manifest.get("finding_verification") or {}).values()
    ):
        decision_labels["prior"] = "Prior findings needing attention"
    lines = [
        "",
        " · ".join(f"**{label}:** {len(groups[key])}" for key, label in decision_labels.items()),
    ]
    if not any(groups.values()):
        return lines
    link = (
        f"[All candidate verdicts and sources]({manifest['url']})"
        if manifest["url"]
        else f"Coverage manifest `{manifest['id']}` (Mira dashboard)"
    )
    if groups["prior"]:
        link += f" · [PR review threads](https://github.com/{manifest['repository']}/pull/{manifest['pr_number']}/files)"
    lines.extend(["", link, ""])
    # Show one example from each category even when a large group overflows.
    preview_budget = (byte_budget - len("\n".join(lines).encode()) - 500) // sum(
        bool(items) for items in groups.values()
    )
    for key, items in groups.items():
        if items:
            lines.append(items[0].markdown(decision_labels[key], preview_budget))
    remaining = sum(max(0, len(items) - 1) for items in groups.values())
    if remaining:
        lines.extend(
            ["", "<details>", f"<summary>More finding decisions ({remaining})</summary>", ""]
        )
        size = len("\n".join(lines).encode())
        shown = 0
        for key, items in groups.items():
            for item in items[1:]:
                line = item.markdown(decision_labels[key], byte_budget - size)
                size += len(line.encode()) + 1
                if size > byte_budget:
                    break
                lines.append(line)
                shown += 1
        if remaining > shown:
            lines.append(
                f"\n{remaining - shown} additional decisions exceed the comment size limit. {link}"
            )
        lines.extend(["", "</details>"])
    return lines


def _coverage_manifest_lines(manifest: dict, *, byte_budget: int) -> list[str]:
    sections: list[str] = []
    groups: dict[str, list[dict]] = {"reviewed": [], "ignored": [], "pending": [], "failed": []}
    for entry in manifest["files"]:
        groups[entry["status"]].append(entry)
    for label, entries in (
        ("Files reviewed", groups["reviewed"]),
        ("Files ignored", groups["ignored"]),
        ("Files pending or failed", [*groups["pending"], *groups["failed"]]),
    ):
        if not entries:
            continue
        sections.extend(["", "<details>", f"<summary>{label} ({len(entries)})</summary>", ""])
        for entry in entries:
            reason = _link_text(entry["reason"]) if entry["reason"] else ""
            suffix = f" — {reason}" if reason else ""
            sections.append(f"- {_coverage_path(entry['path'])}{suffix}")
        sections.extend(["", "</details>"])

    link = (
        f"[Open complete coverage manifest]({manifest['url']})"
        if manifest["url"]
        else f"Complete coverage manifest: `{manifest['id']}` (Mira dashboard)"
    )
    suffix = f"/advisory-jobs/coverage/{manifest['id']}"
    if (url := manifest.get("url", "")) and url.endswith(suffix):
        link += f" · [Machine-readable evidence]({url.removesuffix(suffix)}/api/review-coverage/{manifest['id']})"
    if len("\n".join(sections).encode("utf-8")) > byte_budget:
        return ["", "The complete file lists are available in the coverage manifest.", "", link]
    return [*sections, "", link]


def _route_from_path(path: str, registered_files: set[str]) -> str | None:
    normalized = path.replace("\\", "/")
    if _NEXT_ROOT_PAGE_RE.search(normalized):
        return "/"
    match = _NEXT_PAGE_RE.search(normalized)
    if match:
        segments = []
        for segment in match.group(1).split("/"):
            if (segment.startswith("(") and segment.endswith(")")) or segment.startswith("@"):
                continue
            segment = re.sub(r"^\((?:\.{1,3})\)", "", segment)
            if segment:
                segments.append(segment)
        return "/" + "/".join(segments)
    match = _PAGES_PAGE_RE.search(normalized)
    if match:
        if normalized not in registered_files:
            return None
        page = match.group(1)
        if page.startswith(("api/", "_app", "_document", "_error")):
            return None
        if page.endswith("/index"):
            page = page[: -len("/index")]
        elif page == "index":
            page = ""
        return "/" + page

    # A changed private route component belongs to the nearest App Router
    # ancestor. For example app/(main)/casino/[gameCode]/_components/dialog.tsx
    # affects /casino/[gameCode], while app/_contexts remains cross-cutting and
    # is intentionally not invented as a route.
    app_marker = "/app/"
    if normalized.startswith("app/"):
        relative = normalized[len("app/") :]
    elif app_marker in normalized:
        relative = normalized.split(app_marker, 1)[1]
    else:
        return None
    directories = relative.split("/")[:-1]
    route_segments: list[str] = []
    found_private_boundary = False
    for segment in directories:
        if (segment.startswith("(") and segment.endswith(")")) or segment.startswith("@"):
            continue
        if segment.startswith("_"):
            found_private_boundary = True
            break
        route_segments.append(segment)
    if found_private_boundary and route_segments:
        return "/" + "/".join(route_segments)
    return None


def _full_route_url(path: str, route: str, web_base_urls: dict[str, str]) -> str | None:
    normalized = path.replace("\\", "/").strip("/")
    roots = sorted(web_base_urls, key=len, reverse=True)
    for root in roots:
        clean_root = root.replace("\\", "/").strip("/")
        if normalized == clean_root or normalized.startswith(clean_root + "/"):
            base = web_base_urls[root].rstrip("/")
            return base + (route if route != "/" else "/")
    return None


def _hunk_text(file_diff: FileDiff) -> str:
    return "\n".join(hunk.content for hunk in file_diff.hunks)


def _changed_lines(file_diff: FileDiff) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    added: list[str] = []
    for hunk in file_diff.hunks:
        for line in hunk.content.splitlines():
            if line.startswith("---") or line.startswith("+++"):
                continue
            if line.startswith("-"):
                value = line[1:].strip()
                if value:
                    removed.append(value)
            elif line.startswith("+"):
                value = line[1:].strip()
                if value:
                    added.append(value)
    return removed, added


def _join_route(base: str, child: str) -> str:
    pieces = [piece.strip("/") for piece in (base, child) if piece.strip("/")]
    return "/" + "/".join(pieces) if pieces else "/"


def _extract_endpoints(path: str, text: str) -> set[str]:
    endpoints: set[str] = set()
    controller_match = re.search(r"@Controller\(\s*['\"]([^'\"]*)['\"]\s*\)", text)
    controller = controller_match.group(1) if controller_match else ""
    for match in re.finditer(
        r"@(Get|Post|Put|Patch|Delete|Options|Head)\(\s*(?:['\"]([^'\"]*)['\"])?\s*\)",
        text,
    ):
        endpoints.add(f"{match.group(1).upper()} {_join_route(controller, match.group(2) or '')}")
    for match in re.finditer(
        r"@(?:router|app)\.(get|post|put|patch|delete|options|head)\(\s*['\"]([^'\"]+)['\"]",
        text,
        re.IGNORECASE,
    ):
        endpoints.add(f"{match.group(1).upper()} {match.group(2)}")
    for match in re.finditer(
        r"\b(?:app|router)\.(get|post|put|patch|delete|options|head)\(\s*['\"]([^'\"]+)['\"]",
        text,
        re.IGNORECASE,
    ):
        endpoints.add(f"{match.group(1).upper()} {match.group(2)}")
    for match in re.finditer(
        r"\b([A-Za-z_$][\w$]*)\s*:\s*(?:public|protected|private|admin|authed)Procedure\b",
        text,
    ):
        endpoints.add(f"tRPC {path}#{match.group(1)}")
    return endpoints


def _extract_external_integrations(path: str, text: str) -> set[str]:
    if _is_low_signal_path(path):
        return set()
    urls = {
        match.rstrip(".,;)")
        for match in re.findall(r"https?://[^\s'\"`]+", text)
        if not match.startswith(("http://localhost", "https://localhost"))
    }
    if not urls:
        return set()
    method_match = re.search(
        r"\bmethod\s*:\s*['\"](GET|POST|PUT|PATCH|DELETE|OPTIONS|HEAD)['\"]",
        text,
        re.IGNORECASE,
    )
    method = method_match.group(1).upper() if method_match else "HTTP"
    return {f"{method} {url}" for url in urls}


def _is_low_signal_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    filename = normalized.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{normalized}"
        or "/test/" in f"/{normalized}"
        or filename.endswith((".spec.ts", ".spec.tsx", ".test.ts", ".test.tsx", ".spec.py"))
        or normalized.startswith("docs/")
        or "/docs/" in normalized
        or normalized.endswith((".md", ".snap"))
        or "/migrations/meta/" in normalized
    )


def _is_background_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    return bool(
        re.search(r"/(?:workers?|jobs?|cron|queues?)/", normalized)
        or re.search(r"(?:worker|job|consumer)\.[^.]+$", normalized)
    )


def _is_data_or_config_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    return any(
        token in normalized
        for token in (
            "/migrations/",
            "/schema/",
            ".schema.",
            "/config/",
            ".env",
            "/pulumi/",
            "infrastructure/",
        )
    )


def _classify_magnitude(
    changed_paths: list[str],
    routes: set[str],
    endpoints: set[str],
    external_integrations: set[str],
    background_processes: set[str],
    data_config_paths: set[str],
    lines: int,
) -> ImpactMagnitude:
    lower_paths = "\n".join(changed_paths).lower()
    critical_terms = (
        "migration",
        "/schema",
        "auth",
        "wallet",
        "payment",
        "kyc",
        "permission",
        "security",
    )
    shared_terms = ("packages/", "shared/", "design-system", "contracts/")
    if (
        any(term in lower_paths for term in critical_terms)
        or len(routes) >= 3
        or len(changed_paths) > 20
        or lines > 800
    ):
        return ImpactMagnitude.MAJOR
    if (
        routes
        or endpoints
        or external_integrations
        or background_processes
        or data_config_paths
        or any(term in lower_paths for term in shared_terms)
        or len(changed_paths) > 5
        or lines > 200
    ):
        return ImpactMagnitude.MODERATE
    return ImpactMagnitude.MINIMAL


def analyze_pr_impact(
    diff_text: str,
    *,
    head_sha: str,
    walkthrough: WalkthroughResult | None = None,
    blast_radius_paths: list[str] | None = None,
    web_base_urls: dict[str, str] | None = None,
    registered_page_paths: tuple[str, ...] = (),
) -> ImpactReport:
    """Build a deterministic impact report from the PR diff and indexed dependents."""
    patch = parse_diff(diff_text)
    descriptions = {
        entry.path: entry.description for entry in (walkthrough.file_changes if walkthrough else [])
    }
    changed_paths = [file.path for file in patch.files]
    route_evidence: dict[str, str] = {}
    route_urls: dict[str, str] = {}
    pages: set[tuple[str, str]] = set()
    registered_files = set(registered_page_paths)
    registered_pages = {
        (app_root_for_path(path), route)
        for path in registered_files
        if not _is_low_signal_path(path) and (route := _route_from_path(path, registered_files))
    }
    used_helpers = navigation_helpers_by_app(
        file for file in patch.files if registered_pages and not _is_low_signal_path(file.path)
    )
    endpoints: set[str] = set()
    external_integrations: set[str] = set()
    background_processes: set[str] = set()
    data_config_paths: set[str] = set()
    logic_changes: list[LogicChange] = []
    total_lines = 0

    for file in patch.files:
        total_lines += file.total_changes
        route = (
            None
            if _is_low_signal_path(file.path)
            else _route_from_path(file.path, registered_files)
        )
        if route:
            is_page = bool(
                _NEXT_ROOT_PAGE_RE.search(file.path)
                or _NEXT_PAGE_RE.search(file.path)
                or _PAGES_PAGE_RE.search(file.path)
            )
            if is_page and file.change_type.value != "deleted":
                pages.add((app_root_for_path(file.path).rpartition("/")[2], route))
                route_evidence[route] = "direct page change"
            else:
                route_evidence.setdefault(route, "direct route component change")
            full_url = _full_route_url(file.path, route, web_base_urls or {})
            if full_url:
                route_urls[route] = full_url
        if registered_pages and not _is_low_signal_path(file.path):
            app = app_root_for_path(file.path)
            for destination in changed_navigation_targets(file, used_helpers.get(app, set())):
                if (app, destination) not in registered_pages:
                    continue
                pages.add((app.rpartition("/")[2], destination))
                route_evidence[destination] = "navigation destination in changed code"
                if url := _full_route_url(file.path, destination, web_base_urls or {}):
                    route_urls[destination] = url
        text = _hunk_text(file)
        endpoints.update(_extract_endpoints(file.path, text))
        external_integrations.update(_extract_external_integrations(file.path, text))
        if _is_background_path(file.path) and not _is_low_signal_path(file.path):
            background_processes.add(file.path.rsplit("/", 1)[-1])
        if _is_data_or_config_path(file.path) and not _is_low_signal_path(file.path):
            data_config_paths.add(file.path)
        removed, added = _changed_lines(file)
        logic_changes.append(
            LogicChange(
                path=file.path,
                before=removed[0] if removed else "",
                after=added[0] if added else "",
                description=descriptions.get(file.path, ""),
            )
        )

    for path in blast_radius_paths or []:
        route = None if _is_low_signal_path(path) else _route_from_path(path, registered_files)
        if route and route not in route_evidence:
            route_evidence[route] = "inferred from indexed dependency"
            full_url = _full_route_url(path, route, web_base_urls or {})
            if full_url:
                route_urls[route] = full_url

    routes = set(route_evidence)
    magnitude = _classify_magnitude(
        changed_paths,
        routes,
        endpoints,
        external_integrations,
        background_processes,
        data_config_paths,
        total_lines,
    )
    return ImpactReport(
        head_sha=head_sha,
        magnitude=magnitude,
        changed_paths=changed_paths,
        visual_routes=sorted(routes),
        route_evidence=route_evidence,
        route_urls=route_urls,
        changed_pages=sorted(pages),
        endpoints=sorted(endpoints),
        external_integrations=sorted(external_integrations),
        background_processes=sorted(background_processes),
        data_config_paths=sorted(data_config_paths),
        logic_changes=logic_changes,
    )


def _scope_line(impact: ImpactReport, flows: list[dict] | None) -> str:
    """Name a product area without turning a component's directory into a URL."""
    from mira.core.flow_orchestrator import domain_for_path

    frequency = Counter(
        domain_for_path(path) for path in impact.changed_paths if not _is_low_signal_path(path)
    )
    domains = {f["id"] for f in (flows or []) if isinstance(f.get("id"), str)} or set(frequency)
    domains -= {"shared", "contracts", "trpc"}
    ordered = sorted(domains, key=lambda d: (d not in _FLOW_LABELS, -frequency[d], d))
    labels = [_public_prose(narrative_flow_label(d), 45) for d in ordered[:3]]
    if len(ordered) > 3:
        labels.append(f"{len(ordered) - 3} other areas")
    pages = [
        (f"{_public_prose(app, 45)} · " if app else "") + f"`{_code_span(route, 100)}`"
        for app, route in impact.changed_pages[:3]
    ]
    if pages:
        areas = " · " + ", ".join(labels) if labels else ""
        return "📍 **Where** · " + ", ".join(pages) + areas
    surfaces = labels
    if impact.endpoints:
        surfaces.append("API")
    elif impact.background_processes:
        surfaces.append("Background processing")
    elif impact.visual_routes or any(
        _PAGES_PAGE_RE.search(path) and not _is_low_signal_path(path)
        for path in impact.changed_paths
    ):
        surfaces.append("Web components (page unconfirmed)")
    elif not surfaces and impact.data_config_paths:
        surfaces.append("Data and configuration")
    if (
        not surfaces
        and impact.changed_paths
        and all(_is_low_signal_path(p) for p in impact.changed_paths)
    ):
        surfaces.append("Tests and documentation")
    return "📍 **Where** · " + ", ".join(surfaces) if surfaces else ""


def _approval_actions(verdict: TechnicalVerdict, manifest: dict) -> list[str]:
    """Publish one consolidated task list only after the automatic checks settle."""
    queue = (manifest.get("finding_queue") or {}).get("counts", {})
    if verdict.approval_allowed or queue.get("queued") or queue.get("running"):
        return []
    reasons = set(verdict.approval_reasons)
    lines = ["", "**Actions before approval**", ""]
    author = []
    if reasons & {"confirmed_findings", "unanchorable"}:
        author.append("address the confirmed findings")
    verified = _queue_rows(manifest.get("finding_verification") or {})
    if prior := sum(
        verified.get(item.key, {}).get("queue_status") != "confirmed"
        for item in verdict.groups["prior"]
    ):
        author.append(f"resolve {prior} prior finding{'s' if prior != 1 else ''} with evidence")
    if author:
        lines.append("- **Author** · " + " and ".join(author).capitalize() + ".")

    human = []
    pending, _, overlapping = _pending_counts(manifest, verdict.groups)
    possible = queue.get("inconclusive", 0) - (manifest.get("finding_queue") or {}).get(
        "technical_blocks", 0
    )
    if pending:
        task = f"provide evidence for {pending} item{'s' if pending != 1 else ''}"
        if possible and possible == overlapping and possible <= pending:
            task += f", including {possible} review question{'s' if possible != 1 else ''}"
        if possible:
            rows = (manifest.get("finding_verification") or {}).get("verdicts") or []
            task += (
                " in the review summary"
                if any(
                    row.get("delivery_scope") == "summary" and not row.get("technical_block")
                    for row in rows
                )
                else " in the review conversations"
            )
        human.append(task)
    if possible > pending or possible > overlapping:
        human.append(f"answer {possible} review question{'s' if possible != 1 else ''}")
    if conflicts := (manifest.get("promotion_review") or {}).get("conflicts"):
        count = len(conflicts)
        human.append(f"reconcile {count} conflict{'s' if count != 1 else ''} with earlier reviews")
    if "scope_changed" in reasons:
        human.append("confirm the candidate in Advisory Jobs and request a full re-audit")
    if "unresolved_source" in reasons:
        human.append("review open conversations on the identical source PR")
    if reasons & {"history_unavailable", "prior_inventory_unavailable"}:
        human.append("verify the missing review history")
    if human:
        lines.append("- **Human review** · " + ". ".join(task.capitalize() for task in human) + ".")
    checks = []
    if reasons & {
        "inventory_incomplete",
        "coverage_incomplete",
        "no_files_reviewed",
        "files_pending",
        "files_failed",
        "chunks_failed",
        "review_failed",
    }:
        checks.append("file coverage")
    if "security_failed" in reasons:
        checks.append("security checks")
    if "dependencies_incomplete" in reasons:
        checks.append("dependency checks")
    if reasons & {"lookup_incomplete", "verification_blocked"} or (
        "verification_pending" in reasons and not pending
    ):
        checks.append("finding verification")
    if checks:
        lines.append("- **Verification** · Complete " + ", ".join(checks) + " for this revision.")
    return lines


def _promotion_lines(manifest: dict) -> list[str]:
    promotion = manifest.get("promotion_review") or {}
    lines = []
    if promotion.get("anchor_unverified"):
        lines.extend(
            [
                "",
                "**Release comparison unavailable** · Verify the pinned base and head before approval.",
            ]
        )
    elif promotion.get("scope_changed"):
        path_summary = (
            "Original inventory unavailable"
            if promotion.get("anchor_inventory_available") is False
            else f"Paths · {len(promotion.get('added_paths', []))} added · {len(promotion.get('removed_paths', []))} removed"
        )

        def revision(key: str) -> str:
            return _code_span((promotion.get(key) or "unknown")[:12])

        lines.extend(
            [
                "",
                f"**Promotion scope changed** · Base `{revision('anchor_base_sha')}` → `{revision('current_base_sha')}` "
                f"· Head `{revision('anchor_head_sha')}` → `{revision('current_head_sha')}` "
                f"· {path_summary}",
            ]
        )
    sources = promotion.get("sources") or []
    conflicts = promotion.get("conflicts") or []
    if not sources and not conflicts:
        return lines
    lines.extend(["", "<details>", "<summary>Promotion review history</summary>", ""])
    paths = {row["path"] for row in manifest["files"]}
    for rows, disputed in ((sources, False), (conflicts, True)):
        for row in rows[:10]:
            number = row["pr_number"]
            ref = f"[PR #{number}](https://github.com/{manifest['repository']}/pull/{number})"
            if disputed:
                # Restrict conflict details to known public paths. An earlier
                # rationale or title may include private consumer evidence.
                location = ""
                if row.get("path") in paths:
                    location = f" · `{_code_span(row['path'])}:{row['line']}`"
                lines.append(f"- Conflict with {ref}{location}")
            else:
                count = row["thread_count"]
                lines.append(
                    f"- {ref} · `{row['head_sha'][:12]}` · {row['mode']} · "
                    f"{count} thread{'s' if count != 1 else ''}"
                )
        if len(rows) > 10:
            lines.append(
                f"- {len(rows) - 10} more {'conflicts' if disputed else 'sources'} in the manifest."
            )
    lines.extend(["", "</details>"])
    return lines


def _public_question(row: dict, protected) -> str:
    if protected:
        return "Which evidence resolves the question recorded in the private coverage manifest?"
    question = (row.get("question") or "").strip()
    if question and not question.casefold().startswith("given that "):
        return question
    return "What evidence verifies the behavior at this location?"


def _technical_cover(
    verdict: TechnicalVerdict,
    manifest: dict,
    *,
    security_failed: bool,
    dependency_failed: bool,
    failed_chunks: int,
    failure_notice: str,
) -> list[str]:
    groups = verdict.groups
    unanchored = [item for item in groups["pending"] if item.unanchorable]
    pending = len(groups["pending"]) - len(unanchored)
    open_items = [*groups["new"], *groups["prior"], *unanchored]
    verification = manifest.get("finding_verification") or {}
    incomplete = (
        not manifest.get("complete")
        or not manifest.get("inventory_complete")
        or manifest.get("verification_pending")
        or manifest.get("related_pending")
        or failed_chunks
        or security_failed
        or dependency_failed
        or failure_notice
        or pending
        or verification.get("prior_inventory") == "unavailable"
        or _unresolved_lookup(verification)
        or not manifest.get("counts", {}).get("reviewed")
        or set(verdict.approval_reasons) - {"confirmed_findings", "unanchorable", "prior_findings"}
    )
    blockers = [item for item in open_items if item.severity == "blocker"]
    queue_counts = (manifest.get("finding_queue") or {}).get("counts", {})
    blocked = (manifest.get("finding_queue") or {}).get("technical_blocks", 0)
    scope_failed = (
        not manifest.get("complete")
        or not manifest.get("inventory_complete")
        or (
            failed_chunks
            or security_failed
            or dependency_failed
            or failure_notice
            or not manifest.get("counts", {}).get("reviewed")
        )
    )
    if blockers:
        state = "🛑 Changes needed before approval"
    elif not scope_failed and (queue_counts.get("queued") or queue_counts.get("running")):
        state = "🔄 Verifying findings"
    elif not scope_failed and blocked:
        state = "🟠 Verification blocked"
    elif not scope_failed and queue_counts.get("inconclusive"):
        state = "🟠 Questions for review"
    elif incomplete:
        state = "🟠 Review incomplete"
    elif open_items or not verdict.approval_allowed:
        state = "⚠️ Changes to review"
    else:
        state = "✅ Review complete"
    counts = manifest["counts"]
    eligible = counts["reviewed"] + counts["pending"] + counts["failed"]
    coverage = (
        f"{counts['reviewed']} of {eligible} eligible files reviewed · {counts['ignored']} ignored"
    )
    if not manifest.get("inventory_complete"):
        coverage += " · inventory incomplete"
    if counts["pending"] or counts["failed"]:
        coverage += f" · {counts['pending']} pending · {counts['failed']} failed"
    if queue_counts:
        verification_status = f"{finding_progress_text(queue_counts, blocked)} · {finding_counts_text(queue_counts, blocked)}"
    elif manifest.get("verification_pending") or pending:
        verification_status = "Verification pending"
    elif open_items:
        verification_status = (
            f"{len(open_items)} open · {len(groups['prior'])} from previous reviews"
        )
    elif scope_failed:
        verification_status = "Review incomplete"
    else:
        verification_status = "No open findings"
    ci_status = manifest.get("_ci_status")
    if not isinstance(ci_status, CIStatus):
        ci_status = CIStatus()
    lines = [
        f"**{verdict.approval_label}** · **{state}** · **Approval confidence {verdict.score}/5**",
        "",
        f"| Review area | Result for `{manifest['head_sha'][:12]}` |",
        "| --- | --- |",
        f"| 🧪 **Tests & CI** | {ci_status.markdown(manifest)} |",
        f"| 📂 **Diff coverage** | {coverage} |",
        f"| 🔎 **Finding verification** | {verification_status} |",
        "",
        *_approval_actions(verdict, manifest),
    ]
    if ci_status.state in {"failed", "incomplete"}:
        lines.extend(
            [
                "",
                f"**CI {ci_status.state}.** Resolve the checks before merging. The score reflects code review only.",
            ]
        )
    if open_items:
        primary = (blockers or open_items)[0]
        lines.extend(
            [
                "",
                "**Priority finding** · "
                + _public_prose(primary.display_title or primary.title, 160),
            ]
        )
        if (
            primary.reason
            and primary.reason != _PRIVATE_EVIDENCE_NOTE
            and "/" not in primary.reason
            and not re.search(r"https?:|#[0-9]+|\.\w+:\d", primary.reason)
        ):
            lines.extend(["", _public_prose(primary.reason, 240)])
    candidates = verification.get("verdicts", [])
    preview = [row for row in candidates if row.get("queue_status") == "inconclusive"]
    label = "Review question"
    if not preview and not open_items:
        preview = [row for row in candidates if row.get("queue_status") in {"queued", "running"}]
        label = "Under verification"
    priority = {"blocker": 0, "warning": 1}
    for row in sorted(preview, key=lambda row: priority.get(row.get("severity"), 2))[:2]:
        title = row.get("candidate_label") or row["title"]
        protected = verdict.public_titles.get(_decision_key(row["path"], row["line"], title))
        anchor = row.get("anchor") or {
            "sha": manifest["head_sha"],
            "path": row["path"],
            "line": row["line"],
        }
        link = _github_source(
            manifest["repository"], anchor["sha"], anchor["path"], anchor["line"], label="View code"
        )
        technical = row.get("technical_block")
        question = row.get("queue_status") == "inconclusive" and not technical
        message = _public_question(row, protected) if question else (protected or title)
        heading = "Technical block" if technical else label
        lines.extend(["", f"**{heading}** · {_public_prose(message, 280 if question else 160)}"])
        observation = None if question or technical else row.get("observation")
        if observation and not protected:
            lines.append(_public_prose(observation, 280))
        if link:
            lines.append(link)
    if unanchored:
        lines.extend(
            ["", "See the evidence below for confirmed findings that could not be posted inline."]
        )
    if pending and not manifest.get("finding_queue"):
        lines.extend(
            [
                "",
                f"{pending} candidate{' is' if pending == 1 else 's are'} pending verification. Check the missing evidence before approval.",
            ]
        )
    elif incomplete:
        lines.extend(["", _public_prose(verdict.reason, 340)])
    if security_failed:
        lines.extend(
            ["", "🛡️ **Security review incomplete.** Verify the security checks before approval."]
        )
    elif security := next(
        (item for item in open_items if item.category.casefold() == "security"), None
    ):
        if security is primary:
            lines.extend(["", "🛡️ This finding affects security."])
        else:
            lines.extend(
                [
                    "",
                    "🛡️ **Confirmed security concern** · "
                    + _public_prose(security.display_title or security.title, 160),
                ]
            )
    if url := manifest.get("url"):
        lines.extend(["", f"[Open full review in MIRA]({url})"])
    lines.extend(_promotion_lines(manifest))
    return lines


def finding_counts_text(counts: dict, blocked: int = 0) -> str:
    counts = {**counts, "inconclusive": counts.get("inconclusive", 0) - blocked, "blocked": blocked}
    return " · ".join(
        f"{counts.get(key, 0)} {label}"
        for key, label in (
            ("queued", "queued"),
            ("running", "in progress"),
            ("confirmed", "confirmed"),
            ("rejected", "dismissed"),
            ("blocked", "technically blocked"),
            (
                "inconclusive",
                "needs human review" if counts.get("inconclusive") == 1 else "need human review",
            ),
        )
        if key not in {"inconclusive", "blocked"} or counts.get(key)
    )


def finding_progress_text(counts: dict, blocked: int = 0) -> str:
    checked = sum(counts.get(key, 0) for key in ("confirmed", "rejected", "inconclusive"))
    total = checked + counts.get("queued", 0) + counts.get("running", 0)
    return f"{checked - blocked} of {total} checked"


def finding_check_lines(
    manifest: dict, verdict: TechnicalVerdict, *, byte_budget: int, include_actions: bool = True
) -> list[str]:
    """Show one item from each outcome first, sharing the existing public-source boundary."""
    verification = manifest.get("finding_verification") or {}
    queue_rows = _queue_rows(verification)
    labels = {
        "queued": "Queued",
        "running": "In progress",
        "confirmed": "Confirmed",
        "rejected": "Dismissed",
        "inconclusive": "Review question",
    }
    buckets: dict[str, list] = {}
    for group, decisions in verdict.groups.items():
        for decision in decisions:
            row = queue_rows.get(decision.key, {})
            label = (
                "Technical block"
                if row.get("technical_block")
                else labels.get(row.get("queue_status") or "", _DECISION_LABELS[group])
            )
            buckets.setdefault(label, []).append(decision)
    lines = [f"Technical approval confidence {verdict.score}/5 · {verdict.reason}"]
    if include_actions:
        lines.extend(_approval_actions(verdict, manifest))
    if manifest.get("url"):
        lines.extend(["", f"[All candidate verdicts and sources]({manifest['url']})"])
    else:
        lines.extend(["", f"Complete coverage manifest: `{manifest['id']}` (Mira dashboard)"])
    lines.append("")
    ordered = [(label, items[0]) for label, items in buckets.items()]
    ordered += [(label, item) for label, items in buckets.items() for item in items[1:]]
    remaining = byte_budget - len("\n".join(lines).encode()) - 130
    # Preserve a code location for every candidate that fits before spending
    # the remaining bytes on quotes, explanations and additional sources.
    entries = []
    for label, item in ordered:
        row = queue_rows.get(item.key, {})
        location = row.get("anchor") or {
            "sha": manifest["head_sha"],
            "path": item.path,
            "line": item.line,
        }
        historical = location["sha"] == manifest["base_sha"] != manifest["head_sha"]
        link = _github_source(
            manifest["repository"],
            location["sha"],
            location["path"],
            location["line"],
            label="View base code" if historical else "View code",
        )
        question = row.get("queue_status") == "inconclusive" and not row.get("technical_block")
        title = (
            _public_question(row, item.display_title)
            if question
            else item.display_title or item.title
        )
        headline = f"- **{label}** · {_public_prose(title, 400 if question else 160)}"
        compact = headline
        if row and link:
            compact += " · " + link
        elif item.sources:
            compact += " · " + item.sources[0]
        else:
            path = f"{item.path}:{item.line}" if item.line > 0 else item.path
            compact += f" · `{_code_span(path)}`"
        delivery = row.get("thread_delivery") or {}
        thread_url = delivery.get("url")
        note = ""
        if delivery.get("linked"):
            closure = (row.get("thread_history") or {}).get("closure")
            from mira.core.thread_history import closure_label

            label_text = closure_label(closure)
            note = f" · Rechecked existing finding ({label_text})"
        if thread_url:
            compact += note + f" · [Open review conversation]({thread_url})"
        reason = " — " + _public_prose(item.reason, 400) if item.reason else ""
        if question:
            reason = ""
        line = headline if question else item.markdown(label, min(byte_budget, 2200))
        if row:
            if (
                row.get("observation")
                and not item.display_title
                and row["queue_status"] in {"queued", "running"}
            ):
                reason = "\n  **Reported risk** · " + _public_prose(row["observation"], 400)
                line += reason
            if thread_url:
                line += note + f" · [Open review conversation]({thread_url})"
            anchor = _github_source(
                manifest["repository"], location["sha"], location["path"], location["line"]
            )
            if historical:
                line += " · Historical base location " + anchor
            elif anchor and anchor not in line:
                line += " · " + anchor
            for ref in (row.get("historical_sources") or [])[:3]:
                if (
                    ref.get("repository") == manifest["repository"]
                    and ref.get("sha") == manifest["base_sha"]
                    and (
                        link := _github_source(
                            ref["repository"], ref["sha"], ref.get("path", ""), ref.get("line", 0)
                        )
                    )
                    and link not in line
                ):
                    line += " · Historical base evidence " + link
            if not item.display_title:
                for ref in row.get("highlights") or []:
                    if (
                        ref.get("repository") != manifest["repository"]
                        or ref.get("sha") not in {manifest["head_sha"], manifest["base_sha"]}
                        or not _github_source(
                            ref["repository"], ref["sha"], ref.get("path", ""), ref.get("line", 0)
                        )
                    ):
                        continue
                    snippet = ref.get("quote")
                    if isinstance(snippet, str) and snippet.strip():
                        if (
                            ref["sha"] == manifest["base_sha"]
                            and ref["sha"] != manifest["head_sha"]
                        ):
                            line += "\n  Historical base excerpt"
                        # Indentation keeps source inert even if it contains a Markdown fence.
                        line += "\n\n" + "\n".join(
                            "      " + text for text in snippet[:350].splitlines()
                        )
                        break
        concise = compact + reason
        if len(line.encode()) <= len(concise.encode()):
            concise = line
        if len(concise.encode()) <= len(compact.encode()):
            compact = concise
        size = len(compact.encode()) + 1
        if size > remaining:
            break
        remaining -= size
        entries.append((compact, concise, line))

    selected = [compact for compact, _, _ in entries]
    for tier in (1, 2):  # A reason for each candidate before extended evidence.
        for index, options in enumerate(entries):
            upgrade = options[tier]
            extra = len(upgrade.encode()) - len(selected[index].encode())
            if extra <= remaining:
                selected[index] = upgrade
                remaining -= extra
    lines.extend(selected)
    if omitted := len(ordered) - len(entries):
        lines.append(f"{omitted} additional decisions are in the coverage manifest.")
    return lines


def replace_finding_verification(
    body: str,
    manifest: dict,
    verdict: TechnicalVerdict,
    *,
    base_sha: str,
    baseline: dict,
) -> str | None:
    """Refresh only the registered technical fields, including pre-queue audit comments."""
    head = manifest["head_sha"]
    manifest_id = manifest["id"]
    if body.partition("\n")[0] != audit_comment_marker(head, base_sha):
        return None
    boundary = _AUDIT_RECORD_BOUNDARY
    if body.count(boundary) != 1:
        return None
    cover, _, record = body.partition(boundary)
    pair = f"Base `{manifest['base_sha']}` · Head `{head}`"
    if record.count(pair) != 1 or not _references_manifest(record, manifest_id):
        return None
    start = f"<!-- mira-finding-verification:{manifest_id}:start -->"
    end = f"<!-- mira-finding-verification:{manifest_id}:end -->"
    if start in cover or end in cover:
        if cover.count(start) != 1 or cover.count(end) != 1:
            return None
        before, _, section = cover.partition(start)
        old, sep, after = section.partition(end)
        if not sep:
            return None
    else:
        # Recover an existing immutable comment from the previous renderer. Its
        # independent narrative and scope precede the technical cover.
        matches = list(
            re.finditer(
                r"^(?:\*\*MIRA approval: (?:BLOCKED|ELIGIBLE)\*\* · )?"
                r"\*\*(?:🛑 Changes needed before approval|🟠 Review incomplete|🔄 Verifying findings|🟠 Possible findings to review|🟠 Questions for review|🟠 Verification blocked|⚠️ Changes to review|✅ Review complete)"
                r"\*\* · \*\*Approval confidence [1-5]/5\*\*$",
                cover,
                re.M,
            )
        )
        if len(matches) != 1:
            return None
        before, old, after = cover[: matches[0].start()], cover[matches[0].start() :], "\n"
    # Keep independent execution failures and the option to retry failed files.
    retry_line = next(
        (
            line
            for line in old.splitlines()
            if line.startswith("To retry the unfinished files on this PR,")
        ),
        "",
    )
    record, count = re.subn(
        r"^\*\*Technical approval confidence:\*\* [1-5]/5 · [^\n]*$",
        lambda _: f"**Technical approval confidence:** {verdict.score}/5 · {verdict.reason}",
        record,
        count=1,
        flags=re.M,
    )
    if count != 1:
        return None
    record = record.replace(
        "\n> **Finding verification pending.** The verifier could not finish this version.\n", "\n"
    )
    # Prior thread history keeps its time-specific meaning after a later decision.
    record = record.replace(
        "\n### Finding evolution\n", "\n### Finding evolution at the initial audit\n"
    )
    counts = verdict.record()["counts"]
    queue = manifest["finding_queue"]
    queue_counts = queue["counts"]
    blocked = queue.get("technical_blocks", 0)
    possible = queue_counts.get("inconclusive", 0) - blocked
    coverage_findings = f"{counts['new']} new finding{'s' if counts['new'] != 1 else ''}"
    if possible:
        coverage_findings += f" · {possible} review question{'s' if possible != 1 else ''}"
    if blocked:
        coverage_findings += f" · {blocked} technical block{'s' if blocked != 1 else ''}"
    if counts["prior"]:
        coverage_findings += f" · {counts['prior']} prior unresolved"
    record = re.sub(
        r"(### Coverage\n\n[^\n]*? · )\d+ new findings?\b(?: · \d+ (?:possible finding|review question)s?\b)?(?: · \d+ technical blocks?)?(?: · \d+ prior unresolved)?",
        lambda m: m[1] + coverage_findings,
        record,
        count=1,
    )
    lines = [
        start,
        *_technical_cover(
            verdict,
            manifest,
            security_failed=bool(baseline.get("security_failed")),
            dependency_failed=bool(baseline.get("dependency_failed")),
            failed_chunks=baseline.get("failed_chunks", 0),
            failure_notice=baseline.get("failure_notice", ""),
        ),
        "",
    ]
    if queue.get("retrying"):
        lines.append(f"{queue['retrying']} scheduled for retry after a technical error.")
    if retry_line:
        lines.extend(["", retry_line])
    lines.extend(["", "<details>", "<summary>🔎 Findings and evidence</summary>", ""])
    # Leave room for a later full narrative and include the existing immutable
    # file inventory even when the legacy comment is already near GitHub's cap.
    reserved = 58_000 - len((before + after + boundary + record + "\n".join(lines)).encode()) - 140
    lines.extend(
        finding_check_lines(
            manifest, verdict, byte_budget=min(35000, reserved), include_actions=False
        )
    )
    lines.extend(["", "</details>", end])
    updated = before + "\n".join(lines) + after + boundary + record
    return updated if len(updated.encode()) <= 63000 else None


def recover_finding_audit(
    body: str,
    manifest: dict,
    verdict: TechnicalVerdict,
    *,
    base_sha: str,
    baseline: dict,
    bot_name: str,
    original_placeholder: bool,
    predecessor_ids: tuple[str, ...],
) -> str | None:
    """Materialize a registered placeholder or an explicitly transferred predecessor."""
    marker = audit_comment_marker(manifest["head_sha"], base_sha)
    if not base_sha or base_sha != manifest["base_sha"] or body.partition("\n")[0] != marker:
        return None
    header = f"{marker}\n## Mira Audit · `{manifest['head_sha'][:12]}`\n"
    progress = ""
    if body.startswith(header):
        if not original_placeholder:
            return None
        progress = body.removeprefix(header)
        if (
            "\n### Audit progress\n" not in progress
            or "\n### Coverage\n" in progress
            or _AUDIT_RECORD_BOUNDARY in body
            or "<!-- mira-finding-verification:" in body
            or "<!-- mira-report:" in progress
        ):
            return None
    else:
        if body.count(_AUDIT_RECORD_BOUNDARY) != 1:
            return None
        record = body.partition(_AUDIT_RECORD_BOUNDARY)[2]
        pair = f"Base `{base_sha}` · Head `{manifest['head_sha']}`"
        if record.count(pair) != 1 or not any(
            _references_manifest(record, old_id) for old_id in predecessor_ids
        ):
            return None
    narrative = "The technical review was recovered before a change summary was published."
    if _NARRATIVE_START in body or _NARRATIVE_END in body:
        if body.count(_NARRATIVE_START) != 1 or body.count(_NARRATIVE_END) != 1:
            return None
        _, opened, remainder = body.partition(_NARRATIVE_START + "\n")
        saved, closed, _ = remainder.partition("\n" + _NARRATIVE_END)
        if not opened or not closed:
            return None
        narrative = saved
        progress = progress.replace(_NARRATIVE_START + "\n" + saved + "\n" + _NARRATIVE_END, "")
    rebuilt = build_compact_audit_report(
        head_sha=manifest["head_sha"],
        marker_base_sha=base_sha,
        previous_sha="",
        walkthrough=WalkthroughResult(),
        impact=analyze_pr_impact("", head_sha=manifest["head_sha"]),
        decisions=[],
        new_findings=[],
        unverifiable_threads=[],
        reviewed_files=manifest["counts"]["reviewed"],
        total_comments=0,
        existing_issues=0,
        provider_used="",
        full_pr_revalidation=False,
        bot_name=bot_name.removesuffix("[bot]"),
        coverage_manifest=manifest,
        technical_verdict=verdict,
        pending_narrative_diagram=False,
        failed_chunks=baseline.get("failed_chunks", 0),
        total_chunks=baseline.get("total_chunks", 0),
        security_failed=bool(baseline.get("security_failed")),
        dependency_failed=bool(baseline.get("dependency_failed")),
        failure_notice=baseline.get("failure_notice", ""),
        audit_progress=progress.strip(),
    )
    return replace_narrative_section(
        rebuilt,
        manifest["head_sha"],
        narrative.split("\n"),
        base_sha=base_sha,
        manifest_id=manifest["id"],
    )


def build_compact_audit_report(
    *,
    head_sha: str,
    previous_sha: str,
    walkthrough: WalkthroughResult,
    impact: ImpactReport,
    decisions: list[ThreadDecision],
    new_findings: list[ReviewComment],
    unverifiable_threads: list[ThreadDecision],
    reviewed_files: int,
    total_comments: int,
    existing_issues: int,
    provider_used: str,
    full_pr_revalidation: bool,
    bot_name: str,
    fallback_used: bool = False,
    historical_resolved_threads: list[ThreadDecision] | None = None,
    skipped_paths: list[str] | None = None,
    total_paths: list[str] | None = None,
    index_was_empty: bool = False,
    overlaps: list[OverlapFinding] | None = None,
    failed_paths: list[str] | None = None,
    failed_chunks: int = 0,
    total_chunks: int = 0,
    security_failed: bool = False,
    dependency_failed: bool = False,
    failure_notice: str = "",
    unverified_findings: list[ReviewComment] | None = None,
    audit_progress: str = "",
    coverage_manifest: dict | None = None,
    pending_narrative_diagram: bool | None = None,
    narrative_flows: list[dict] | None = None,
    narrative_url: str = "",
    marker_base_sha: str = "",
    previously_resolved_ids: set[str] | None = None,
    technical_verdict: TechnicalVerdict | None = None,
    product_summary: str = "",
    ci_status: CIStatus | None = None,
) -> str:
    """Render one high-signal, immutable audit comment for a reviewed SHA."""
    if ci_status and coverage_manifest and coverage_manifest.get("head_sha") == head_sha:
        coverage_manifest = {**coverage_manifest, "_ci_status": ci_status}
    cover = [audit_comment_marker(head_sha, marker_base_sha), "## 🧭 What this PR changes", ""]
    parts = [f"## Mira Audit · `{head_sha[:12]}`"]
    if coverage_manifest is not None:
        if technical_verdict is None:
            technical_verdict = assess_technical_review(
                coverage_manifest,
                comments=new_findings,
                prior=[*decisions, *unverifiable_threads],
                previously_resolved=previously_resolved_ids or set(),
                held=unverified_findings or [],
                failed_chunks=failed_chunks,
                total_chunks=total_chunks,
                security_failed=security_failed,
                dependency_failed=dependency_failed,
                walkthrough_confidence=walkthrough.confidence_score,
                failure_notice=failure_notice,
            )
        parts.extend(
            [
                "",
                f"**Technical approval confidence:** {technical_verdict.score}/5 · {technical_verdict.reason}",
            ]
        )
        new_findings = technical_verdict.new_findings(new_findings)
        total_comments = len(new_findings)
        existing_issues = len(technical_verdict.groups["prior"])
    if pending_narrative_diagram is not None:
        cover.extend(
            [
                "",
                _NARRATIVE_START,
                *narrative_status_lines(
                    "",
                    None,
                    diagram_requested=pending_narrative_diagram,
                    retrying=False,
                    flows=narrative_flows,
                    report_url=narrative_url,
                    product_summary=product_summary,
                ),
                _NARRATIVE_END,
            ]
        )

    elif walkthrough.summary:
        product, full_description = _summary_for_cover(walkthrough.summary)
        cover.extend([_public_prose(product, 700), ""])
        if full_description:
            parts.extend(
                [
                    "",
                    "**Full change description**",
                    "",
                    _public_prose(full_description, _NARRATIVE_BYTES),
                ]
            )
    if scope := _scope_line(impact, narrative_flows):
        cover.extend(["", scope])
    if coverage_manifest is not None and technical_verdict is not None:
        cover.extend(
            [
                "",
                *_technical_cover(
                    technical_verdict,
                    coverage_manifest,
                    security_failed=security_failed,
                    dependency_failed=dependency_failed,
                    failed_chunks=failed_chunks,
                    failure_notice=failure_notice,
                ),
            ]
        )

    if coverage_manifest is None and walkthrough.confidence_score:
        confidence = walkthrough.confidence_score
        verdict = confidence.label or "Reviewed"
        cover.extend(
            ["", f"**Verdict:** {_public_prose(verdict, 80)} · confidence {confidence.score}/5"]
        )
        if confidence.reason:
            cover.append(_public_prose(confidence.reason, 450))
    if coverage_manifest is None:
        if (
            failure_notice
            or failed_chunks
            or security_failed
            or dependency_failed
            or skipped_paths
            or unverified_findings
        ):
            cover.append(
                "🟠 **Review incomplete.** Check the outstanding work in the audit record."
            )
        elif new_findings:
            cover.append("⚠️ **Next step** · " + _public_prose(new_findings[0].title, 160))
        if security_failed:
            cover.append("🛡️ **Security review incomplete.**")
        elif security_finding := next(
            (item for item in new_findings if item.category == "security"), None
        ):
            cover.append(
                "🛡️ **Confirmed security concern** · " + _public_prose(security_finding.title, 160)
            )
    if failed_chunks:
        command_bot = _code_span((bot_name or "miracodeai").removesuffix("[bot]"), 80)
        cover.extend(
            ["", f"To retry the unfinished files on this PR, comment `@{command_bot} review-rest`."]
        )
    if failure_notice:
        parts.extend(["", "**Review failed**", "", failure_notice])
    elif failed_chunks and coverage_manifest is not None:
        parts.extend(
            ["", f"> **Review incomplete:** {failed_chunks} of {total_chunks} chunks failed."]
        )
    elif failed_chunks:
        paths = failed_paths or []
        shown_paths = ", ".join(f"`{_code_span(path)}`" for path in paths[:8])
        remainder = f" and {len(paths) - 8} more" if len(paths) > 8 else ""
        parts.extend(
            [
                "",
                f"> **Review incomplete:** {failed_chunks} of {total_chunks} chunks failed. "
                f"Affected files: {shown_paths or 'unknown'}{remainder}. "
                f"Comment `@{bot_name} review-rest` to retry.",
            ]
        )
    if coverage_manifest and coverage_manifest.get("verification_pending"):
        parts.extend(
            ["", "> **Finding verification pending.** The verifier could not finish this version."]
        )
    if coverage_manifest is not None and coverage_manifest.get("related_pending"):
        count = coverage_manifest["related_pending"]
        repository = "repository" if count == 1 else "repositories"
        parts.extend(["", f"> **Dependent coverage pending:** {count} consumer {repository}."])
    if security_failed:
        parts.extend(["", "> **Security review incomplete.** Security findings may be missing."])
    context = [f"change scope **{impact.magnitude.value}**"]
    if full_pr_revalidation:
        context.append("full PR revalidation")
    if provider_used:
        provider = provider_used + (" (fallback)" if fallback_used else "")
        context.append(f"provider `{_code_span(provider)}`")
    if context:
        parts.append(" · ".join(context))

    if walkthrough.sequence_diagram:
        from mira.llm.mermaid import harden_mermaid

        diagram = harden_mermaid(walkthrough.sequence_diagram)
        if diagram:
            parts.extend(
                [
                    "",
                    "<details>",
                    "<summary>Flow diagram</summary>",
                    "",
                    "```mermaid",
                    diagram,
                    "```",
                    "",
                    "</details>",
                ]
            )

    if overlaps:
        parts.extend(["", "> ⚠️ **Potential overlap with other open PRs:**"])
        for overlap in overlaps[:3]:
            link = (
                f"[#{overlap.pr_number}]({overlap.url})" if overlap.url else f"#{overlap.pr_number}"
            )
            parts.append(f"> - {link} · {_single_line(overlap.reason)}")
        if len(overlaps) > 3:
            parts.append(f"> - _…and {len(overlaps) - 3} more_")

    surface_rows = impact.surface_rows()
    if surface_rows:
        parts.extend(["", "### Affected surfaces", ""])
        parts.extend(["| Surface | Impact |", "|---|---|"])
        parts.extend(f"| {surface} | {value} |" for surface, value in surface_rows)

    grouped = _group_evolution(
        decisions=decisions,
        new_findings=new_findings,
        unverifiable_threads=unverifiable_threads,
        historical_resolved_threads=historical_resolved_threads,
        public_titles=technical_verdict.public_titles if technical_verdict else None,
    )
    if any(grouped.values()):
        parts.extend(
            [
                "",
                *_render_evolution_section(
                    head_sha=head_sha,
                    previous_sha=previous_sha,
                    grouped=grouped,
                    manifest_url=(coverage_manifest or {}).get("url", ""),
                ),
            ]
        )

    if coverage_manifest is None:
        coverage = [f"{reviewed_files} file{'s' if reviewed_files != 1 else ''} reviewed"]
    else:
        counts = coverage_manifest["counts"]
        coverage = [
            f"{counts['reviewed']} reviewed",
            f"{counts['ignored']} ignored by policy",
            f"{counts['pending']} pending",
            f"{counts['failed']} failed",
            f"{sum(counts.values())} inventoried",
        ]
    coverage.append(f"{total_comments} new finding{'s' if total_comments != 1 else ''}")
    if existing_issues:
        coverage.append(f"{existing_issues} prior unresolved")
    parts.extend(["", "### Coverage", "", " · ".join(coverage)])
    if coverage_manifest is not None:
        base = coverage_manifest["base_sha"]
        head = coverage_manifest["head_sha"]
        parts.extend(["", f"Base `{base}` · Head `{head}`"])
        if not coverage_manifest["complete"]:
            parts.append("> **Coverage incomplete.** See the manifest for remaining coverage.")
    elif skipped_paths:
        total = len(total_paths) if total_paths else reviewed_files + len(skipped_paths)
        parts.append(
            f"> {len(skipped_paths)} of {total} files were skipped. "
            f"Use `@{bot_name} review-rest` for the remainder."
        )
    if unverified_findings and coverage_manifest is None:
        parts.extend(["", "<details>", "<summary>Worth a look (not verified)</summary>", ""])
        parts.extend(
            f"- `{_code_span(finding.path)}:{finding.line}` · {_single_line(finding.title)}"
            for finding in unverified_findings[:5]
        )
        parts.extend(["", "</details>"])
    if index_was_empty:
        parts.append(
            "> Repository dependency index was unavailable; cross-file impact may be incomplete."
        )
    if impact.visual_routes:
        parts.append(
            "> Routes are inferred statically and remain **runtime-unverified** until visual QA."
        )

    if audit_progress:
        parts.extend(
            [
                "",
                "<details>",
                "<summary>Audit stage timings</summary>",
                "",
                audit_progress,
                "",
                "</details>",
            ]
        )

    if coverage_manifest is not None:
        # Stay comfortably below GitHub's comment size limit. The immutable
        # manifest contains the complete lists even when an inline copy won't fit.
        reserved_bytes = _NARRATIVE_BYTES if pending_narrative_diagram is not None else 0
        byte_budget = 58_000 - reserved_bytes - len("\n".join([*cover, *parts]).encode()) - 350
        if technical_verdict is not None:
            decisions_block = _decision_lines(
                technical_verdict.groups, coverage_manifest, byte_budget=byte_budget - 1000
            )
            n_decisions = sum(len(items) for items in technical_verdict.groups.values())
            if n_decisions:
                legend = (
                    ("new", "new"),
                    ("prior", "previously open"),
                    ("pending", "pending"),
                    ("discarded", "dismissed"),
                )
                counts_label = " · ".join(
                    f"{len(technical_verdict.groups[key])} {label}"
                    for key, label in legend
                    if technical_verdict.groups[key]
                )
                cover.extend(
                    [
                        "",
                        "<details>",
                        f"<summary>🔎 Findings and evidence ({n_decisions}) · {counts_label}</summary>",
                        "",
                        *decisions_block,
                        "",
                        "</details>",
                    ]
                )
            else:
                parts.extend(decisions_block)
            byte_budget -= len("\n".join(decisions_block).encode()) + 1
        parts.extend(_coverage_manifest_lines(coverage_manifest, byte_budget=byte_budget))
    else:
        technical_evidence = impact.technical_evidence_lines()
        if technical_evidence:
            parts.extend(["", *technical_evidence])
    parts.extend(["", f"> Comment `@{bot_name} help` for available commands."])
    body = "\n".join(
        [
            *cover,
            "",
            "<details>",
            "<summary>🧾 Audit record, files and timings</summary>",
            "",
            *parts,
            "",
            "</details>",
        ]
    )
    if coverage_manifest and coverage_manifest.get("finding_queue") and technical_verdict:
        return (
            replace_finding_verification(
                body,
                coverage_manifest,
                technical_verdict,
                base_sha=marker_base_sha,
                baseline={
                    "failed_chunks": failed_chunks,
                    "security_failed": security_failed,
                    "dependency_failed": dependency_failed,
                    "failure_notice": failure_notice,
                },
            )
            or body
        )
    return body
