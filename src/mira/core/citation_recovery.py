"""Retry one verification page while keeping prior checks tied to the same source."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
from collections import OrderedDict
from dataclasses import asdict, replace
from threading import Lock

from mira.core.passes import _cited_source, _numbered_source_lines, _verdict_text
from mira.core.pinned_finding_tree import redact_evidence

logger = logging.getLogger(__name__)


def _digest(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def relocate_quote(citation, refs):
    """Repair only a line number, never the file, pin, or quote supplied by the verifier."""
    if not isinstance(citation, dict) or type(citation.get("line")) is not int:
        return None
    quote = citation.get("quote")
    if not isinstance(quote, str) or not 8 <= len(quote.strip()) <= 400 or "[redacted]" in quote:
        return None
    # Match the same literal fragments as _cited_source. A full-line match
    # is still ambiguous if the fragment appears on another visible line.
    fragment = quote.strip()
    locations = {
        (ref.sha, n, code)
        for ref in refs
        if ref.repository == citation.get("repository")
        and ref.path == citation.get("path")
        and citation.get("sha", ref.sha) == ref.sha
        for n, code in _numbered_source_lines(ref)
        if fragment in code
    }
    if len(locations) == 1:
        sha, line, code = locations.pop()
        # A wrong line cannot turn e.g. unpublish(invoice) into publish(invoice).
        if re.search(r"(?<![\w$])" + re.escape(fragment) + r"(?![\w$])", code):
            return {**citation, "line": line, "sha": sha}
    return None


class FindingCheckpointUnavailable(RuntimeError):
    """A failed durable read must not silently restart an investigation."""


class FindingTurnYield(Exception):
    """A verified prefix is durable and another PR needs this lane."""


class PreparedEvidence:
    """Single-use in-process handoff of redacted input after a fair turn.

    No Git handles, provider objects, tokens or verdicts. A miss always rebuilds
    against the authorized tree. Durable checkpoints still contain only receipts.
    """

    def __init__(self, limit=12, ttl=1200):
        self.limit = limit
        self.ttl = ttl
        self.entries = OrderedDict()
        self.lock = Lock()

    def save(self, key, prepared, *, now):
        refs, limited, unit, behavior = prepared
        if behavior is None or len(behavior.units) > 2048:
            return
        # A single reference may hold every line of its file. Count each
        # distinct line list once, including separate reads of the same blob.
        sources = {id(u.lines): u.lines for u in behavior.units.values()}
        if unit:
            sources[id(unit.lines)] = unit.lines
        size = sum(sys.getsizeof(r.excerpt) for r in refs)
        for lines in sources.values():
            size += sys.getsizeof(lines) + sum(map(sys.getsizeof, lines))
            if size > 3 * 1024 * 1024:
                return
        with self.lock:
            self.entries[key] = (now + self.ttl, (refs, limited, unit, replace(behavior)))
            self.entries.move_to_end(key)
            while len(self.entries) > self.limit:
                self.entries.popitem(last=False)

    def take(self, key, *, now):
        with self.lock:
            entry = self.entries.pop(key, None)
            if entry and entry[0] > now:
                return entry[1]
        return None


prepared_evidence = PreparedEvidence()


def restore_citations(grade, refs):
    """Rebuild quotations from a fresh ordered page, using only its current pins."""
    citations = []
    for index, line, start, length in grade["positions"]:
        ref = refs[index]
        code = dict(_numbered_source_lines(ref))[line]
        citations.append(
            {
                "repository": ref.repository,
                "sha": ref.sha,
                "path": ref.path,
                "line": line,
                "quote": code[start : start + length],
            }
        )
    return {**grade, "citations": citations}


def grade_receipt(grade, refs):
    """Persist source offsets and the sanitized decision without the quoted code."""
    positions = []
    for cite in grade["citations"]:
        ref = _cited_source(cite, refs)
        if ref is None:
            return None
        code = dict(_numbered_source_lines(ref))[cite["line"]]
        quote = cite["quote"].strip()
        positions.append([refs.index(ref), cite["line"], code.index(quote), len(quote)])
    return {
        "basis": grade["basis"],
        "relation": grade["relation"],
        "evidence": grade["evidence"],
        "reason": _verdict_text(redact_evidence(grade["reason"])),
        "positions": positions,
        "reachability": grade.get("reachability"),
        **(
            {"comparison": grade["comparison"]}
            if isinstance(grade.get("comparison"), dict)
            and all(
                str(k).isdigit() and v in ("distinct", "repeat", "new_evidence", "uncertain")
                for k, v in grade["comparison"].items()
            )
            else {}
        ),
    }


class CitationRecovery:
    """Store no source excerpts. Reread authorized objects and revalidate every citation."""

    def __init__(self, store, key: str, previous: dict):
        self.store = store
        self.key = self.page = key
        self.previous = previous
        self.manifest_id = None
        self.saved = 0
        self.progress: dict | None = None
        self.can_yield = True
        self.pages: dict[str, dict] = {}
        self.metrics = {"reused_pages": 0, "repair_pages": 0, "relocated_lines": 0}

    @classmethod
    async def open(cls, llm, pr, scope, finding, request):
        from mira.ai.runtime import FlowProvider
        from mira.core.review_limits import verify_fast

        if not verify_fast() or not isinstance(llm, FlowProvider):
            return None
        shared = llm.shared
        identity = [
            shared.get(k)
            for k in ("job_id", "verification_manifest_id", "verification_candidate_key")
        ]
        if not shared.get("finding_verification") or not all(identity):
            return None
        flow = llm.snapshot.get(llm.scenario)
        if not flow:
            return None
        key = "citation-retry-v1:" + _digest(
            [
                identity,
                pr.platform,
                pr.owner,
                pr.repo,
                pr.number,
                pr.base_sha,
                pr.head_sha,
                scope,
                asdict(finding),
                request,
                shared.get("verification_policy"),
                shared.get("review_strategy"),
                llm.scenario,
                flow,
            ]
        )
        store = llm.runtime.store
        state = (
            cls(store, key, {})
            if shared.get("verification_attempt") == 1
            else await cls.resume(store, key)
        )
        if state:
            state.manifest_id = shared["verification_manifest_id"]
            state.progress = shared.get("verification_progress")
        return state

    @classmethod
    async def resume(cls, store, key):
        try:
            prior = await asyncio.to_thread(store.get_review_checkpoint, key)
            prior = prior if isinstance(prior, dict) else {}
            if hasattr(store, "load_review_checkpoints"):
                prefix = key + ":"
                receipts = await asyncio.to_thread(store.load_review_checkpoints, prefix)
                pages = prior.setdefault("pages", {})
                pages.update({k.removeprefix(prefix): v for k, v in receipts.items()})
                if prior.get("retry") in pages:
                    prior.pop("retry")
        except Exception:
            from mira.core import review_limits

            if review_limits.dynamic_scaling():
                raise FindingCheckpointUnavailable(
                    "Pinned verification checkpoints could not be loaded."
                ) from None
            logger.warning("Citation recovery unavailable. Checking pinned pages directly.")
            return None
        return cls(store, key, prior if isinstance(prior, dict) else {})

    async def checkpoint(self):
        if self.page in self.previous.get("pages", {}):
            return
        if self.page not in self.pages:
            self.can_yield = False
            return
        try:
            await asyncio.to_thread(
                self.store.save_review_checkpoint, self.key + ":" + self.page, self.pages[self.page]
            )
            self.saved += 1
            if self.progress is not None:
                self.progress["saved_pages"] = self.saved
        except Exception:
            self.can_yield = False
            logger.warning("Could not save verified page. Continuing this turn.")

    async def rotate_if_needed(self):
        # Only preempt before a fresh inference. Fully cached claims can finish.
        if not (self.can_yield and self.manifest_id and self.saved >= 2):
            return
        if hasattr(self.store, "other_finding_waiting") and await asyncio.to_thread(
            self.store.other_finding_waiting, self.manifest_id
        ):
            raise FindingTurnYield

    def begin_page(self, refs, directions):
        # Bind each decision to the entire ordered prompt prefix, including history
        # and the exact text of every authorized excerpt. Only its hash is stored.
        self.page = _digest([self.page, directions, [asdict(ref) for ref in refs]])
        if self.progress is not None:
            self.progress["page_fingerprint"] = self.page
        if self.previous.get("retry") == self.page:
            self.metrics["repair_pages"] += 1
            return None, True
        try:
            grade = self.previous["pages"][self.page]
            restored = restore_citations(grade, refs)
        except (IndexError, KeyError, TypeError, ValueError):
            return None, False
        self.metrics["reused_pages"] += 1
        if self.progress is not None:
            self.progress["reused_pages"] = self.metrics["reused_pages"]
        return restored, False

    def remember(self, grade, refs):
        if receipt := grade_receipt(grade, refs):
            self.pages[self.page] = receipt

    async def save_mismatch(self):
        # The normal retry budget and queue still govern the next inference.
        # A failed checkpoint write must not change the classification or its limits.
        try:
            await asyncio.to_thread(
                self.store.save_review_checkpoint,
                self.key,
                {"pages": self.pages, "retry": self.page},
            )
            if self.progress is not None:
                self.progress.update(failed_page=self.page, repair_checkpoint=True)
        except Exception:
            logger.warning("Citation recovery unavailable. The verifier will recheck the source.")
