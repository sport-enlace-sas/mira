"""Verification, live reviews and reports competing for managed inference turns."""

import asyncio

import pytest

from mira.ai.inference_slots import AccountBusy
from mira.ai.review_turns import ReviewTurns


async def test_verifiers_and_reviews_alternate_on_each_saturated_account(monkeypatch):
    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    accounts = [ReviewTurns(), ReviewTurns()]

    async def contend(turns):
        order = []

        async def request(pr, phase):
            async with turns.acquire(
                pr,
                background=phase == "summary",
                phase=phase,
                verification=phase in {"self_critique", "fix_verification"},
            ):
                order.append(pr)
                await asyncio.sleep(0)

        async with asyncio.TaskGroup() as tasks, turns.acquire("busy", background=False):
            for key, phase in [
                ("report", "summary"),
                ("A", "review"),
                ("A", "security"),
                ("B", "review"),
                ("X", "self_critique"),
                ("X", "fix_verification"),
                ("Y", "self_critique"),
            ]:
                tasks.create_task(request(key, phase))
            await asyncio.sleep(0)
        return order

    async with asyncio.timeout(3):
        orders = await asyncio.gather(*(contend(account) for account in accounts))
    assert orders == [["X", "A", "Y", "B", "X", "A", "report"]] * 2


async def test_backlogged_report_yields_to_first_verification_then_gets_its_budget(monkeypatch):
    monkeypatch.delenv("MIRA_CURRENT_FIRST", raising=False)
    now = 0.0
    turns = ReviewTurns(lambda: now)
    order = []

    async def run(key, **kwargs):
        async with turns.acquire(key, **kwargs):
            order.append(key)

    async with asyncio.TaskGroup() as tasks, turns.acquire("busy", background=False):
        tasks.create_task(run("report", background=True))
        await asyncio.sleep(0)
        now += 900
        tasks.create_task(run("review", background=False))
        tasks.create_task(run("verifier", background=False, verification=True))
        await asyncio.sleep(0)
    assert order == ["verifier", "report", "review"]


async def test_dual_slot_preserves_one_slot_per_contended_live_lane(monkeypatch):
    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    turns = ReviewTurns(capacity=2)
    started = asyncio.Queue()
    release = asyncio.Event()

    async def run(key, verification):
        async with turns.acquire(key, background=False, verification=verification):
            started.put_nowait(key)
            await release.wait()

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        async with turns.acquire("active-review", background=False):
            async with turns.acquire("other-review", background=False):
                tasks.create_task(run("verification-1", True))
                tasks.create_task(run("verification-2", True))
                tasks.create_task(run("review", False))
                await asyncio.sleep(0)
            assert await started.get() == "verification-1"
        assert await started.get() == "review"
        release.set()
    assert started.get_nowait() == "verification-2"


async def test_archived_findings_and_cancelled_probes_cannot_take_a_live_turn(monkeypatch):
    monkeypatch.setenv("MIRA_CURRENT_FIRST", "1")
    turns = ReviewTurns()
    order = []

    async def run(key, **kwargs):
        async with turns.acquire(key, **kwargs):
            order.append(key)

    async with (
        asyncio.timeout(3),
        asyncio.TaskGroup() as tasks,
        turns.acquire("busy", background=False),
    ):
        with pytest.raises(AccountBusy):
            await run("probe", background=False, verification=True, wait=False)
        tasks.create_task(run("archive", background=True, verification=True))
        cancelled = tasks.create_task(run("cancelled", background=False, verification=True))
        tasks.create_task(run("live-review", background=False))
        tasks.create_task(run("live-verifier", background=False, verification=True))
        await asyncio.sleep(0)
        cancelled.cancel()
    assert order == ["live-verifier", "live-review", "archive"]
    assert turns.owner is None


@pytest.mark.parametrize("first", [False, True])
async def test_four_slots_fill_the_underrepresented_live_lane(first):
    turns = ReviewTurns(capacity=4)
    order = []

    async def request(verification):
        async with turns.acquire("next", background=False, verification=verification):
            order.append(verification)

    async with (
        asyncio.timeout(3),
        turns.acquire("oldest", background=False, verification=first),
        turns.acquire("A", background=False, verification=not first),
        turns.acquire("B", background=False, verification=not first),
        asyncio.TaskGroup() as tasks,
        turns.acquire("releasing", background=False),
    ):
        for verification in (not first, first):
            tasks.create_task(request(verification))
        await asyncio.sleep(0)
    assert order == [first, not first]


async def test_first_verification_even_if_pr_is_still_reviewing():
    turns = ReviewTurns(capacity=4)
    order = []

    async def request(pr):
        async with turns.acquire(pr, background=False, verification=True):
            order.append(pr)

    async with turns.acquire("earlier", background=False, verification=True):
        pass
    async with (
        asyncio.timeout(3),
        turns.acquire("new", background=False),
        turns.acquire("older", background=False, verification=True),
        turns.acquire("large", background=False, verification=True),
        asyncio.TaskGroup() as tasks,
        turns.acquire("large", background=False, verification=True),
    ):
        for pr in ("earlier", "new", "large"):
            tasks.create_task(request(pr))
        await asyncio.sleep(0)
    assert order == ["new", "earlier", "large"]


async def test_busy_reprobe_preserves_the_visible_wait(monkeypatch):
    from types import SimpleNamespace

    import mira.ai.live_routes as routes

    async def granted(*args):
        return 1

    from mira.ai.adaptive_capacity import Capacity

    route = SimpleNamespace(
        wait_for_slot=True,
        capacity_key="shared",
        account_key="single",
        credential_id="active",
        credential={"revision": 3},
        selected_effort=None,
        connection={"id": "one", "name": "primary", "provider": "codex-cli"},
    )

    async def probes():
        yield (
            0,
            0,
            SimpleNamespace(model="astra", id="first", name="primary", reasoning_effort="xhigh"),
            route,
        )

    monkeypatch.setattr(routes, "_claim", granted)
    stamp = [10.0]
    monkeypatch.setattr(
        routes, "time", SimpleNamespace(time=lambda: stamp[0], monotonic=lambda: stamp[0])
    )
    run = {
        "id": "one",
        "scenario": "self_critique",
        "status": "running",
        "steps": [
            {
                "provider": "codex-cli",
                "model": "astra",
                "result": "skipped",
                "cause": "capacity_busy",
                "credential_id": "active",
            },
            {
                "provider": "claude-cli",
                "model": "last",
                "result": "skipped",
                "cause": "disabled",
                "credential_id": "inactive",
            },
        ],
    }
    updates = []
    async for choice in routes.live_routes(
        probes(), None, "pr", run, updates.append, phase="", parallel=True
    ):
        stamp[0] += 5
        choice[3].busy = len(updates) == 1
    assert [item["verification_wait"]["since"] for item in updates] == [10.0, 10.0]
    capacity = Capacity(8, 8)
    for update in updates:
        step = update["steps"][-1]
        assert step["provider"] == "codex-cli" and step["model"] == "astra"
        assert step["credential_id"] == "active"
        assert step["usage"] == {} and step["duration_ms"] == 0
        assert step["reasoning_effort"] == "xhigh" and step["credential_revision"] == 3
        assert step["attempt"] == 1 and step["refresh_attempted"] is False
        capacity.observe(update, 70.0)
    assert capacity.delays(140.0) == [70.0]
    assert run["steps"][-1]["provider"] == "claude-cli"
