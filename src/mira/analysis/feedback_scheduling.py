"""Untrusted scheduling hints. Never reuse a verdict or bypass GitHub authorization."""

from __future__ import annotations

import hashlib
import json
import re

from mira.core.evidence_sources import CODE_EXTENSIONS
from mira.core.reply_intent import explicit_rejection

_DISMISSAL = re.compile(
    r"\b(?:false[ -]positive|falso positivo|by design|por dise[ñn]o|intentional|intencional|"
    r"no aplica|not applicable|reject|dismiss|descartado|disagree)\b"
)
_NEGATION = re.compile(
    r"\b(?:not (?:a )?|no (?:es )?(?:un )?)(?:false[ -]positive|falso positivo|by design|por dise[ñn]o|intentional|intencional)\b"
)
_DECISION = re.compile(
    r"^(?:(?:i |we )?(?:already )?(?:fixed|addressed|corrected)|"
    r"(?:ya )?(?:(?:lo |la )?correg[ií]|corregid[oa]|resuelt[oa]|solucionad[oa])|"
    r"dismissed|descartad[oa]|resolved(?=[*.,:;!]|$))\b"
)
_CITATION = re.compile(rf"([\w@.\[\]/+-]{{1,400}}\.{CODE_EXTENSIONS})(?::|#l)([1-9]\d{{0,6}})\b")


def _digest(*values) -> str:
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def feedback_hints(text: str, original: str, reply: str = "") -> dict:
    """Favor explicit replies. Only digests and scheduling flags enter the queue."""
    text = " ".join(text[:2500].casefold().split())
    citations = sorted(set(_CITATION.findall(text)))
    rejected = explicit_rejection(text)
    dismissal = bool(
        citations and (_DISMISSAL.search(text) or rejected) and not _NEGATION.search(text)
    )
    statement = text.lstrip("* ")
    claim = re.sub(r"^(?:this is (?:a )?|es (?:un )?)", "", statement)
    decision = bool(
        (rejected or _DECISION.match(statement) or _DISMISSAL.match(claim))
        and "?" not in text
        and "¿" not in text
    )
    # Different wording may cite the same guard. Generic acknowledgements are
    # too weak to link distinct findings, even when their text is identical.
    identity = citations if dismissal else (text if len(text) >= 24 else "")
    return {
        "reply_group": _digest(identity) if identity else "",
        "revision_group": _digest(original, reply) if original or reply else "",
        "evidenced_dismissal": dismissal,
        "explicit_decision": decision,
    }


def seed_feedback_groups(store) -> None:
    """Match legacy native replies only to unique published parent receipts.

    A repeated title is useful for batching. It says nothing about whether
    the author dismissed the finding. No comment bodies or network requests.
    """

    def field(column: str, key: str) -> str:
        if store.db._backend == "postgres":
            return f"(CAST({column} AS json)->>'{key}')"
        return f"CAST(json_extract({column}, '$.{key}') AS TEXT)"

    eligible = "status='pending' AND attempts=0 AND recovery_id=0 AND reply_group IS NULL"
    rows = store.rows(
        f"SELECT j.owner,j.repo,j.reply_comment_id,MIN(t.head_sha),MIN({field('c.candidate_data', 'path')}),"
        f"MIN({field('c.candidate_data', 'title')}) "
        f"FROM (SELECT * FROM mira_thread_feedback_jobs WHERE {eligible} "
        "AND reply_comment_id>0 AND finding_comment_id>0 AND installation_id>0) j "
        "JOIN ai_finding_threads t ON t.repository=LOWER(j.owner || '/' || j.repo) AND t.pr_number=j.pr_number "
        f"AND {field('t.delivery', 'comment_id')}=CAST(j.finding_comment_id AS TEXT) "
        "JOIN ai_finding_groups g ON g.manifest_id=t.manifest_id AND g.attached=1 "
        f"AND {field('g.context_data', 'installation_id')}=CAST(j.installation_id AS TEXT) "
        "JOIN ai_finding_candidates c ON c.manifest_id=t.manifest_id AND c.candidate_key=t.candidate_key "
        f"WHERE t.status IN ('posted','existing') AND {field('t.delivery', 'surface')} IN ('inline','file') "
        "GROUP BY j.owner,j.repo,j.reply_comment_id HAVING COUNT(*)=1 "
        "ORDER BY j.owner,j.repo,j.reply_comment_id"
    )
    updates = [
        (_digest(path, " ".join(title.casefold().split())), _digest(head), owner, repo, reply)
        for owner, repo, reply, head, path, title in rows
        if head and path and title and title.strip()
    ]
    for offset in range(0, len(updates), 100):
        with store.transaction(write=True) as cur:
            cur.executemany(
                store.sql(
                    "UPDATE mira_thread_feedback_jobs SET reply_group=?,revision_group=? "
                    f"WHERE owner=? AND repo=? AND reply_comment_id=? AND {eligible}"
                ),
                updates[offset : offset + 100],
            )
