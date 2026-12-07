import { fetchJson, postJson } from "./http"
import type { ReviewAuditTrace, ReviewJobModel } from "./types"

export interface InternalTestRun {
  id: string
  number: string
  head_sha: string
  base_sha: string
  suite: string
  status: string
  phase: string
  duration_seconds: number | null
  tested_revision: string
  logs_url: string
}

interface TrialMetric {
  measured: number
  median: number | null
  p90: number | null
}

interface TrialScore {
  correct: number
  incorrect: number
  inconclusive: number
  decided: number
  precision: number | null
  prs: number
  precision_per_pr: number | null
  fixed: number
}

interface LiveArm {
  strategy_metrics?: Record<string, {
    versions: number
    technical_ms: TrialMetric
    tokens: TrialMetric
    quality: { provisional: TrialScore, approved: TrialScore }
  }>
  assigned_prs: number
  versions: number
  states: Record<string, number>
  time_to_verified_check_ms: TrialMetric
  total_tokens_per_version: TrialMetric
  verified_tokens_per_version: TrialMetric
  time_to_report_ms: TrialMetric
  outcomes: Record<string, number>
  reports: Record<string, number>
  tokens_observed: number
  tokens_partial: number
  recovered_batches: number
  quality: { threads: number, pending: number, rejected_assessments: number, provisional: TrialScore, approved: TrialScore }
}

export const reviewJobsApi = {
  liveReviewTrial: () => fetchJson<{
    trial: string | null, enrollment_open: boolean, starts_at: number, ends_at: number,
    arms: Record<string, LiveArm>, ambiguous_feedback_threads: number,
  }>("/api/review-trial?summary_only=true"),
  queueManualReview: (url: string, reaudit: boolean) =>
    postJson<{ url: string, head_sha: string }>("/api/review-jobs/manual", { url, reaudit }),
  listTestRuns: () =>
    fetchJson<{ enabled: boolean, runs: InternalTestRun[] }>("/api/test-runs"),
  startTestRun: (url: string, request_id: string, suite: string) =>
    postJson<InternalTestRun>("/api/test-runs", { url, request_id, suite }),
  reviewJobTrace: (jobId: number) =>
    fetchJson<ReviewAuditTrace | null>(`/api/review-jobs/${encodeURIComponent(jobId)}/trace`),
  listReviewJobs: (limit = 200) =>
    fetchJson<ReviewJobModel[]>(
      `/api/review-jobs?limit=${encodeURIComponent(limit)}&prioritize_active=true`
    ),
  retryReviewJob: (jobId: number) =>
    postJson<ReviewJobModel>(
      `/api/review-jobs/${encodeURIComponent(jobId)}/retry`,
      {}
    ),
  cancelReviewJob: (jobId: number) =>
    postJson<ReviewJobModel>(
      `/api/review-jobs/${encodeURIComponent(jobId)}/cancel`,
      {}
    ),
  resumeReviewJob: (jobId: number) =>
    postJson<ReviewJobModel>(
      `/api/review-jobs/${encodeURIComponent(jobId)}/resume`,
      {}
    ),
}
