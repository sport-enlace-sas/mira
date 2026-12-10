# Gannar internal tests

Paste the GitHub URL under **PR reviews**. **Audit** queues the current commit of an open PR. **Re-audit** requests a full review of that commit and preserves its existing GitHub report. The queue prevents a second worker from claiming the same commit while a review is active.

Choose **Run tests** under **Gannar internal tests**. The optional suite field accepts a Gannar quality-plan ID. Leave it empty to run the full plan and its aggregator. An authorized user can also comment `@inlaze-advisory-reviewer tests` on the PR. Opening or updating a PR triggers only the normal review.

A dedicated AWS CodeBuild project receives a bundle of the exact base and head commits, creates a test merge and runs the repository's `plan-quality-jobs.mjs`, `run-quality-job.mjs` and `quality-gate.mjs`. MIRA shows the base, head, tested revision, duration and logs. Internal results provide validation evidence. Required GitHub checks and deployments have separate workflows. GitHub supplies the URL, PR metadata and Git objects. A comment command also needs webhook delivery. The dashboard can run tests during an Actions or webhook outage while GitHub's API and Git service are available.

The `gannar-pr-tests-stack.yaml` stack creates the project, a private bucket with snapshot expiration, logs, a scoped execution role and a Railway service user. Set the `BuildSpec` parameter to `gannar-pr-tests.yml`. Configure `MIRA_CI_CODEBUILD_PROJECT`, `MIRA_CI_SOURCE_BUCKET` and `MIRA_CI_AWS_REGION` with the stack outputs. In Railway, configure `MIRA_CI_AWS_ACCESS_KEY_ID` and `MIRA_CI_AWS_SECRET_ACCESS_KEY` with the scoped service user credentials. The test project receives the bundle and PR metadata. Its role can access only the repository snapshots and its own logs.
