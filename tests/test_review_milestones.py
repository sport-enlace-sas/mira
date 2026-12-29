from unittest.mock import MagicMock

import pytest

from mira.ai.audit import ReviewTrace
from mira.core.review_milestones import record_publication, service_window, target_seconds


def test_service_window_distinguishes_late_blocked_and_oversized():
    assert [target_seconds(n) for n in (1, 10, 11, 50, 51, 150, 151)] == [
        600,
        600,
        1800,
        1800,
        3600,
        3600,
        None,
    ]
    metrics = {"ready_at": 10, "eligible_files": 10}
    assert service_window(metrics, None, now=615)["state"] == "overdue"
    assert service_window(metrics, {"at": 80, "complete": False}, now=615)["state"] == "blocked"
    assert service_window(metrics, {"at": 609, "complete": True}, now=651)["state"] == "on_time"
    assert service_window(dict(metrics, eligible_files=211), None, now=6011)["state"] == "tracking"


async def test_status_edits_and_session_wait_do_not_extend_progress_deadline():
    trace = ReviewTrace(MagicMock(), 12, 1, 3)
    try:
        trace.observe({"id": "a", "scenario": "security", "status": "running", "steps": []})
        trace.emit()
        assert trace.stalled(trace.started_monotonic + 901)
        trace.observe({"id": "a", "scenario": "security", "status": "success", "steps": []})
        assert not trace.stalled(trace.last_progress + 899)
        previous = trace.last_progress
        trace.observe({"id": "a", "scenario": "security", "status": "success", "steps": []})
        assert trace.last_progress == previous
        trace.record_result({"conclusion": "success"})
        assert not trace.stalled(trace.started_monotonic + 2000)
    finally:
        trace._snapshot_timer.cancel()


async def test_first_delivery_receipt_is_immutable(tmp_path, monkeypatch):
    from mira.ai.store import AIStore
    from mira.dashboard.db import AppDatabase

    for name in ("MIRA_DYNAMIC_SCALING", "MIRA_VERIFY_FAST", "MIRA_LATEST_ONLY"):
        monkeypatch.setenv(name, "1")
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="sample-password")
    store = AIStore(db, tmp_path / "private")
    manifest = {
        "id": "a",
        "head_sha": "f" * 40,
        "base_sha": "b" * 40,
        "complete": True,
        "verification_pending": False,
        "counts": {"reviewed": 10},
    }
    try:
        await record_publication(store, manifest, 42, "success")
        await record_publication(store, manifest, 50, "neutral")
        receipt = store.state("review-delivery:a")
        assert receipt["complete"] and receipt["check_id"] == 42
    finally:
        db._sqlite_conn.close()


@pytest.mark.parametrize("completed", [False, True])
async def test_historical_check_is_not_a_delivery_receipt(completed, monkeypatch):
    import httpx

    from mira.providers.github import GitHubProvider
    from tests.test_finding_delivery import HEAD, PR

    def reply(request):
        if request.url.path.endswith("/pulls/14"):
            return httpx.Response(200, json={"state": "closed", "merged": True})
        return httpx.Response(
            200,
            json={
                "id": 19,
                "app": {"slug": "mira"},
                "name": "Inlaze Advisory Reviewer",
                "head_sha": HEAD,
                "status": "completed" if completed else "in_progress",
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reply), **kw)
    )
    outcome = await GitHubProvider("fixture").update_audit_check(
        PR,
        19,
        expected_app="mira",
        conclusion="success",
        title="Verified",
        summary="Verified",
        details="",
        finding_progress=True,
    )
    assert outcome == "historical"


async def test_thread_pending_is_not_a_terminal_receipt(monkeypatch):
    from mira.core import review_milestones

    monkeypatch.setattr(review_milestones, "dynamic_scaling", lambda: True)
    store = MagicMock()
    await record_publication(
        store,
        {
            "id": "example",
            "finding_queue": {"threads_pending": 1},
            "base_sha": "b",
            "head_sha": "c",
            "counts": {},
        },
        1,
        "neutral",
    )
    store.execute.assert_not_called()
