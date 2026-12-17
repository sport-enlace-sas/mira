"""Record a manually verified Railway billing line for one retired Web CI sandbox."""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict, astuple, dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation

import httpx

from mira.web_ci.queue import PREFLIGHT_CENTS, Budget, Queue
from mira.web_ci.railway import Railway


@dataclass(frozen=True)
class Receipt:
    run_id: int
    attempt: int
    sandbox: str
    actual_usd: Decimal
    evidence: str
    operator: str


def reconcile(queue: Queue, receipt: Receipt, *, apply: bool = False) -> Budget:
    """Only an authorized operator with per-VM billing evidence can record a charge."""
    if not receipt.actual_usd.is_finite() or receipt.actual_usd <= 0:
        raise ValueError("Expected a positive gross USD amount")
    for value in (receipt.sandbox, receipt.evidence, receipt.operator):
        if not value or value.strip() != value or not value.isprintable():
            raise ValueError("Expected sandbox, unique billing line reference and operator")
    with queue.transaction() as db:
        # Use the same transaction lock as admission. Never change the original
        # reservation, settle a live/uncertain create or reuse a billing line.
        row = db.execute(
            """
            SELECT 1 FROM mira_web_ci q
            WHERE (q.run_id,q.attempt,q.sandbox)=(%s,%s,%s)
            AND q.state IN ('done','failed') AND NOT q.active
            AND (q.started_at IS NOT NULL OR q.reserved_cents > 0)
            AND NOT EXISTS (
                SELECT FROM mira_web_ci_costs c WHERE (c.run_id,c.attempt)=(q.run_id,q.attempt)
                OR c.sandbox=q.sandbox OR c.evidence=%s
            ) FOR UPDATE
            """,
            (receipt.run_id, receipt.attempt, receipt.sandbox, receipt.evidence),
        ).fetchone()
        if not row:
            raise ValueError("Missing, active, mismatched or already reconciled reservation")
        if apply:
            db.execute(
                """INSERT INTO mira_web_ci_costs
                   (run_id,attempt,sandbox,actual_usd,evidence,operator)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                astuple(receipt),
            )
        return queue._budget(db)


async def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--sandbox", required=True)
    parser.add_argument("--gross-usd", required=True, help="Verified per-VM cost before credits")
    parser.add_argument("--evidence", required=True, help="Unique billing line ID without secrets")
    parser.add_argument("--operator", required=True)
    parser.add_argument("--apply", action="store_true", help="Persist this verified billing line")
    args = parser.parse_args(argv)
    try:
        gross = Decimal(args.gross_usd)
    except InvalidOperation:
        parser.error("Invalid USD amount")
    receipt = Receipt(args.run_id, args.attempt, args.sandbox, gross, args.evidence, args.operator)
    # This checks VM identity and termination only. Railway's project metrics
    # cannot attribute a gross amount to a VM. Never derive one from aggregates.
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
        railway = Railway(client, os.environ["MIRA_WEB_RAILWAY_TOKEN"])
        data = await railway.graphql(
            """query($id:String!,$env:String!) {
                sandbox(id:$id,environmentId:$env){id environmentId status}
            }""",
            id=receipt.sandbox,
            env=os.environ["RAILWAY_ENVIRONMENT_ID"],
        )
        guest = data.get("sandbox") or {}
        if (
            guest.get("id") != receipt.sandbox
            or guest.get("environmentId") != railway.environment
            or guest.get("status") != "DESTROYED"
        ):
            raise ValueError("Railway did not confirm the retired sandbox in this environment")
    budget = reconcile(Queue(os.environ["DATABASE_URL"]), receipt, apply=args.apply)
    result = {
        "applied": args.apply,
        "run_id": receipt.run_id,
        "attempt": receipt.attempt,
        "sandbox": receipt.sandbox,
        "receipt_cents": int((gross * 100).to_integral_value(rounding=ROUND_CEILING)),
        # Keep both keys for readers of the earlier capped pilot output.
        "cap_cents": None,
        "preflight_cents": PREFLIGHT_CENTS,
        "remaining_cents": None,
        **asdict(budget),
    }
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
