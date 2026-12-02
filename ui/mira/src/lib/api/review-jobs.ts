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

export const reviewJobsApi = {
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
