// Shared API response/request types. Re-exported from `lib/api.ts`, so
// `import { RepoListItem } from "@/lib/api"` continues to work.

export interface RepoListItem {
  owner: string
  repo: string
  platform: string
  status: string
  index_mode: string
  file_count: number
  file_count_estimate: number
  installation_id: number
  error: string
  last_indexed: string | null
}

export type FindingQueueStatus = "queued" | "running" | "confirmed" | "rejected" | "inconclusive"

export interface FindingQueue {
  counts: Record<FindingQueueStatus, number>
  technical_blocks?: number
  retrying: number
  generation: number
  published_generation: number
  publication_error?: string
  has_github_target?: boolean
  threads_pending?: number
}

export interface ReviewJobModel {
  finding_queue?: FindingQueue | null
  id: number
  platform: string
  owner: string
  repo: string
  pr_number: number
  head_sha: string
  base_sha?: string
  historical?: boolean
  trial_arm?: "v1" | "v2" | "v3" | null
  review_strategy?: string
  pr_url: string
  pr_title: string
  status:
    | "pending"
    | "running"
    | "completed"
    | "failed"
    | "superseded"
    | "cancelling"
    | "cancelled"
  attempts: number
  error: string
  provider_used: string
  fallback_used: boolean
  models_attempted: string
  audit_duration_ms: number
  input_tokens: number
  output_tokens: number
  ocr_status: string
  ocr_version: string
  ocr_duration_ms: number
  ocr_error: string
  next_attempt_at: number
  created_at: number
  updated_at: number
  audit_summary?: ReviewAuditSummary | null
  report_delivery?: {
    status: "pending" | "running" | "retrying" | "completed" | "partial" | "failed" | "cancelled"
    attempts: number
    technical_duration_ms: number | null
    duration_ms: number | null
    summary_status: string | null
    diagram_status: string | null
    publication?: "github" | "dashboard" | "failed" | "cancelled" | null
    flows: { id: string; status: string }[]
    history: {
      attempt: number
      duration_ms: number
      outcome: string | null
      models: string[]
      input_tokens: number | null
      output_tokens: number | null
      tokens_partial: boolean
      flows_requested?: string[]
      flows_missing?: string[]
    }[]
    next_attempt_at: number | null
  } | null
  audit_totals?: {
    duration_ms: number | null
    input_tokens: number | null
    output_tokens: number | null
    tokens_partial: boolean
  } | null
}

export interface SymbolModel {
  name: string
  kind: string
  signature: string
}

export interface FileModel {
  path: string
  language: string
  summary: string
  symbols: SymbolModel[]
  imports: string[]
  loc?: number
}

export interface RepoDetail {
  owner: string
  repo: string
  file_count: number
  files: FileModel[]
  symbols_count: number
  imports_count: number
  external_refs_count: number
  lines_count: number
  last_indexed: string | null
}

export interface ImportEdge {
  source: string
  target: string
}

export interface DependentEdge {
  path: string
  dependent_path: string
}

export interface DependencyGraph {
  imports: ImportEdge[]
  dependents: DependentEdge[]
}

export interface ExternalRefModel {
  file_path: string
  kind: string
  target: string
  description: string
}

export interface PackageModel {
  name: string
  kind: string
  version: string
  file_path: string
  is_dev: boolean
}

export interface PackageSearchHit {
  owner: string
  repo: string
  name: string
  kind: string
  version: string
  file_path: string
  is_dev: boolean
}

export interface VulnerabilityModel {
  package_name: string
  ecosystem: string
  package_version: string
  cve_id: string
  summary: string
  severity: "critical" | "high" | "moderate" | "low" | "unknown"
  advisory_url: string
  fixed_in: string
  last_seen_at: number
}

export interface OrgVulnerabilityModel extends VulnerabilityModel {
  owner: string
  repo: string
}

export interface VulnerabilitySummary {
  total: number
  critical: number
  high: number
  moderate: number
  low: number
  unknown: number
}

export interface ThreadLearningEvidence {
  surface?: "issue_comment"
  context_status?: string
  context_sources?: { path: string; line: number; sha: string; kind: string }[]
  verdict?: "correct" | "incorrect" | "inconclusive"
  reason?: string
  sha?: string
  reply_sha?: string
  review_id?: number
  review_sha?: string
  reviewed_at?: number
  path?: string
  anchor_line?: number
  lines?: number[]
  actor?: string
  pr?: number
  finding_comment_id?: number
  finding_url?: string
  reply_url?: string
  model_attempts?: string[]
  model?: string
  provider?: string
  usage?: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number }
  duration_ms?: number
  evaluator_revision?: string
  target_rule_id?: number
  target_rule_text?: string
  fix_status?: "fixed" | "still_present" | "not_applicable" | "inconclusive"
  fix_reason?: string
  fix_sha?: string
  fix_lines?: number[]
  recovered_assessment_id?: number
}

export interface ThreadFeedbackJob {
  surface?: "issue_comment"
  owner: string
  repo: string
  pr_number: number
  finding_comment_id: number
  reply_comment_id: number
  status: "pending" | "running" | "failed" | "completed"
  attempts: number
  last_error: string
  next_attempt_at: number
  updated_at: number
}

export interface LearnedRuleModel {
  id: number
  rule_text: string
  source_signal: string
  category: string
  path_pattern: string
  sample_count: number
  active: boolean
  status: "pending" | "approved" | "rejected"
  created_by: string
  updated_at: number
  evidence?: ThreadLearningEvidence
  decided_by?: string
}

export interface OrgLearnedRuleModel extends LearnedRuleModel {
  owner: string
  repo: string
}

export interface RepoEdgeModel {
  source_repo: string
  target_repo: string
  kind: string
  ref_count: number
}

export interface RepoGroupModel {
  name: string
  repos: string[]
  confidence: number
  evidence: string[]
}

export interface RelationshipsResponse {
  edges: RepoEdgeModel[]
  groups: RepoGroupModel[]
}

export interface RelatedRepoModel {
  repo: string
  relationship_type: string
  edge_count: number
}

export interface ReviewEventModel {
  id: number
  pr_number: number
  pr_title: string
  pr_url: string
  comments_posted: number
  blockers: number
  warnings: number
  suggestions: number
  files_reviewed: number
  lines_changed: number
  tokens_used: number
  duration_ms: number
  categories: string
  created_at: number
  base_sha: string
  head_sha: string
  previous_head_sha: string
}

export interface ActivityEventModel extends ReviewEventModel {
  owner: string
  repo: string
  author_username: string
  author_avatar_url: string
}

export interface ActivityResponse {
  events: ActivityEventModel[]
  repos: string[]
}

export interface ReviewCommentModel {
  id: number
  review_id: number
  path: string
  line: number
  severity: string
  category: string
  title: string
  body: string
  github_comment_id: number
  created_at: number
}

export interface PRReplyModel {
  id: number
  author: string
  author_avatar_url: string
  body: string
  comment_path: string
  comment_line: number
  in_reply_to_id: number
  created_at: number
}

export interface ActivityReviewModel extends ReviewEventModel {
  reviewed_paths: string[]
  comments: ReviewCommentModel[]
}

export interface ActivityDetailModel {
  owner: string
  repo: string
  pr_number: number
  pr_title: string
  pr_url: string
  author_username: string
  author_avatar_url: string
  reviews: ActivityReviewModel[]
  replies: PRReplyModel[]
}

export interface ReviewStatsModel {
  total_reviews: number
  total_comments: number
  total_blockers: number
  total_warnings: number
  total_suggestions: number
  total_files_reviewed: number
  total_lines_changed: number
  total_tokens: number
  avg_duration_ms: number
  categories: Record<string, number>
  avg_comments_per_pr: number
}

export interface OrgStatsModel {
  total_repos: number
  total_files: number
  total_edges: number
  total_groups: number
  review_stats: ReviewStatsModel
}

export interface ReviewContextModel {
  id: number
  title: string
  content: string
  created_at: number
  updated_at: number
}

export interface OverrideModel {
  source_repo: string
  target_repo: string
  status: string
  created_at: number
}

export interface CustomEdgeModel {
  id: number
  source_repo: string
  target_repo: string
  reason: string
  created_at: number
}

export interface RuleModel {
  id: number
  title: string
  content: string
  enabled: boolean
  created_at: number
  updated_at: number
}

// ── Contributors ──

export interface ContributorListItem {
  id: number
  provider: string
  login: string
  display_name: string
  avatar_url: string
  is_bot: boolean
  prs_opened: number
  prs_merged: number
  commits: number
  reviews: number
  additions: number
  deletions: number
  last_active: number | null
  repos_touched: number
}

export interface HeatmapDay {
  day: string
  total: number
  commits: number
  prs_opened: number
  prs_merged: number
  reviews: number
}

export interface ContributorRepoBreakdown {
  owner: string
  repo: string
  commits: number
  prs_opened: number
  prs_merged: number
  reviews: number
}

export interface ReviewQuality {
  reviews: number
  blockers: number
  warnings: number
  suggestions: number
  feedback_accepted: number
  feedback_rejected: number
  accept_rate: number
}

export interface ContributorDetail {
  contributor: ContributorListItem
  heatmap: HeatmapDay[]
  repos: ContributorRepoBreakdown[]
  quality: ReviewQuality
}

export interface ContributionWindow {
  commits: number
  prs_opened: number
  prs_merged: number
  reviews: number
  additions: number
  contributors: number
}

export interface ContributorSummary {
  days: number
  current: ContributionWindow
  previous: ContributionWindow
}

export type ContributorSort =
  "commits" | "prs" | "reviews" | "recent" | "additions"
export type StatsPeriod = "day" | "week" | "month"

// ── Review insights ──

export interface ThroughputWindow {
  time_to_first_review_secs: number | null
  time_to_first_review_count: number
  time_to_merge_secs: number | null
  time_to_merge_count: number
}

export interface HealthComponent {
  key: string
  label: string
  score: number // 0–1
  detail: string
}

export interface ReviewSummary {
  days: number
  open_prs: number
  stale_prs: number
  awaiting_review: number
  merged: number
  approved_merged: number
  approvals: number
  rubber_stamps: number
  health_score: number | null
  health: HealthComponent[]
  current: ThroughputWindow
  previous: ThroughputWindow
}

export interface ReviewerStat {
  reviewer: string
  avatar_url: string
  pending: number
  reviews: number
  median_response_secs: number | null
  approvals: number
  rubber_stamps: number
  rubber_stamp_rate: number
}

export interface OpenPrReviewer {
  reviewer: string
  state: string
  requested: boolean
  responded: boolean
}

export interface OpenPr {
  owner: string
  repo: string
  number: number
  author: string
  title: string
  url: string
  draft: boolean
  created_at: number
  updated_at: number
  age_secs: number
  idle_secs: number
  reviewed: boolean
  stale: boolean
  status: string
  waiting_on: string[]
  reviewers: OpenPrReviewer[]
}

export interface ReviewAuditResult {
  conclusion: string
  strategy_revision?: string | null
  review_version?: string | null
  files_reviewed: number | null
  files_total: number | null
  findings_count: number | null
  report_url: string | null
  report_kind: "walkthrough" | "check" | null
  coverage_manifest_id?: string | null
  technical_duration_ms?: number | null
  related_pending?: number
}

export interface ReviewAuditSummary {
  attempt: number
  worker: number | null
  status: string
  created_at: number
  updated_at: number
  has_stage_failures: boolean
  active_stages: { id: string; phases: string[] }[]
  models: { provider: string; model: string; active_attempts: number }[]
  result: ReviewAuditResult | null
}

export interface ReviewAuditTrace {
  attempt: number
  worker: number | null
  created_at: number
  updated_at: number
  finished_at: number | null
  status: string
  stages: ReviewAuditStage[]
  result?: ReviewAuditResult | null
}

export interface ReviewAuditStage {
  id: string
  label: string
  status: "pending" | "running" | "completed" | "failed" | "cancelled" | "skipped"
  duration_ms: number | null
  started_at: number | null
  finished_at: number | null
  phases: string[]
  errors?: string[]
  issues?: {
    provider: string
    model: string
    cause: string
    label: string
    result: "failed" | "skipped"
    count: number
  }[]
  models: {
    provider: string
    model: string
    calls: number
    active_attempts?: number
    duration_ms: number
    session_wait_ms?: number
    session_slots?: number[]
    inference_ms?: number
    input_tokens: number
    output_tokens: number
    usage_reported: boolean
    calls_with_usage: number
  }[]
}
