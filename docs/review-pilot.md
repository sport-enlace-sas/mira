# Auditor A/B pilot

The private cohort contains 30 reviews: 15 from Gannar and 15 across six Commizzion repositories. Each case pins the base, head, and relevant consumers. The Gannar #1326 control retains two behavioral defects and three gaps in test coverage supported by human replies. The bot threads on Commizzion #174 are references awaiting adjudication.

## Prepare the inputs

Use Python with MIRA’s dependencies, Git, and an authenticated `gh` session.

```sh
python scripts/run_review_pilot.py freeze --mirrors /tmp/mira-mirrors --fetch
python scripts/bundle_review_pilot.py --mirrors /tmp/mira-mirrors --output /tmp/mira-pilot.tar.gz
```

The private bundle contains `cohort.json` with the verified merge bases and `mirrors/` with the objects for the pinned SHAs. The exporter compares all 30 diffs and their file inventories against the original mirrors. It packages trees, changed objects, and context files from the selected SHAs. The exported repositories are bare and contain no remotes or credentials.

OCR needs Git to find the merge base. New bundles include the commits between the merge base and each head. For an older bundle, prepare an `--ocr-ancestry-only` supplement from the original mirrors and extract it into the input directory. This preserves the shallow boundaries and frozen content without fetching additional files.

Transfer the bundle and its `.sha256` file through an authorized private channel. In the container, use a dedicated directory and verify the checksum before extracting the bundle.

```sh
umask 077
install -d -m 700 /tmp/mira-pilot
sha256sum -c mira-pilot.tar.gz.sha256
tar --extract --gzip --file=mira-pilot.tar.gz --directory=/tmp/mira-pilot
```

## Run or resume the pilot

Use the same bundle, OCR binary, configuration, and AI flow for both variants. Keep each variant’s code in a separate directory. The coordinator runs each pair sequentially. The baseline runs first in 15 cases and the candidate runs first in the other 15. Resuming preserves that order.

```sh
PILOT=/tmp/mira-pilot
RUNNER=/tmp/mira-pilot-code/scripts/run_review_pilot.py
python "$RUNNER" --cohort "$PILOT/cohort.json" paired \
  --mirrors "$PILOT/mirrors" --config /app/deploy/inlaze-advisory.yaml \
  --output "$PILOT/results" --environment-label railway-mira-pilot \
  --baseline-src /tmp/mira-baseline/src --baseline-revision "$BASELINE_SHA" \
  --candidate-src /tmp/mira-candidate/src --candidate-revision "$CANDIDATE_SHA" \
  --shared-broker
```

Add `--plan-only` to inspect the order without connecting the session, or `--pr 1326 --pr 174` to run the controls. Repeat the command without the PR filter to finish the cohort. The runner writes each result atomically and skips existing results on subsequent runs. Use `--retry-incomplete` to retry a failed run with the same revision and configuration.

Preflight checks each variant’s setup without running inference. It reports the code path, configuration fingerprint, vault access, effective model order, and queue status.

```sh
PYTHONPATH=/tmp/mira-baseline/src python "$RUNNER" --cohort "$PILOT/cohort.json" preflight \
  --config /app/deploy/inlaze-advisory.yaml --shared-broker
```

Change `PYTHONPATH` to check the candidate. Its output must show `adaptive_audit_supported: true`. Use `replay` with `--version baseline|candidate` and `--app-revision SHA` to run one arm directly.

`ocr-preview` runs preparation, preview, and the organization’s rule plan without inference. Run the same query with each `PYTHONPATH` to check the plan versions and fingerprints before starting the pilot.

```sh
PYTHONPATH=/tmp/mira-baseline/src python "$RUNNER" --cohort "$PILOT/cohort.json" ocr-preview \
  --config /app/deploy/inlaze-advisory.yaml --mirrors "$PILOT/mirrors" --pr 1326
```

The pilot profile includes fingerprints for the binary, rules, and checkout contract. When adding OCR to an existing diagnostic, use a separate results directory and a new environment label. Scoring requires the effective OCR plan to match across both arms.

`--shared-broker` runs on the Railway service that hosts the existing managed vault. If a job is ready to start, the pilot yields one polling interval before acquiring the native PostgreSQL lock. The model timeout governs lock acquisition. Reviews can continue while capacity is available, even when other jobs are preparing their inputs. Preflight lists deferred jobs. A confirmed quota block suspends the pilot with exit code 75 and records the reason in `suspensions/`. A retry time appears only when the provider or broker records one. Rerunning the same command reuses completed technical work and resumes the pending narrative report.

The pilot stores jobs, indexes, results, simulated comments, and telemetry in private files outside the production queue. Use `--managed-state /ruta/sesion-aislada.sqlite` when a managed test store is available. The comparison includes the security review and excludes volatile OSV data and open PR detection.

Each variant keeps its attempts in `attempts/`, keyed by MIRA revision, profile, and PR SHA. Time to the technical check runs from the first intake to the first actual check. The report also shows end-to-end duration, active time, pauses between attempts, and time yielded to production. Total tokens include every attempt, including narratives and suspensions. A model call without verifiable usage prevents the pilot from passing. When timestamps exist, queue history uses intake and first-attempt start times for the same SHA. For control #174, both arms must account for the three consumer repositories at their pinned SHAs. The candidate must identify at least one actual use in each.

## Blind adjudication

```sh
python "$RUNNER" --cohort "$PILOT/cohort.json" blind --output "$PILOT/results"
python "$RUNNER" --cohort "$PILOT/cohort.json" score --output "$PILOT/results" \
  --adjudication "$PILOT/adjudicated.json"
```

Give the evaluator `blind-review.md` with the numbered observations, `blind-context.private.json` with references for each case, and `adjudication.template.json` to record verdicts. The operator keeps `blind-key.private.json` until the evaluator finishes. The key maps each review’s random ID to its variant.

The evaluator copies `adjudication.template.json` to `adjudicated.json`, independently confirms findings in the diff with supporting evidence, and classifies each observation by root cause. An unmatched observation records `addresses_finding: null` and a reason. Duplicates refer to the earlier index. Findings confirmed by review threads retain their `human_reply_ids`. The evaluator records their ID and marks the review complete when they finish the case. A case may have zero findings after explicit adjudication.

`score.json` records medians and p90 values, file-inventory coverage, quality by root cause, and publication criteria. Passing requires all 30 pairs to be comparable, at least a 30% reduction in both median technical time and total tokens, coverage of every eligible file, detection of all confirmed severe findings, and precision and recall at least as high as the baseline. The operator controls publication and activation.

## Roll back after activation

The `MIRA_ADAPTIVE_AUDIT` deployment option starts disabled. When the queue admits the first adaptive revision, it begins identifying reviews by repository, PR, base, and head. To pause the pilot after that point, use this compatible version with the option disabled and retain the historical rows. Before redeploying a binary that predates the migration, reconcile the uniqueness key that binary uses to enqueue reviews.

## Pilot with incoming PRs

The deployment reads `MIRA_LIVE_TRIAL_ID` and the explicit, comma-separated `MIRA_LIVE_TRIAL_REPOS` list. Production keeps `MIRA_ADAPTIVE_AUDIT=false` as its general policy. The first healthy instance with that trial ID records enrollment opening and closing 48 hours later in the shared database. Restarting with the same ID preserves the deadline. PRs reviewed before enrollment opened keep their original policy.

Each new eligible PR is assigned under a transactional lock. The two groups’ PR counts differ by at most one. When the counts are tied, assignment balances the repository. A second tie is broken at random. Every push and retry on that PR uses the same variant. Both workers can serve either variant. V1 runs the classic flow and V2 runs the adaptive flow in the same image. The frozen pilot also compares the two exact code revisions.

Enrollment closes to new PRs at the deadline. Enrolled PRs keep their assigned variant. The **PR reviews** page shows the arm on each card and has an expandable **Pilot comparison · time, tokens, and accuracy** section. The administrative export at `/api/review-trial?trial_id=<id>` includes the PRs and SHAs enrolled during the window, failures and cancellations, wait times, worker, deployment revision, and token counts including reports. It identifies results without measurements. Adoption thresholds and human adjudication follow the frozen-cohort protocol.
