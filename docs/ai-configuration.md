# AI connections and fallback flows

Administrators and delegated users configure AI at **Settings → AI connections and fallbacks**. Connection
secrets are write-only and encrypted with AES-256-GCM. The database contains
credential versions, immutable flow versions, scenario assignments, diagnostic
runs and administrative events. Prompts, output bodies and provider error bodies
are deliberately absent from diagnostic history.

## Connect, test and rotate

Create a connection, then choose **Open provider sign-in** for Claude/Codex. MIRA runs
the provider's native login in a new temporary home. Complete the official
provider's verification in your browser; paste the returned Claude authorization
code only if requested by that client. Login state belongs to the initiating
administrator, expires after ten minutes and is cancelled on process restart.
No password or mailbox access is collected. The resulting session is staged in
the encrypted database; it does not replace a working connection automatically.

API keys, compatible session JSON and AWS credentials can also be imported.
Static tokens require manual replacement; renewable sessions persist the native
client's updated authentication file under a distributed lock with revision CAS.
Use **Test and activate**: only a valid real inference activates the
candidate. A failed check preserves the previous active credential. Diagnostic
and model-discovery operations use the same per-credential lock as production.
Imports of an already known renewable session are rejected, including stale
snapshots from before renewal. Reuse its connection or connect a new session;
separate credential records must not compete for the same rotating token.
The provider, endpoint and region of a connection are immutable. Create a new
connection for a different destination; existing opaque credentials must never
be redirected to another server. Names and enabled state remain editable.

Model lists are scoped to credential versions. `listed` means the provider
returned the model; `verified` additionally requires a successful inference with
that exact model and reasoning effort. Claude CLI's registry is explicitly
unverified until tested. Models added to the catalog never change published
flows. GPT 6.1 Sol is `gpt-6.1-sol`, with effort `max` stored and transmitted
separately. Native inference always uses an isolated temporary directory; Codex
tools have a deny-by-default filesystem profile and no network, and Claude's
tools, external MCP configuration and session persistence are disabled.

Native clients can omit a working model from their model list. The UI preserves
registry entries and successful probes separately: an unlisted Sol model may
still show verified `max` access. Refreshing discovery does not erase that
evidence. Claude's API namespace and dotted CLI aliases share one catalog row,
while access remains scoped to the active credential version.

Connection cards distinguish authorization, a successful probe and activation.
**Test model** tests without switching credentials; **Test and activate** tests
a candidate and activates it only on success. Results stay beside the account;
the full sequence is available through **View trace**. Login links and device
codes disappear from the card after authorization completes.

Each session card shows the provider's reported limit windows, remaining
percentage, reset time and observation time. MIRA tracks its own input and
output tokens over the last seven days. A missing measurement appears as
**Not reported**. Match the short session ID on the card with an attempt in
**Run history** to see which account handled it.

The flow context budget includes the complete request and reserved output, not
just the diff chunk. Native Claude Fable 5.1 and Opus 4.7+ support 1M context;
Sol 6.1 defaults to 500K in Codex ([Claude context documentation](https://code.claude.com/docs/en/model-config#extended-context), [Sol specifications](https://developers.openai.com/api/docs/models/gpt-6.1-sol)). Use a supported capacity on published nodes
instead of inheriting Mira's 120K diff-chunk budget. Skipped steps record their
estimated input, reserved output and effective limit, without storing prompts.

## Flows and diagnostics

The React Flow editor accepts one connected linear chain with no branches or
cycles. Node count is not capped. Publish creates an immutable version; current
jobs retain their snapshot. Scenario assignments are independent. In ordered
mode, every new request starts at the first node. Context or capability incompatibilities are
recorded as skipped without modifying the request. Node retries own the retry
policy; managed adapters do not change models or silently remove reasoning.
Model-specific limits apply to that model. A reported account-wide limit
applies across models and logins that share the provider account.
When the provider supplies no reset time, the initial quota cooldown is 30
seconds; it is a retry time, not a claimed provider quota reset.

Simulation forces quota/auth/timeout/invalid failures without changing real
credential health. Real diagnostics consume provider usage. They are cancellable
and persist their steps. Advisory jobs link the same production trace by job ID.
The deterministic OCR, OSV and secrets-scanning paths are unaffected.

Adaptive mode selects from the published nodes. Security, fix verification and
sensitive or large review batches prefer nodes marked **Deep review**. Other
requests prefer **Routine** nodes. Within a profile, the published order sets
preference. The router tries eligible free routes across models before waiting
in a fair queue. A reported quota of 5% or less is reserved until reset or a
fresh observation. When refresh data omits quota, MIRA preserves known active
limits and leaves unreported capacity unknown. Sessions near expiry are skipped.
Renewing a skipped Claude login requires its authorized native sign-in path.
Choose the review stage when testing a flow. For rollback, assign the previous
flow IDs to the affected stages.

## Durable GitHub review queue

The Inlaze deployment holds automatic reviews while a PR is a draft. When it is
ready, it becomes eligible immediately. After a push to an open PR, the latest
SHA becomes eligible after 90 seconds without a newer push. Replayed deliveries
do not reset the timer. Explicit review commands remain available.

The deployment setting `review.queue_workers` accepts 1, 2 or 4. With four
workers, workers 1–3 claim only current versions. Worker 4 claims the oldest
eligible historical version first and can take a current PR when history is
empty. A version that becomes historical during admission returns to the queue
before inference, retaining its exact base and head. A push during analysis
does not interrupt an in-flight call. The original publication guards still
apply. One- and two-worker deployments keep their existing turn policy.

In ordered mode, workers share the published model order. For a pooled model, MIRA selects a
ready account using its reported quota and current demand. A busy account can
yield to another account on the same model. If all eligible accounts are busy,
the request waits. With Astra followed by Sol, the router tries eligible Astra
accounts before advancing to Sol. A session-specific diagnostic uses the
selected session.

Codex subscription accounts can participate across enabled connections with
the same provider, endpoint and region. For shared Claude reviews, configure
organization API keys on connections referenced by the flow. A subscription
route keeps its billing mode. Additional personal Claude logins do not add
capacity to the shared service. [Anthropic credential guidance](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use)

`review.codex_parallel_requests` is deployment-only and defaults to 1. Setting it
to 2 or 4 gives the scheduler that many numbered slots per eligible Codex account.
When reviews and verifications are both waiting, the next available slot goes to
the less represented group. Either group can use all slots when running alone.
Multiple logins identified as the same account share that capacity and quota.
Each isolated CLI receives a private access snapshot without a
usable refresh token. Shared readers cannot persist auth. The credential lock
remains exclusive for unknown or imminent expiration, authentication retry,
catalog refresh and administrative changes. Each attempt records its slot,
mode, wait and inference time. Advisory Jobs shows the shared slots used by
each model. Set the value back to 1 to serialize inference again.

Advisory Jobs keeps one expandable card per SHA. The latest attempt shows its
worker, active stages, model and provider, time, and input and output tokens
reported by the client. Each model attempt reports connection wait separately
from inference. The node timeout caps each phase independently, including any
credential renewal, so time in the session queue does not shorten inference.
Parallel stages can overlap. Per-model totals sum attempts, while the stage
duration measures elapsed time. The GitHub audit comment tracks the
same SHA and is updated in place as stages change.

The trace writer combines repeated updates and asynchronously persists small
batches. Read the queue status and individual traces together when evaluating
capacity. Count distinct active connections, jobs completed by each worker,
and revisions superseded before their first claim. Compare queue wait and total
latency only across comparable jobs and observation windows.

## Phased migration

1. Deploy the module; the existing provider configuration remains active.
2. In AI settings, choose **Import current configuration**. This stages existing secrets
   and creates visible migrated flows and the Fable → alternate Claude → Codex
   Sol/max template. It does not activate imported credentials. Connect new
   sessions owned exclusively by MIRA, rather than copying a workstation session.
3. Select models, test each model/effort, activate valid credentials, and assign
   every scenario. Test the published chains with simulated and real failures.
4. Back up the key and database, then choose **Activate MIRA configuration**.
   Activation requires checked model/effort access and at least one available model per flow. A checked quota-limited primary may remain first while another verified node serves the request.
   A protected volume latch prevents reactivating old configuration on a database
   error or incomplete restore. This cutover is intentionally one-way in the UI.
5. Verify a current production job and deployed commit. Remove AI keys/tokens
   from Railway and obsolete plaintext auth files. Do not remove GitHub,
   webhook, database or unrelated AWS credentials. The managed broker does not
   read provider credentials from the environment even before physical cleanup.

## Key recovery and backup

For PostgreSQL the master key is `/data/mira/ai-private/vault.key`. Mount `/data`
on durable storage. SQLite stores `ai-private/vault.key` next to its database.
The directory is 0700 and key file 0600. No environment key is accepted. If
encrypted credentials exist and the key is missing, MIRA fails closed and never
generates a replacement. No web endpoint exports the key.

Take a database backup and an offline key backup before cutover and after key
recovery. The administrator runs `scripts/ai-vault-backup.py SOURCE DESTINATION`
inside a trusted operator session; the destination's existing parent directory
must be 0700 and the destination must not exist. Keep this backup in a separate
restricted backup location, outside the application/model filesystem.

To recover, stop workers, restore the database and its original 32-byte key to
the paths above, restore the `managed` latch for a managed installation, set the
directory/file modes and start MIRA. Test a connection and flow before releasing
jobs. Losing the original key requires reconnecting/reimporting credentials;
existing ciphertext cannot be recovered with a newly generated key.

## Validation

Local development runs only newly added/modified named cases from
`tests/test_ai_vault_flows.py`. CI runs the broad regression suite plus the
PostgreSQL persistence and locking case on a PostgreSQL 16 service. Check the
exact PR head SHA before merging. A green build is not evidence that live
credentials have been authorized, or that DB mode has been activated.
