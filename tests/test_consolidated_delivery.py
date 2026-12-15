"""A managed audit releases one durable batch after every decision, including retries."""

import pytest

from tests import test_finding_review_coordination as coordination

stores = coordination.stores
admit = coordination.admit
verify_next = coordination.verify_next


@pytest.mark.parametrize("method", ["claim_finding_review", "claim_finding_thread"])
def test_managed_review_waits_for_last_candidate(stores, method, monkeypatch):
    _, store, restarted = stores
    original = store.enqueue_finding_verifications

    def managed(manifest, context, candidates):
        context["delivery_mode"] = "consolidated"
        original(manifest, context, candidates)

    monkeypatch.setattr(store, "enqueue_finding_verifications", managed)
    keys = admit(stores, "together", ["first", "second", "third"])
    verify_next(store, "confirmed")
    assert getattr(restarted, method)() is None
    pending = store.claim_finding_verification()
    store.retry_finding_verification(
        "together", pending["candidate_key"], pending["claim_token"], "wait", delay=0
    )
    verify_next(store, "inconclusive")
    assert getattr(restarted, method)() is None
    retry = restarted.claim_finding_verification()
    assert restarted.finish_finding_verification(
        "together",
        retry["candidate_key"],
        retry["claim_token"],
        {"disposition": "rejected", "reason": "Counterexample."},
    )
    batch = restarted.claim_finding_review()
    assert [e["candidate_key"] for e in batch["entries"]] == [
        k for k in keys if k != retry["candidate_key"]
    ]
    assert not store.claim_finding_review()
    assert not store.claim_finding_thread()


def test_legacy_unfinished_group_can_still_deliver(stores):
    _, store, restarted = stores
    admit(stores, "early", ["one", "two"])
    verify_next(store, "confirmed")
    assert len(restarted.claim_finding_review()["entries"]) == 1
