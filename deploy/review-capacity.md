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
| Learning from review discussions | `MIRA_LEARNING_DAILY_TOKENS` | 250,000 |

Zero prevents admission for that lane. An active PR keeps its normal provider
limits. These are admission thresholds. Already admitted work can finish and
the audit queue can take time to flush. The totals include cached tokens when
reported by the provider and do not estimate the subscription reset date.
Inspect `mira_review_spend` by UTC day and lane. Each inference run contributes
once even when the audit queue redelivers an event. Queued work becomes
eligible again after the UTC day changes.

Claude and Codex native session usage is refreshed under the credential lock.
If a provider requires interactive login, reconnect that specific session.
The configured review flow determines the model order.

A saved local verdict can be reused only after the new revision has been
inspected. MIRA compares the original candidate, PR, base, policy, model flow,
complete input blobs and excerpts. It validates the quoted lines again and
records the source SHA as `reused_from_sha`. Cases that depend on a prior
discussion, a consumer repository or incomplete evidence require a fresh call.
