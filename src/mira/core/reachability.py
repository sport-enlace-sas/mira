"""Check a proposed causal path against exact, already matched citations."""

from __future__ import annotations

import re

_KINDS = ("direct", "caller", "contract", "transport", "response", "unknown")
PROOF_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "origin", "effect", "same_claim", "guards_checked"],
    "properties": {
        "kind": {"type": "string", "enum": list(_KINDS)},
        "origin": {"type": "integer"},
        "effect": {"type": "integer"},
        "same_claim": {"type": "boolean"},
        "guards_checked": {"type": "boolean"},
    },
}
GUIDANCE = (
    "For each verdict, establish reachability of the ORIGINAL trigger, not a different bug. "
    "Trace producer or allowed input -> actual caller -> guards and recovery -> observable effect. "
    "Challenge it with the strongest counterexample in the code and tests. Set same_claim and "
    "guards_checked only if this exact scenario survives. origin and effect are ONE-BASED indices "
    "into THIS verdict's citations, never line numbers. Cite executable production lines. "
    "For a resource leak in the test harness itself only, cite the real awaited I/O and "
    "the subsequent release on the same handle in that test file as transport. Always require "
    "production evidence for behavior under test and test coverage claims. "
    "Use direct for unconditional code, caller for a real invocation, contract for a documented "
    "permitted input, transport for an actual I/O operation that can fail (cite the network call), "
    "and response for specific upstream data or status (cite the producer emitting it on that route "
    "and the distinct consumer effect). Verify route, method, response status and actual payload "
    "instead of relying on another endpoint or a hypothetical proxy. "
    "A consumer parsing a nullable value, a mock or a protocol allowing arbitrary data does not "
    "prove that this producer can emit it. A dropped connection is different from an error response. "
    "A test gap inherits the same proof burden. If the code contradicts the claimed path, discard it "
    "with citations even if another hypothetical trigger could work. For absent evidence use "
    "unknown, indices 0, plausible/missing_context and ask for the precise producer or guard. "
)
_IO = re.compile(
    r"\b(?:fetch|request|send|connect|axios|httpx|got|post|get|put|delete|patch|"
    r"read|write|recv|execute|query|upload|download|socket|dial)\s*(?:<[^>]+>)?\s*\(",
    re.I,
)
_SHAPE = re.compile(
    r"\b(?:HTTP(?:/\d(?:\.\d)?)?\s*|status(?:\s+code)?\s*[:=]?\s*)([1-5]\d\d)\b"
    r"|\b([1-5]\d\d)\s+(?:response|error|with|body|payload)\b",
    re.I,
)
_NULL = re.compile(
    r"\b(?:json|response|responds?|body|payload)\s*(?:of |is |a |with )*[^\w\s]?\s*null\b", re.I
)
_WRITER = re.compile(
    r"\b(?:Response(?:Entity)?\s*[.(]|JsonResponse\s*\(|jsonify\s*\(|"
    r"(?:res|reply|response|ctx)\s*\.\s*(?:(?:status|send|json|code|end)\s*\(\s*[^)\s]|body\s*=[^=])|"
    r"return\s+(?:new\s+)?(?:\{|json\b|[A-Za-z_]\w*Response\b)|"
    r"status_code\s*=\s*\d|writeHead\s*\(|http\.Error\s*\()"
)
_MOCK = re.compile(
    r"\b(?:mock\w*|spyOn|fixture\w*|stub\w*)\s*[(.]|(?:^|/)(?:__mocks__|mocks?|fixtures?)/", re.I
)


def indices(value, mapping=None):
    """Retain only schema fields. A BASE-only index must never address another HEAD line."""
    if not isinstance(value, dict) or value.get("kind") not in _KINDS:
        return None
    if any(type(value.get(k)) is not int for k in ("origin", "effect")):
        return None
    return {
        "kind": value["kind"],
        **{
            k: value[k] if mapping is None else mapping.get(value[k], 0)
            for k in ("origin", "effect")
        },
        **{k: value.get(k) is True for k in ("same_claim", "guards_checked")},
    }


def verify_path(finding, grade, matched):
    """Only verified current lines may participate. Never trust model-supplied source text."""
    from mira.core.behavior_evidence import COVERAGE_GAP, TEST_PATH
    from mira.core.evidence_sources import _NON_CODE

    proof = indices(grade.get("reachability"))
    kind = proof["kind"] if proof else "unknown"

    def missing(question):
        return {"status": "unverified", "kind": kind, "question": question}

    if not proof or kind == "unknown" or not proof["same_claim"] or not proof["guards_checked"]:
        return missing(
            "Which actual input reaches the original failure after the caller's guards and recovery?"
        )
    # Only the harness itself can be the affected code here. A mock or a
    # coverage-gap claim must never establish an application's reachability.
    harness = (
        kind == "transport"
        and getattr(finding, "category", None) == "resource-leak"
        and TEST_PATH.search(finding.path)
        and not COVERAGE_GAP.search(f"{finding.title} {finding.body}")
    )
    evidence = {}
    for role in ("origin", "effect"):
        n = proof[role]
        if not 1 <= n <= len(matched):
            return missing(
                "Which current source lines establish the original trigger and the observable effect?"
            )
        location, line = matched[n - 1]
        code = line.strip()
        if (
            not re.search(r"\w", code)
            or code.startswith(("//", "#", "/*", "*", "--", "import ", "from "))
            or location["path"].lower().endswith((".md", ".mdx", ".rst", ".txt", ".snap"))
            or not re.search(r"\w", _NON_CODE.sub(" ", code))
            or (TEST_PATH.search(location["path"]) and not harness)
            or _MOCK.search(location["path"])
            or _MOCK.search(code)
        ):
            return missing(
                "Which production caller and outcome demonstrate this path independently of mocks or tests?"
            )
        evidence[role] = location
    source = _NON_CODE.sub(" ", matched[proof["origin"] - 1][1]).strip()
    if harness:
        start, end = evidence["origin"], evidence["effect"]
        release = _NON_CODE.sub(" ", matched[proof["effect"] - 1][1]).strip()
        handle = re.match(r"await\s+([\w$]+)\.\w+\s*\(", source)
        if not (
            start["path"] == end["path"] == finding.path
            and start["repository"] == end["repository"]
            and start["sha"] == end["sha"]
            and start["line"] + 1 == end["line"]
            and finding.line in (start["line"], end["line"])
            and handle
            and re.match(re.escape(handle[1]) + r"\.(release|close|destroy)\s*\(", release)
        ):
            return missing(
                "Which adjacent failing operation and cleanup affect the same real test resource?"
            )
    text = f"{finding.title} {finding.body} {grade['reason']}"
    status = _SHAPE.search(text)
    null_payload = _NULL.search(text)
    if (kind == "response" or status or null_payload) and (
        not _WRITER.search(source)
        or (status and not re.search(r"\b" + (status[1] or status[2]) + r"\b", source))
        or (
            null_payload
            and not re.search(r"(?:\(|\breturn\s+|\.body\s*=)\s*(?:null|None|nil)\s*[,);]?", source)
        )
        or evidence["effect"] == evidence["origin"]
    ):
        return missing(
            "Which producer on this route emits the claimed response status and body to this caller?"
        )
    if kind == "transport" and not _IO.search(source):
        return missing(
            "Which actual I/O operation can fail and reach this branch without being handled?"
        )
    return {"status": "verified", "kind": kind, **evidence}
