# Review capacity and evidence retention

A confirmed GitHub merge pauses immutable review jobs, finding verification and
pending reports for that repository and PR number. The database retains each
base and head, checkpoint, discussion, finding, decision and delivery receipt.
A draft, a changed base or a new push does not create a merge pause.
The pause is independent of the review version and of worker restarts.

The queue uses two configurable daily admission limits in UTC.

| Work | Environment variable | Default tokens per day |
| --- | --- | ---: |
| Historical versions and their verification | `MIRA_HISTORY_DAILY_TOKENS` | 1,000,000 |
| Learning from review discussions | `MIRA_LEARNING_DAILY_TOKENS` | Uncapped with dynamic scaling, otherwise 250,000 |

Zero prevents admission for that lane. An active PR keeps its normal provider
limits. These are admission thresholds. Already admitted work can finish and
the audit queue can take time to flush. The totals include cached tokens when
reported by the provider and do not estimate the subscription reset date.
Inspect `mira_review_spend` by UTC day and lane. Each inference run contributes
once even when the audit queue redelivers an event. Queued work becomes
eligible again after the UTC day changes.

With dynamic scaling, leave the learning limit unset to keep processing the
backlog across the UTC day. Explicit limits still apply at claim and inference
time. Invalid values retain the 250,000-token fallback. Spend remains recorded.
Two of every three batches favor the most recent explicit correction or
dismissal. The third takes the oldest eligible reply, including expired
leases and retries. GitHub throttling pauses the affected installation.
Model quota exhaustion pauses learning across the shared flow. Both waits
preserve retry attempts. Each reply still requires independent authorization,
source assessment and human approval before a lesson can become active.

With current-first scheduling and dynamic scaling enabled, a single learning
call can borrow a spare parallel slot alongside live work. Under contention
it must wait ten minutes and earn background credit. Every waiting PR must
already have a slot in its requested live lane. A single-slot credential
continues to give live work priority.

Claude and Codex native session usage is refreshed under the credential lock.
If a provider requires interactive login, reconnect that specific session.
The configured review flow determines the model order.

A saved local verdict can be reused only after the new revision has been
inspected. MIRA compares the original candidate, PR, base, policy, model flow,
complete input blobs and excerpts. It validates the quoted lines again and
records the source SHA as `reused_from_sha`. Cases that depend on a prior
discussion, a consumer repository or incomplete evidence require a fresh call.

## Operator-run review workers

The production reviewer uses the deployment policy `exact_review_strategy: v4`
with an empty `MIRA_LIVE_TRIAL_ID`. Saved trial results keep their original
version. The revision of an AI model flow is independent of this setting.

Set `MIRA_CURRENT_FIRST=1` to defer admission of historical jobs, verification
and reports while unmerged current reviews are running or due. A running
historical review hands off between saved batches. A foreground waiter takes
the next available inference turn even after background work has accumulated
credit. Pending retries with a future backoff do not block recovery. Long
periods of continuous foreground traffic can delay historical work.

Set `MIRA_LATEST_ONLY=1` to review only the current eligible head and base of
each GitHub PR. This applies to all review workers, verification and reports.
The queue retires pending historical work on startup and on a change of revision.
An active review releases its claim before another revision of that PR starts.
The latest review still covers the entire eligible diff against its base.
Superseded snapshots retain their original usage, partial work and evidence.
A live GitHub observation can restore the exact pair after a force-push.
Manual cancellations stay cancelled. Unsetting the flag restores the historical
scheduling policy for future pushes without replaying retired work.

### Live finding verification

Set `MIRA_VERIFY_FAST=1` with `MIRA_CURRENT_FIRST=1` and `MIRA_LATEST_ONLY=1`
to prioritize finishing current reviews. A busy single slot alternates review
and verification. Two slots share competing live work and either lane can
borrow idle capacity. Secondary reports, learning and standalone indexing wait
behind live work. These rules do not interrupt a running inference.

After probing eligible accounts in model order, review, security and live verification wait for the
first available turn across the configured routes. Only one request acquires
the credential. Account assignments, quota reserves and access checks still
apply. The trace records `review_wait` or `verification_wait`, followed by
`first_available_review_turn` or `first_available_verification_turn`.
A provider with no usable quota cannot take an inference.

Two related first attempts on the same manifest can share the initial source
pass. Each keeps its own lease, citations, verdict and retry budget. The run
records `verification_candidate_keys`. Each attempt records `grouped_verification`
and a share of the usage. Sum the run once. The verifier can relocate a unique
exact quote within the supplied pinned source or revalidate saved pages on
retry. Inspect `citation_recovery` on the resulting verdict.

Unset `MIRA_VERIFY_FAST` and redeploy to revert to individual verification.
No data migration, manual requeue or deletion of review checkpoints is needed.

For private, operator-run CI only, `MIRA_CLAUDE_REVIEW_OWNER` names the GitHub
owner. `MIRA_CLAUDE_REVIEW_PROFILES` is a comma-separated list of lowercase
SHA-256 digests of `credential_id:casefolded_email` from ready, identified
native profiles on the same connection. Use the email reported by the native
client, trimmed and case-folded. Duplicate logins count as one profile. Assign only the operator's authorized native
Claude Code profiles for their own repository checks. Never use this setting
for a hosted end-user service. Use organization API credentials for that case.
A replacement or a new profile requires explicit assignment. Unset the profile
list to restore preferred-only behavior. This leaves interactive prompts,
pinned diagnostics and metered billing routes unchanged. Each identified
account gets one isolated CLI invocation at a time. The usual expiry, model
access, pause, usage reserve and cooldown checks still apply.

The catalog worker queries Claude Code initialization daily and Codex model
discovery hourly. It skips a busy profile and checks again every five minutes.
An empty or failed discovery retains the previous successful list. A listed
model still needs evidence of access. Refreshing never changes a live flow.

### Restart recovery

With fast verification enabled, a V4 job reclaimed after a worker restart
reports `interrupted_attempt` on its audit trace. Recovery uses the original
plan only within the same repository, PR, base, head, policy, job and audit
generation. Successful batch receipts must match the exact changed ranges.
An unfinished inference can run again. A manual fresh audit starts a new
generation. Ordinary retries keep the rendered-input check.

## Adaptive current reviews

The Railway image enables `MIRA_DYNAMIC_SCALING=1`. Both `MIRA_LATEST_ONLY=1`
and `MIRA_VERIFY_FAST=1` are required. The deployment owns the two ceilings.
Repository configuration cannot change either ceiling. A restart starts
at four review workers and four shared Codex calls. Verification has an
independent set of preparation lanes and uses the same Codex pool.

The supervisor samples every minute. Two consecutive samples with work
waiting for preparation and no ready calls add two workers if occupancy is
below 85% or the backlog reaches the worker count and workers do not outnumber
slots. Two samples above 85% with ready calls and P90 session wait above 30
seconds add two Codex slots. The threshold drops to 15 seconds if the backlog
reaches the worker count. The higher levels are six and eight.
An idle pool or missing quota readings decrease the limits in steps.
A quota response, repeated provider failures, GitHub throttling or insufficient
host/database headroom restore the baseline and inhibit growth for 15 minutes.
A rising rate of operation timeouts or unavailable checkpoints above 25% in at
least five recent decisions also trips this guard. Evidence limits and missing
citations still prevent approval but do not throttle unrelated reviews.
The sampler uses one read-only PostgreSQL snapshot for queue depth, health,
routing and quota. The log includes sample_ms. A stale reading (two seconds
or more) triggers the same baseline reset as a timeout unless a stronger
guard applies. Unprojected credentials cannot authorize growth.
A timeout reading or publishing capacity telemetry returns both limits to the
baseline. It preserves any existing cooldown and requires two fresh, matching
healthy observations for growth. The warning records the stage and remaining
cooldown. Provider cooldowns remain authoritative. Active calls drain without revocation.
Read the current sample in `ai_state` under `review-capacity` or search for
`Adaptive review capacity` in the service log.

The active queue alternates priority and rotation, with a separate first-service
opportunity lent back to regular work when idle. Unfinished verifications keep
their page receipts and receive resume priority after 90 seconds on two of
every four turns. The investigation can spend 480 seconds on work and
one extra 120-second recovery after evidence was saved. Waiting for a session
counts only toward a cumulative 960-second limit on worker ownership. Parked
time between turns consumes neither allowance. Attempt metrics record previous
worker and queue time separately in progressive_leased_ms and progressive_queue_ms.
Investigations making progress can read up to 24 additional evidence pages and
12 source lookups, within 14 turns including recovery. Ambiguous quotations
require more evidence. Technical blocks require follow-up and prevent approval.
The main review checks progress independently of status edits. After 15 minutes
without progress it can recover once, allowing a bounded grace period for a
running inference. Latest-version checks and immutable receipts still apply.

The reconciliation task rotates monitored repositories every 15 seconds.
It scans recent open reviews from the last 48 hours and confirms up to four
missing versions per turn with GitHub. It skips active live trials and author
filters when event attribution cannot be proven. Monitoring requires evidence
of two different automatic PRs on the same installation. Historical rows use
whole-second event time, initial audit generation and automatic review flags
as a proxy. Passive base movement alone does not trigger an extra review.

Compare the authenticated coverage endpoint's `service_window` with the
GitHub check on the exact head and base. The original GitHub update time
is an estimate when an event was missed. Targets for P90 are 10, 30 and 60
minutes for 1–10, 11–50 and 51–150 eligible files. Larger reviews are tracked
separately. A missing receipt is never a success. Count active overdue reviews,
blocked outcomes and late deliveries separately. Exclude superseded versions
from the current denominator and report their cost separately. Compare
token use, technical blocks, human questions and adjudicated accuracy across
matched sizes and model profiles before increasing sustained capacity.

For rollback, set `MIRA_DYNAMIC_SCALING=0` and redeploy. The effective limits
return to four and the earlier admission policy resumes. Keep latest-only
enabled. Preserve checkpoints, finding histories and publication receipts.
