"""Promotion history is evidence, never a substitute for reviewing the candidate."""

from dataclasses import replace

import pytest

from mira.core.review_snapshot import ChangedPath, ReviewSnapshot
from mira.models import BotThreadRecord, PRInfo
from tests import test_finding_review_coordination as coordination

stores = coordination.stores
admit = coordination.admit

SOURCE = "a" * 40
BASE = "b" * 40
HEAD = "c" * 40
PR = PRInfo(
    "Release",
    "",
    "main",
    "dev",
    "https://github.com/acme/jobs/pull/8",
    8,
    "acme",
    "jobs",
    HEAD,
    BASE,
)


class Provider:
    def __init__(self):
        self.seen = []
        self.source = replace(
            PR, number=7, head_sha=SOURCE, base_branch="dev", head_branch="email", merged=True
        )

    async def get_pr_info(self, url):
        assert url == "https://github.com/acme/jobs/pull/7"
        return self.source

    async def get_all_bot_threads(self, pr, bot, *, discussion):
        self.seen.append(pr.number)
        return [
            BotThreadRecord(
                "prior",
                "src/main.py",
                20,
                "Require an action link",
                False,
                reply="Previous decision",
            ),
            BotThreadRecord(
                "other", "ignored.json", 2, "Unrelated", False, reply="Ignored content"
            ),
        ]


def snapshot():
    return ReviewSnapshot(
        "exact patch",
        (ChangedPath("src/main.py"), ChangedPath("ignored.json")),
        (("ignored.json", "Machine generated"),),
        BASE,
        merge_heads=(SOURCE,),
        equal_head=SOURCE,
    )


@pytest.mark.asyncio
async def test_history_is_scoped_and_anchor_does_not_move(stores):
    from mira.core.promotion import prepare_promotion

    _, store, restart = stores
    admit(stores, "initial", ["link"])
    provider = Provider()
    snap = snapshot()
    # Pre-upgrade evidence is related only until policy equivalence is proven.
    first = await prepare_promotion(store, provider, PR, snap, 42, "mira")
    data = first.summary
    assert data["sources"] == [
        {"pr_number": 7, "head_sha": SOURCE, "mode": "related", "thread_count": 1}
    ]
    assert "Previous decision" in first.discussion({"src/main.py"})
    assert first.discussion({"ignored.json"}) == ""
    assert "Ignored content" not in str(data)
    assert not data["scope_changed"]
    later = replace(PR, head_sha="d" * 40)
    more = replace(snap, paths=snap.paths + (ChangedPath("elsewhere.py"),))
    next_result = await prepare_promotion(restart, provider, later, more, 42, "mira")
    assert next_result.summary["scope_changed"]
    assert next_result.summary["anchor_head_sha"] == HEAD
    assert next_result.summary["current_head_sha"] == later.head_sha
    assert next_result.summary["added_paths"] == ["elsewhere.py"]
    assert snap.diff == more.diff == "exact patch"


@pytest.mark.asyncio
async def test_history_checks_policy_tree_and_head_before_labeling_identical(stores):
    import json

    from mira.core.promotion import prepare_promotion

    _, store, _ = stores
    admit(stores, "equivalent", ["link"])
    snap = snapshot()
    old = store.review_coverage("equivalent")
    old.update(
        merge_base_sha=BASE,
        policy_digest=snap.policy_digest,
        policy_source=snap.policy_source,
        complete=True,
    )
    store.execute(
        "UPDATE ai_review_coverage SET data=? WHERE id=?", (json.dumps(old), "equivalent")
    )
    provider = Provider()
    # The legacy test helper stores an empty base. Model a versioned admission.
    store.execute("UPDATE mira_review_jobs SET base_sha=? WHERE pr_number=7", (BASE,))
    result = await prepare_promotion(store, provider, PR, snap, 42, "mira")
    assert result.summary["sources"][0]["mode"] == "identical"
    for change in ({"merge_base": "f" * 40}, {"equal_head": ""}, {"exclusions": ()}):
        result = await prepare_promotion(store, provider, PR, replace(snap, **change), 42, "mira")
        assert result.summary["sources"][0]["mode"] == "related"


@pytest.mark.asyncio
async def test_foreign_threads_never_cross_installation_or_branch(stores):
    from mira.core.promotion import prepare_promotion

    _, store, _ = stores
    admit(stores, "foreign", ["link"])
    provider = Provider()
    for attr in [
        {"from_fork": True},
        {"base_branch": "other"},
        {"merged": False},
        {"head_sha": "f" * 40},
    ]:
        other = Provider()
        other.source = replace(other.source, **attr)
        res = await prepare_promotion(store, other, PR, snapshot(), 42, "mira")
        assert res.summary["sources"] == []
        assert other.seen == []
    await prepare_promotion(store, provider, PR, snapshot(), 99, "mira")
    assert not provider.seen


@pytest.mark.asyncio
async def test_history_lookup_error_leaves_review_visible_and_blocked(stores, monkeypatch):
    from mira.core.promotion import prepare_promotion

    _, store, _ = stores
    admit(stores, "lookup", ["link"])
    provider = Provider()

    async def unavailable(*args, **kwargs):
        raise RuntimeError("sensitive detail")

    monkeypatch.setattr(provider, "get_all_bot_threads", unavailable)
    result = await prepare_promotion(store, provider, PR, snapshot(), 42, "mira")
    assert result.summary["history_unavailable"]
    assert "sensitive detail" not in str(result.summary)


def test_read_git_lineage_uses_only_secondary_parents():
    from mira.core.review_snapshot import merge_sources

    async def fake_git(*args):
        if args[0] == "log":
            return f"{BASE} {SOURCE}\n{BASE} {'f' * 40}\n".encode()
        assert args[0] == "rev-parse"
        return b"same\nsame\nother\n"

    import asyncio

    heads, equal = asyncio.run(merge_sources(fake_git, BASE, HEAD))
    assert heads == (SOURCE, "f" * 40)
    assert equal == SOURCE


@pytest.mark.asyncio
async def test_no_candidate_audits_keep_prior_pin_and_open_history(stores):
    import json

    from mira.core.promotion import prepare_promotion

    db, store, _ = stores
    snap = snapshot()
    for number, head in [(7, SOURCE), (8, "e" * 40)]:
        db.enqueue_review_job(
            owner="acme",
            repo="jobs",
            pr_number=number,
            head_sha=head,
            pr_url="",
            pr_title="Review",
            installation_id=42,
            is_private=True,
        )
        store.execute("UPDATE mira_review_jobs SET base_sha=? WHERE pr_number=?", (BASE, number))
        job = store.rows("SELECT id FROM mira_review_jobs WHERE pr_number=?", (number,))[0][0]
        manifest_id = f"without-queue-{number}"
        store.save_review_coverage(
            {
                "id": manifest_id,
                "created_at": 100,
                "job_id": job,
                "platform": "github",
                "repository": "acme/jobs",
                "pr_number": number,
                "head_sha": head,
                "base_sha": BASE,
                "merge_base_sha": BASE,
                "complete": True,
                "policy_source": snap.policy_source,
                "policy_digest": snap.policy_digest,
                "inventory_complete": True,
                "files": [{"path": "src/main.py"}],
            }
        )
        store.execute(
            "INSERT INTO ai_runs(id,created_at,job_id,data) VALUES(?,?,?,?)",
            (
                f"audit:{job}",
                100,
                str(job),
                json.dumps({"result": {"coverage_manifest_id": manifest_id}}),
            ),
        )
    info = await prepare_promotion(store, Provider(), PR, snap, 42, "mira")
    assert info.summary["anchor_head_sha"] == "e" * 40
    assert info.summary["scope_changed"]
    assert info.summary["sources"][0]["mode"] == "identical"
    assert info.summary["unresolved_source"] == 1
    store.execute(
        "UPDATE ai_runs SET data=?",
        (json.dumps({"result": {"coverage_manifest_id": "without-queue-8"}}),),
    )
    mismatched = await prepare_promotion(store, Provider(), PR, snap, 42, "mira")
    assert mismatched.summary["sources"][0]["mode"] == "related"


@pytest.mark.asyncio
async def test_failed_lineage_never_cancels_immutable_inventory_or_fetches_for_features(stores):
    from mira.core.promotion import prepare_promotion
    from mira.core.review_snapshot import release_sources

    async def broken(*args):
        raise TimeoutError("private Git data")

    assert await release_sources(broken, replace(PR, head_branch="feature"), BASE) == (
        (),
        "",
        False,
    )
    parents, equal, missing = await release_sources(broken, PR, BASE)
    assert not parents and not equal and missing
    snap = replace(snapshot(), merge_heads=parents, equal_head=equal, lineage_unavailable=missing)
    review = await prepare_promotion(stores[1], Provider(), PR, snap, 42, "mira")
    assert review.summary["history_unavailable"]
    assert snap.diff == "exact patch" and len(snap.paths) == 2


@pytest.mark.asyncio
async def test_identical_earlier_parent_is_not_hidden_by_a_later_merge():
    from mira.core.review_snapshot import merge_sources

    async def fake(*args):
        if args[0] == "log":
            return f"{BASE} {SOURCE}\n{BASE} {'f' * 40}\n".encode()
        return b"same\nother\nsame\n"

    assert await merge_sources(fake, BASE, HEAD) == ((SOURCE, "f" * 40), "f" * 40)


def test_manual_sha_branch_recovery_requires_a_matching_live_pair():
    from mira.platforms.server import _recover_manual_branch

    old = replace(PR, head_branch=PR.head_sha)
    assert _recover_manual_branch(old, PR) == PR
    for other in [
        replace(PR, head_sha="f" * 40),
        replace(PR, base_sha="f" * 40),
        replace(PR, number=3),
        replace(PR, from_fork=True),
        replace(PR, repo="no"),
    ]:
        assert _recover_manual_branch(old, other) == old
    assert _recover_manual_branch(PR, replace(PR, head_branch="release")) == PR


def test_unknown_inventory_does_not_report_zero_paths():
    from mira.core.review_reports import _promotion_lines

    for missing in [
        {"scope_changed": True, "anchor_inventory_available": False},
        {"anchor_unverified": True},
    ]:
        lines = " ".join(_promotion_lines({"promotion_review": missing}))
        assert "unavailable" in lines and "0 added" not in lines
