"""Language cues for a reply, independent of author and thread authorization."""

import re

_REJECTED = re.compile(r"^(?:rechazad[oa]|rejected)(?=\**(?:[.,:;!]|$|\s+[—-]\s+))", re.I)
_OBJECTION = re.compile(
    r"[?¿]|\b(?:but|however|regression|regressed|fixed|pero|sin embargo|regresión|corregid[oa])\b",
    re.I,
)


def has_objection(reply: str) -> bool:
    return bool(_OBJECTION.search(reply))


def explicit_rejection(reply: str) -> bool:
    """Require a standalone decision, not a description like 'rejected requests'."""
    return bool(_REJECTED.match(reply.strip().lstrip("* ")) and not has_objection(reply))
