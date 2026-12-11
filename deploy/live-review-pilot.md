# V1 and V3 review pilot

Set a new `MIRA_LIVE_TRIAL_ID`, the explicit candidate `MIRA_LIVE_TRIAL_CANDIDATE=v3` and the authorized repositories in `MIRA_LIVE_TRIAL_REPOS`. The policy in `deploy/inlaze-advisory.yaml` retains exact revision coverage. Workers 1 through 3 claim current revisions. Worker 4 prefers historical revisions and can take another current revision when no historical work is ready. All use the same managed AI flow. Compare each variant within a deployment to account for capacity changes.

The first start sets the 48-hour enrollment window. Restarts preserve its start, end and assignments. Each new eligible PR receives a single variant. Allocation balances overall totals first, then each repository. An odd number of PRs gives one group one extra PR. Enrollment stops when the window closes. Enrolled PRs keep their variant for subsequent pushes. Only events received within the window enter the comparison.

## Read the results

Open the pilot comparison in **PR reviews**. Administrators can query `/api/review-trial` or supply a previous identifier with `?trial_id=`. The details include the repository, PR, base, head SHA, worker, deployment, attempt, wait, conclusion and usage.

- Technical latency runs from receipt to the first verified check for the same base and head. A complete report requires confirmed delivery. Partial reports, private historical reviews and revisions without a check have separate counts.
- Observed usage includes attributable review attempts, narratives and thread evaluations. The main median uses verified revisions with complete measurements. The report identifies incomplete measurements and excludes global indexing costs without a SHA.
- Each finding counts once, using its original comment, repository, PR and original SHA. Ambiguous bases are recorded separately. The comparison prioritizes approved assessments, then conclusive assessments. Rejected assessments are excluded from the percentage. Fix verification is tracked independently.
- Provisional precision is correct findings divided by correct plus incorrect findings among evaluable threads. Approved precision requires a recorded human decision. Unanswered threads and inconclusive cases cannot establish correctness. Measuring missed defects requires independent ground truth.
- Before promotion, also compare change size, P90 latency, cancellations and verified coverage. Promotion requires a separate decision.

To stop enrollment early, remove the trial identifier from the environment and retain the stored data. To retain the policies of previously enrolled PRs, allow the window to finish. An existing identifier rejects candidate or repository changes.

## Production V4

The Inlaze deployment selects `review.exact_review_strategy: v4` for newly queued GitHub revisions. Each job stores its strategy with the immutable base and head. A recorded pilot assignment takes precedence on retry. Additional pushes to an enrolled PR follow its recorded arm while the pilot identifier is configured. Previously admitted jobs keep their original checkpoints. To select the baseline for future admissions, set the deployment policy to `v1`.

Advisory Jobs shows the assigned version on the PR card. Open the coverage manifest to see the strategy revision, reviewed and excluded files, recovered batches and source evidence. Production V4 uses `v4-hybrid-1`. Earlier V3 pilot runs can carry an internal revision named `v4`.
