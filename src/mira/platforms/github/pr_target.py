"""Resolve explicitly requested GitHub pull requests without trusting input URLs."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mira.platforms.github.auth import GitHubAppAuth

_PULL_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9_.-]{1,100})"
    r"/pull/([1-9][0-9]{0,9})/?(?:[?#][^\s]*)?"
)
_SHA = re.compile(r"[0-9a-f]{40}")


class PullRequestUnavailable(Exception):
    pass


@dataclass(frozen=True)
class PullTarget:
    owner: str
    repo: str
    number: int
    head: str
    base: str
    base_ref: str
    title: str
    installation: int
    private: bool
    draft: bool
    closed: bool
    author: str
    description: str
    labels: frozenset[str]
    head_ref: str = ""

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


def parse_pull_link(link: str) -> tuple[str, str, int]:
    match = _PULL_URL.fullmatch(link.strip())
    if match is None or match[2] in {".", ".."} or int(match[3]) > 2_147_483_647:
        raise ValueError(
            "Enter a GitHub PR URL in the format https://github.com/owner/repo/pull/number"
        )
    return match[1], match[2], int(match[3])


async def resolve_pull(
    auth: GitHubAppAuth, owner: str, repo: str, number: int, installation: int | None = None
) -> PullTarget:
    installation = installation or await auth.find_repo_installation(owner, repo)
    if installation is None:
        raise PullRequestUnavailable("MIRA is not installed in this repository")
    data = await auth.get_pull(installation, owner, repo, number)
    if data is None:
        raise PullRequestUnavailable("The PR could not be found or MIRA cannot access it")
    head, base = data["head"], data["base"]
    head_repo, base_repo = head.get("repo"), base.get("repo")
    if (
        not head_repo
        or not base_repo
        or head_repo["id"] != base_repo["id"]
        or head_repo.get("fork")
    ):
        raise PullRequestUnavailable("The PR branches must belong to the same repository")
    if not _SHA.fullmatch(head["sha"]) or not _SHA.fullmatch(base["sha"]):
        raise PullRequestUnavailable("GitHub did not return full commit SHAs for this PR")
    return PullTarget(
        owner=base_repo["owner"]["login"],
        repo=base_repo["name"],
        number=number,
        head=head["sha"],
        base=base["sha"],
        base_ref=base["ref"],
        title=data.get("title") or "",
        installation=installation,
        private=bool(base_repo.get("private", True)),
        draft=bool(data.get("draft")),
        closed=data["state"] != "open",
        author=(data.get("user") or {}).get("login", ""),
        description=data.get("body") or "",
        labels=frozenset(label["name"] for label in data.get("labels", [])),
        head_ref=head.get("ref") or "",
    )
