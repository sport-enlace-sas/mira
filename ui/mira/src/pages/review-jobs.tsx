import {
  AlertCircle, ArrowDownLeft, ArrowUpRight, ChevronDown, ChevronLeft, ChevronRight,
  Clock3, Code2, ExternalLink, FileCheck2, ListChecks, LoaderCircle,
  Play, RefreshCw, RotateCcw, Search, Square, X,
} from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { FindingVerificationProgress } from "@/components/finding-verification-progress"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { Input } from "@/components/ui/input"
import { api, type ReviewJobModel } from "@/lib/api"
import { useAuth } from "@/lib/auth"
import { useAsync, useDocumentTitle } from "@/lib/hooks"
import { cn } from "@/lib/utils"

import { formatDateTime, formatDuration, relativeTime, STAGE_NAME, TOKEN_FORMATTER } from "./advisory-format"
import { AdvisoryJobTrace } from "./advisory-job-trace"
import { ReviewContingency } from "./review-contingency"
import { currentSummary, isCurrent, reviewList } from "./review-jobs-list"
import { reportFlowLabel, reportFlowStatus } from "./review-report"

type JobStatus = ReviewJobModel["status"]
type JobAction = "cancel" | "resume" | "retry"
type Filter = "all" | "active" | "issues" | "history" | Exclude<JobStatus, "superseded">

const JOB_LIMIT = 200
const PAGE_SIZE = 12

const STATUS: Record<JobStatus, { label: string; color: string }> = {
  pending: { label: "Queued", color: "border-amber-500/30 bg-amber-500/10 text-amber-800 dark:text-amber-200" },
  running: { label: "Running", color: "border-sky-500/30 bg-sky-500/10 text-sky-800 dark:text-sky-200" },
  completed: { label: "Completed", color: "border-emerald-500/30 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200" },
  failed: { label: "Failed", color: "border-destructive/30 bg-destructive/10 text-destructive" },
  superseded: { label: "SHA superseded", color: "border-border bg-muted text-muted-foreground" },
  cancelling: { label: "Canceling", color: "border-amber-500/30 bg-amber-500/10 text-amber-800 dark:text-amber-200" },
  cancelled: { label: "Canceled", color: "border-border bg-muted text-muted-foreground" },
}

const CONCLUSION: Record<string, string> = {
  success: "Review complete",
  findings: "Findings reported",
  incomplete: "Partial review",
  neutral: "Neutral result",
  review_failed: "Review failed",
  failure: "Review failed",
  cancelled: "Review canceled",
  skipped: "Review skipped",
}

const REPORT_STATUS: Record<string, string> = {
  pending: "Queued",
  running: "Generating",
  retrying: "Retry scheduled",
  completed: "Published",
  partial: "Partially published",
  failed: "Failed",
  cancelled: "Canceled",
  disabled: "Disabled",
}

const REPORT_OUTCOME: Record<string, string> = {
  delivered: "Published",
  superseded: "Revision replaced",
  saved_to_dashboard: "Saved to Advisory Jobs",
  cancelled: "Canceled",
  missing_summary: "Response has no summary",
  missing_or_invalid_diagram: "Diagram missing or invalid",
  missing_flow_diagrams: "Missing flow diagrams",
  audit_comment_mismatch: "The comment no longer matches the SHA",
  TimeoutError: "Request timed out",
  ProviderError: "GitHub rejected the update",
}

const CANCELLATION_REASON: Record<string, string> = {
  cancelled_by_user: "Canceled manually",
  revision_replaced: "Replaced by a newer revision",
  pr_merged: "PR merged",
  pr_closed: "PR closed",
  pr_draft: "PR converted to draft",
  pr_reopen_requested: "Waiting for the previous attempt to finish canceling",
  "worker restarted": "Job recovered after worker restart",
  "review already running": "Another audit of this PR was already running",
  coverage_retry_pending: "Incomplete coverage will resume when an AI account is available",
  pr_merged_paused: "Paused after merge. Saved coverage and findings are retained.",
  coverage_waiting_capacity: "Waiting for an eligible AI account. Saved coverage will resume automatically.",
  coverage_incomplete: "Coverage is incomplete after the scheduled retries",
  history_handoff: "This revision will resume in the historical queue",
}

const FILTERS: { value: Filter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "active", label: "Running" },
  { value: "pending", label: "Queued" },
  { value: "issues", label: "With issues" },
]

function matchesStatus(job: ReviewJobModel, status: Filter) {
  if (status === "all") return true
  if (!isCurrent(job)) return status === "history"
  if (status === "active") return job.status === "running" || job.status === "cancelling" ||
    !!(job.finding_queue?.counts.queued || job.finding_queue?.counts.running)
  if (status === "issues") {
    const summary = currentSummary(job)
    return job.status === "failed" || !!summary?.has_stage_failures || !!job.finding_queue?.counts.inconclusive || !!job.finding_queue?.publication_error
      || ["partial", "failed"].includes(job.report_delivery?.status ?? "")
      || ["findings", "incomplete", "failure", "review_failed"].includes(summary?.result?.conclusion ?? "")
  }
  return job.status === status
}

function jobNote(job: ReviewJobModel, now: number) {
  if (job.status === "failed") return job.error === "coverage_incomplete"
    ? CANCELLATION_REASON.coverage_incomplete : null
  if (job.status === "pending" && job.next_attempt_at > now / 1000) {
    const delay = formatDuration(job.next_attempt_at * 1000 - now)
    const schedule = job.attempts > 0
      ? "Retry available in " + delay
      : "Available in " + delay + " unless another push arrives"
    return job.error ? schedule + " · " + (CANCELLATION_REASON[job.error] ?? job.error) : schedule
  }
  if (job.error) return CANCELLATION_REASON[job.error] ?? job.error
  if (job.status === "cancelling") return "Releasing the connection…"
  return null
}

function actionAvailability(job: ReviewJobModel, isAdmin: boolean, action: JobAction) {
  if (!isAdmin) return "Available to administrators"
  if (!isCurrent(job)) return "Historical reviews are read-only"
  if (action === "cancel") {
    return job.status === "running" || job.status === "pending"
      ? null : "Available while the review is queued or running"
  }
  if (action === "resume") {
    if (job.status !== "cancelled" || job.platform !== "github") return "Available for canceled GitHub reviews"
    return ["pr_merged", "pr_closed", "pr_draft"].includes(job.error) ? CANCELLATION_REASON[job.error] : null
  }
  return job.status === "failed" || (job.status === "pending" && job.attempts > 0)
    ? null : "Available after an attempt fails or while a retry is queued"
}

const ACTIONS = [
  { id: "cancel", label: "Cancel", busy: "Canceling…", icon: Square },
  { id: "resume", label: "Resume", busy: "Resuming…", icon: Play },
  { id: "retry", label: "Retry", busy: "Scheduling…", icon: RotateCcw },
] as const

function JobActions({
  job, acting, isAdmin, canDiagnose, onAction,
}: {
  job: ReviewJobModel
  acting: JobAction | undefined
  isAdmin: boolean
  canDiagnose: boolean
  onAction: (action: JobAction) => Promise<void>
}) {
  const cancelButton = useRef<HTMLButtonElement>(null)
  const [confirmCancel, setConfirmCancel] = useState(false)
  const closeCancel = () => {
    setConfirmCancel(false)
    window.requestAnimationFrame(() => cancelButton.current?.focus())
  }
  return (
    <div role="group" aria-label={"Actions for PR #" + job.pr_number} className="flex min-w-0 flex-wrap gap-2">
      {ACTIONS.map(({ id, label, busy, icon: Icon }) => {
        const reason = actionAvailability(job, isAdmin, id)
        const blocked = !!reason || !!acting
        const active = acting === id
        const buttonProps = {
          className: "h-9 px-2.5 aria-disabled:opacity-55 aria-disabled:cursor-not-allowed sm:px-3",
          variant: "outline" as const,
          "aria-disabled": blocked,
          title: reason ?? (acting ? "Updating this review" : undefined),
        }
        const content = <>{active ? <LoaderCircle aria-hidden="true" className="motion-safe:animate-spin" /> : <Icon aria-hidden="true" />}{active ? busy : label}</>
        return (
          <Button key={id} type="button" {...buttonProps} ref={id === "cancel" ? cancelButton : undefined}
            onClick={() => {
              if (blocked) return
              if (id === "cancel") setConfirmCancel(true)
              else void onAction(id)
            }}>
            {content}
            {reason && <span className="sr-only">. {reason}</span>}
          </Button>
        )
      })}
      {canDiagnose ? (
        <Button asChild variant="outline" className="h-9 px-3">
          <Link to={"/settings/ai?job=" + job.id}><Code2 aria-hidden="true" />AI diagnostics</Link>
        </Button>
      ) : (
        <Button type="button" variant="outline" aria-disabled="true" title="Requires permission to view AI settings"
          className="h-9 cursor-not-allowed px-3 opacity-55">
          <Code2 aria-hidden="true" />AI diagnostics<span className="sr-only">. Requires permission to view AI settings</span>
        </Button>
      )}
      <ConfirmDialog open={confirmCancel} loading={acting === "cancel"} destructive
        onOpenChange={(open) => { if (!open && acting !== "cancel") closeCancel() }}
        title={"Cancel the review of PR #" + job.pr_number + "?"}
        description="MIRA will stop auditing this commit. You can resume the review if the PR stays open at the same SHA."
        confirmLabel="Cancel review" cancelLabel="Back"
        onConfirm={() => {
          if (!acting && !actionAvailability(job, isAdmin, "cancel")) {
            void onAction("cancel").finally(closeCancel)
          } else {
            closeCancel()
          }
        }}
      />
    </div>
  )
}

function reviewMetrics(job: ReviewJobModel, runningMs: number | null = null) {
  const totals = job.audit_totals
  const inputTokens = totals ? totals.input_tokens : job.input_tokens || null
  const outputTokens = totals ? totals.output_tokens : job.output_tokens || null
  const tokensKnown = inputTokens != null || outputTokens != null
  const tokenCount = TOKEN_FORMATTER.format((inputTokens ?? 0) + (outputTokens ?? 0))
  const tokenTotal = tokensKnown ? (totals?.tokens_partial ? "≥ " : "") + tokenCount : null
  const recorded = totals?.duration_ms ?? (job.audit_duration_ms || null)
  const elapsed = runningMs == null ? recorded : (recorded ?? 0) + runningMs
  const duration = elapsed == null ? null : formatDuration(elapsed)
  return { totals, inputTokens, outputTokens, tokensKnown, tokenTotal, duration }
}

function ReviewLinks({ job }: { job: ReviewJobModel }) {
  const result = currentSummary(job)?.result
  return (
    <>
      {result?.coverage_manifest_id && (
        <Button asChild variant="outline" className="h-9 px-3">
          <Link to={"/advisory-jobs/coverage/" + result.coverage_manifest_id}>
            <ListChecks aria-hidden="true" />View coverage
          </Link>
        </Button>
      )}
      {job.report_delivery && (
        <Button asChild variant="outline" className="h-9 px-3">
          <Link to={`/advisory-jobs/${job.id}/report`}>
            <FileCheck2 aria-hidden="true" />Report by flow
          </Link>
        </Button>
      )}
      {result?.report_url && (
        <Button asChild variant="outline" className="h-9 px-3">
          <a href={result.report_url} target="_blank" rel="noreferrer">
            <FileCheck2 aria-hidden="true" />{result.report_kind === "check" ? "View check" : "View report"}
          </a>
        </Button>
      )}
    </>
  )
}

function ReviewHistory({ versions, matches, canDiagnose, now, refresh }: {
  matches: Set<number>
  versions: ReviewJobModel[]
  canDiagnose: boolean
  now: number
  refresh: number
}) {
  const [traceId, setTraceId] = useState<number | null>(null)
  if (!versions.length) return null
  return (
    <details className="rounded-lg border bg-card px-3.5 py-3 text-sm" open={versions.some((job) => matches.has(job.id)) || undefined}
      onToggle={(event) => { if (!event.currentTarget.open) setTraceId(null) }}>
      <summary className="cursor-pointer font-medium">Version history ({versions.length})</summary>
      <ol className="mt-2 divide-y">
        {versions.map((job) => {
          const open = traceId === job.id
          const { duration, tokenTotal } = reviewMetrics(job)
          return (
            <li key={job.id} className="space-y-2 py-3 last:pb-0">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                <code title={job.head_sha}>Head {job.head_sha.slice(0, 12)}</code>
                {job.base_sha && <code title={job.base_sha}>Base {job.base_sha.slice(0, 12)}</code>}
                <time dateTime={new Date(job.created_at * 1000).toISOString()}>{formatDateTime(job.created_at)}</time>
                <span>{job.error === "revision_replaced" ? CANCELLATION_REASON.revision_replaced : STATUS[job.status].label}</span>
                {duration && <span>{duration}</span>}
                {tokenTotal && <span>{tokenTotal} tokens</span>}
                {matches.has(job.id) && <span className="font-medium text-sky-800 dark:text-sky-300">Matching SHA</span>}
              </div>
              <div className="flex flex-wrap gap-2">
                <ReviewLinks job={job} />
                {canDiagnose && (
                  <Button asChild variant="outline" className="h-9 px-3">
                    <Link to={"/settings/ai?job=" + job.id}><Code2 aria-hidden="true" />AI diagnostics</Link>
                  </Button>
                )}
                {job.attempts > 0 && (
                  <Button variant="outline" type="button" className="h-9 px-3" aria-expanded={open}
                    onClick={() => setTraceId(open ? null : job.id)}>
                    <ChevronDown aria-hidden="true" className={open ? "rotate-180" : undefined} />
                    Audit trace<span className="sr-only"> for review {job.id}</span>
                  </Button>
                )}
              </div>
              {open && <AdvisoryJobTrace job={job} refresh={refresh} now={now} />}
            </li>
          )
        })}
      </ol>
    </details>
  )
}

export function JobCard({
  job, history, matches, open, setOpen, acting, isAdmin, canDiagnose, refresh, now, onAction,
}: {
  job: ReviewJobModel
  history: ReviewJobModel[]
  matches: Set<number>
  open: boolean
  setOpen: (open: boolean) => void
  acting: JobAction | undefined
  isAdmin: boolean
  canDiagnose: boolean
  refresh: number
  now: number
  onAction: (action: JobAction) => Promise<void>
}) {
  const header = useRef<HTMLButtonElement>(null)
  const versions = <ReviewHistory versions={history} matches={matches} canDiagnose={canDiagnose} now={now} refresh={refresh} />
  if (!isCurrent(job)) {
    return (
      <li className="min-w-0">
        <article className="space-y-2 rounded-xl border bg-card px-4 py-3">
          <h2 className="text-sm font-semibold wrap-anywhere">
            <a href={job.pr_url} target="_blank" rel="noreferrer" className="hover:underline">{job.owner}/{job.repo} #{job.pr_number}</a>
            <span className="text-muted-foreground"> · History only</span>
          </h2>
          {versions}
        </article>
      </li>
    )
  }

  const summary = currentSummary(job)
  const result = summary?.result
  const report = job.report_delivery
  const technicalDuration = report?.technical_duration_ms ?? result?.technical_duration_ms
  const status = STATUS[job.status]
  const models = [...new Set(summary?.models.map((model) => model.model) ?? [])]
  const previousModels = job.models_attempted.split(" -> ").filter(Boolean)
  const modelNames = models.length ? models : previousModels
  const note = jobNote(job, now)
  const working = job.status === "running" || job.status === "cancelling"
  const started = working && summary?.status === "running" ? summary.created_at : null
  const { totals, inputTokens, outputTokens, tokensKnown, tokenTotal, duration } = reviewMetrics(
    job, started == null ? null : Math.max(0, now - started * 1000),
  )
  const showTotals = job.attempts > 0 || duration != null || tokensKnown
  const focusStages = working
    ? summary?.active_stages.map((stage) => {
        const name = STAGE_NAME[stage.id] ?? stage.id
        return stage.phases.includes("waiting_for_session") && !stage.phases.includes("requesting")
          ? name + " waiting for a connection" : name
      }) : undefined

  const changeOpen = (next: boolean) => {
    const button = header.current
    const main = button?.closest("main.overflow-auto")
    const scroller = main && main.scrollHeight > main.clientHeight ? main : document.scrollingElement
    const top = button?.getBoundingClientRect().top
    setOpen(next)
    if (button && scroller && top != null) {
      // Opening a row also closes the previous one, which may be above it.
      window.requestAnimationFrame(() => {
        scroller.scrollTop += button.getBoundingClientRect().top - top
      })
    }
  }
  const title = job.pr_title || "Pull request #" + job.pr_number
  const strategy = job.trial_arm || job.review_strategy
  const queue = job.finding_queue
  const conclusion = queue
    ? queue.counts.queued || queue.counts.running ? "Verifying findings"
      : queue.technical_blocks ? "Verification blocked"
      : queue.counts.inconclusive ? "Possible findings to review" : "Findings verified"
    : result ? CONCLUSION[result.conclusion] : null

  return (
    <li className="min-w-0">
      <Collapsible open={open} onOpenChange={changeOpen}>
        <article aria-labelledby={"review-title-" + job.id} className={cn(
          "overflow-hidden rounded-xl border bg-card",
          open && "border-sky-600/35 dark:border-sky-400/35",
        )}>
          <h2 id={"review-title-" + job.id}>
            <CollapsibleTrigger asChild>
              <button ref={header} type="button" className="group flex w-full min-w-0 items-center gap-2.5 px-3 py-2.5 text-left transition-colors hover:bg-muted/40 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring sm:gap-3 sm:px-4">
                <span className={cn(
                  "grid size-7 shrink-0 place-items-center rounded-md border bg-muted/40 text-muted-foreground",
                  open && "border-sky-600/25 bg-sky-500/10 text-sky-800 dark:text-sky-200",
                )}>
                  <ChevronDown aria-hidden="true" className="size-4 transition-transform group-data-[state=open]:rotate-180 motion-reduce:transition-none" />
                </span>
                <span className="min-w-0 flex-1">
                  <span title={title} className="block truncate text-sm font-semibold leading-snug">{title}</span>
                  <span className="mt-0.5 flex min-w-0 items-center gap-2 text-xs text-muted-foreground">
                    <span title={job.owner + "/" + job.repo + " #" + job.pr_number} className="truncate text-sky-800 dark:text-sky-300">
                      {job.repo} #{job.pr_number}
                    </span>
                    {strategy && <span className="shrink-0 rounded border px-1.5" title={job.trial_arm ? "Version assigned in the 48-hour pilot" : "Review version assigned to this SHA"}>{strategy.toUpperCase()}</span>}
                    <code title={job.head_sha} className="hidden shrink-0 font-mono @sm:inline">{job.head_sha.slice(0, 8)}</code>
                    {job.status !== "pending" && summary?.worker != null && (
                      <span className="hidden shrink-0 @md:inline">Worker {summary.worker}</span>
                    )}
                  </span>
                  {history.some((version) => matches.has(version.id)) && (
                    <span className="block text-xs text-sky-800 dark:text-sky-300">Matching SHA in version history</span>
                  )}
                  {showTotals && (
                    <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground tabular-nums">
                      <span className="inline-flex items-center gap-1 whitespace-nowrap">
                        <Clock3 aria-hidden="true" className="size-3" />
                        {duration ?? "Duration not recorded"}
                      </span>
                      <span className="whitespace-nowrap">{tokenTotal == null ? "Tokens not recorded" : tokenTotal + " tokens"}</span>
                    </span>
                  )}
                </span>
                <span className="flex shrink-0 flex-col items-end gap-0.5">
                  <span className={cn("inline-flex items-center gap-1 rounded-full border px-1.5 py-0.5 text-xs font-medium sm:px-2", status.color)}>
                    <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />{status.label}
                  </span>
                  {conclusion && <span className="hidden text-xs text-muted-foreground @lg:inline">{conclusion}</span>}
                  {report && report.status !== "completed" && (
                    <span className="text-xs text-muted-foreground">Report · {REPORT_STATUS[report.status]}</span>
                  )}
                </span>
              </button>
            </CollapsibleTrigger>
          </h2>
          <CollapsibleContent className="space-y-4 border-t bg-muted/20 p-3 sm:px-5 sm:py-4">
            <p className="text-sm font-medium wrap-anywhere">{title}</p>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <JobActions job={job} acting={acting} isAdmin={isAdmin} canDiagnose={canDiagnose} onAction={onAction} />
              <div className="flex flex-wrap gap-2">
                <ReviewLinks job={job} />
                <Button asChild variant="outline" className="h-9 px-3">
                  <a href={job.pr_url} target="_blank" rel="noreferrer">Open PR<ExternalLink aria-hidden="true" /></a>
                </Button>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              <span className="wrap-anywhere">{job.owner}/{job.repo} #{job.pr_number}</span>
              <code title={job.head_sha} className="font-mono">Head {job.head_sha.slice(0, 12)}</code>
              {job.base_sha && <code title={job.base_sha} className="font-mono">Base {job.base_sha.slice(0, 12)}</code>}
              <time dateTime={new Date(job.created_at * 1000).toISOString()} title={formatDateTime(job.created_at)}>
                {relativeTime(job.created_at, now)}
              </time>
              {!result && summary?.has_stage_failures && <span className="text-amber-800 dark:text-amber-200">Stages with issues</span>}
            </div>
            {versions}
            {focusStages && focusStages.length > 0 && (
              <p className="flex items-start gap-1.5 text-xs text-sky-800 dark:text-sky-200">
                <Clock3 aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />{focusStages.join(" · ")}
              </p>
            )}
            {note && <p className="text-sm text-muted-foreground wrap-anywhere">{note}</p>}
            <dl className="grid min-w-0 grid-cols-2 gap-x-3 gap-y-2 rounded-lg border bg-muted/35 p-3">
              <div className="min-w-0">
                <dt className="text-xs text-muted-foreground">Worker</dt>
                <dd className="mt-0.5 text-sm font-medium tabular-nums">
                  {job.status === "pending" ? "Unassigned" : summary?.worker != null ? "Worker " + summary.worker : "Not recorded"}
                </dd>
              </div>
              <div className="min-w-0">
                <dt className="text-xs text-muted-foreground">{queue ? "Review and report duration" : "Total duration"}</dt>
                <dd className="mt-0.5 text-sm font-medium tabular-nums">
                  {duration ?? "Not recorded"}
                </dd>
              </div>
              {modelNames.length > 0 && (
                <div className="col-span-2 min-w-0 border-t pt-2">
                  <dt className="text-xs text-muted-foreground">{job.status === "pending" ? "Models in the last attempt" : "Recorded models"}</dt>
                  <dd className="mt-0.5 font-mono text-xs leading-relaxed [overflow-wrap:anywhere]">{modelNames.join(" · ")}</dd>
                </div>
              )}
              {showTotals && (
                <div className="col-span-2 min-w-0 text-xs">
                  <dt className="mb-0.5 text-muted-foreground">{queue ? "Review and report tokens" : "Total tokens"}{totals?.tokens_partial && tokensKnown ? " · recorded minimum" : ""}</dt>
                  <dd className="flex flex-wrap items-center gap-x-3 gap-y-1 tabular-nums text-muted-foreground">
                    <span className="font-medium text-foreground">{tokenTotal ?? "Not recorded"}</span>
                    {tokensKnown && (
                      <>
                        <span className="inline-flex items-center gap-1"><ArrowDownLeft aria-hidden="true" className="size-3" />{TOKEN_FORMATTER.format(inputTokens ?? 0)} input</span>
                        <span className="inline-flex items-center gap-1"><ArrowUpRight aria-hidden="true" className="size-3" />{TOKEN_FORMATTER.format(outputTokens ?? 0)} output</span>
                      </>
                    )}
                  </dd>
                </div>
              )}
            </dl>
            {queue && <section className="rounded-lg border px-3.5 py-3"><FindingVerificationProgress queue={queue} /></section>}
            {result && (
              <section aria-label="Review result" className="rounded-lg border border-sky-600/20 bg-sky-600/5 px-3.5 py-3">
                <h3 className="text-sm font-semibold">{queue ? "Initial technical review" : "MIRA result"}</h3>
                <p className="mt-1 text-sm">{CONCLUSION[result.conclusion] ?? "View result on the PR"}</p>
                <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                  {result.files_reviewed != null && result.files_total != null && (
                    <span>{result.files_reviewed} of {result.files_total} files reviewed in this scope</span>
                  )}
                  {!!result.related_pending && (
                    <span>{result.related_pending} {result.related_pending === 1 ? "consumer repository pending" : "consumer repositories pending"}</span>
                  )}
                  {result.findings_count != null && (
                    <span>{result.findings_count} {result.findings_count === 1 ? "finding" : "findings"}</span>
                  )}
                </div>
              </section>
            )}
            {(technicalDuration != null || report) && (
              <section aria-label="Audit delivery" className="rounded-lg border px-3.5 py-3">
                <dl className="grid grid-cols-1 gap-x-4 gap-y-2 text-sm @sm:grid-cols-2">
                  <div>
                    <dt className="text-xs text-muted-foreground">Technical review</dt>
                    <dd className="mt-0.5 font-medium tabular-nums">{technicalDuration == null ? "Not recorded" : formatDuration(technicalDuration)}</dd>
                  </div>
                  {report && (
                    <div>
                      <dt className="text-xs text-muted-foreground">Report and diagram</dt>
                      <dd className="mt-0.5 font-medium tabular-nums">
                        {REPORT_STATUS[report.status]}{report.duration_ms != null && " · " + formatDuration(report.duration_ms)}
                      </dd>
                      {report.next_attempt_at != null && report.status === "retrying" && report.next_attempt_at * 1000 > now && (
                        <p className="text-xs text-muted-foreground">
                          Available in {formatDuration(report.next_attempt_at * 1000 - now)}
                        </p>
                      )}
                    </div>
                  )}
                </dl>
                {report && (
                  <details className="mt-3 border-t pt-2 text-xs">
                    <summary className="cursor-pointer font-medium">View deliverables and attempts ({report.attempts})</summary>
                    <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-muted-foreground">
                      <span>Summary · {REPORT_STATUS[report.summary_status ?? "pending"]}</span>
                      <span>Technical diagram · {REPORT_STATUS[report.diagram_status ?? "pending"]}</span>
                      {report.publication === "dashboard" && <span>Delivered to Advisory Jobs</span>}
                    </div>
                    {report.flows.length > 0 && (
                      <ul className="mt-2 flex flex-wrap gap-2 text-muted-foreground">
                        {report.flows.map((flow) => (
                          <li key={flow.id} className="rounded-md border px-2 py-1">
                            {reportFlowLabel(flow.id)} · {reportFlowStatus(flow.status)}
                          </li>
                        ))}
                      </ul>
                    )}
                    {report.history.length > 0 && (
                      <ul className="mt-2 space-y-1 text-muted-foreground">
                        {report.history.map((attempt) => (
                          <li key={attempt.attempt} className="wrap-anywhere tabular-nums">
                            Attempt {attempt.attempt} · {formatDuration(attempt.duration_ms)}
                            {attempt.outcome && " · " + (REPORT_OUTCOME[attempt.outcome] ?? attempt.outcome)}
                            {!!attempt.flows_missing?.length && " · Pending " + attempt.flows_missing.map(reportFlowLabel).join(", ")}
                            {attempt.models.length > 0 && " · " + attempt.models.join(", ")}
                            {attempt.input_tokens != null && " · " + (attempt.tokens_partial ? "≥ " : "") + TOKEN_FORMATTER.format(attempt.input_tokens + (attempt.output_tokens ?? 0)) + " tokens"}
                          </li>
                        ))}
                      </ul>
                    )}
                  </details>
                )}
              </section>
            )}
            <AdvisoryJobTrace job={job} refresh={refresh} now={now} />
            {(job.fallback_used || job.ocr_status !== "disabled" || job.ocr_error) && (
              <div className="flex flex-wrap gap-x-4 gap-y-2 border-t pt-3 text-xs text-muted-foreground">
                {job.fallback_used && <span>A fallback provider was recorded{job.provider_used ? " · " + job.provider_used : ""}</span>}
                {job.ocr_status !== "disabled" && (
                  <span className="[overflow-wrap:anywhere]">
                    Static review · {job.ocr_status === "used" ? "Completed" : job.ocr_status}
                    {job.ocr_duration_ms > 0 && " · " + formatDuration(job.ocr_duration_ms)}
                    {job.ocr_version && " · " + job.ocr_version}
                  </span>
                )}
                {job.ocr_error && <span className="text-destructive [overflow-wrap:anywhere]">{job.ocr_error}</span>}
              </div>
            )}
          </CollapsibleContent>
        </article>
      </Collapsible>
    </li>
  )
}

function LiveTrialResults() {
  const [reload, setReload] = useState(0)
  const { data, loading, error } = useAsync(api.liveReviewTrial, [reload])
  if (error) return <p role="alert" className="mt-3 text-sm">{error} <Button variant="outline" size="sm" onClick={() => setReload(reload + 1)}>Retry</Button></p>
  if (!data) return <p className="mt-3 text-sm">Loading measurements…</p>
  if (!data.trial) return <p className="mt-3 text-sm">No pilot configured.</p>
  return <div className="mt-3 space-y-3 text-sm">
    <p>{data.enrollment_open ? "Enrollment open" : "Enrollment closed"} · {new Date(data.starts_at * 1000).toLocaleString("en-US")} – {new Date(data.ends_at * 1000).toLocaleString("en-US")}</p>
    <div className="grid gap-3 sm:grid-cols-2">{Object.entries(data.arms).map(([version, arm]) => {
      const time = arm.time_to_verified_check_ms
      const tokens = arm.verified_tokens_per_version
      const report = arm.time_to_report_ms
      const { approved, provisional } = arm.quality
      const precision = (value: number | null) => value == null ? "No verdict" : value.toLocaleString("en-US", { style: "percent", maximumFractionDigits: 1 })
      return <section key={version} className="space-y-1 rounded-lg border p-3">
        <h3 className="font-semibold">{version.toUpperCase()} · {arm.assigned_prs} PRs · {arm.versions} revisions</h3>
        {arm.strategy_metrics && Object.entries(arm.strategy_metrics).map(([key, entry]) => (
          <div key={key} className="rounded-md border px-3 py-2 text-xs leading-relaxed">
            <p className="font-medium">{key === "bounded" ? "Control with protected batches" : key === "unverified" ? "No verified revision" : key === "v4" ? "V4 · optimized" : key.toUpperCase()} · {entry.versions} revisions</p>
            <p>Medians · {entry.technical_ms.median == null ? "Check pending" : formatDuration(entry.technical_ms.median)} · {entry.tokens.median == null ? "Usage pending" : TOKEN_FORMATTER.format(entry.tokens.median) + " tokens"}</p>
            <p>Approved precision · {precision(entry.quality.approved.precision)} ({entry.quality.approved.decided} evaluated)</p>
          </div>
        ))}
        <p>Median time to verified check · {time.median == null ? "Pending" : formatDuration(time.median)} ({time.measured} measured)</p>
        <p>P90 time to check · {time.p90 == null ? "Pending" : formatDuration(time.p90)}</p>
        <p>Full report · {report.median == null ? "Pending" : formatDuration(report.median)} ({report.measured} delivered)</p>
        <p>Tokens per verified revision · {tokens.median == null ? "Pending" : TOKEN_FORMATTER.format(tokens.median)} ({tokens.measured} measured)</p>
        <p>Observed usage · {TOKEN_FORMATTER.format(arm.tokens_observed)} tokens · {arm.tokens_partial} without complete measurements</p>
        <p>Incomplete · {arm.outcomes.incomplete ?? 0} · Partial or failed reports · {(arm.reports.partial ?? 0) + (arm.reports.failed ?? 0)}</p>
        <p>Failed · {arm.states.failed ?? 0} · Canceled · {arm.states.cancelled ?? 0} · Superseded · {arm.states.superseded ?? 0}</p>
        <div className="mt-3 space-y-1 border-t pt-3">
          <h4 className="font-medium">Accuracy on evaluated threads</h4>
          <p>Human-approved · {precision(approved.precision)} ({approved.correct} of {approved.decided})</p>
          <p>AI estimate · {precision(provisional.precision)} ({provisional.correct} correct, {provisional.incorrect} incorrect)</p>
          <p>Estimate weighted equally by PR · {precision(provisional.precision_per_pr)} ({provisional.prs} PRs)</p>
          <p>{provisional.inconclusive} inconclusive · {arm.quality.pending} pending approval · {provisional.fixed} verified fixes</p>
        </div>
      </section>
    })}</div>
    <p className="text-muted-foreground">Medians start at event receipt. Usage includes retries, reports, and recorded assessments. Each finding counts once per SHA. Only threads with a verdict count toward precision. {data.ambiguous_feedback_threads > 0 && `${data.ambiguous_feedback_threads} threads with multiple base revisions could not be attributed.`}</p>
    <div className="flex flex-wrap gap-2"><Button variant="outline" size="sm" disabled={loading} onClick={() => setReload(reload + 1)}>Refresh measurements</Button>
      <Button variant="outline" size="sm" asChild><a href="/api/review-trial" target="_blank" rel="noreferrer">Data by SHA</a></Button></div>
  </div>
}

export function ReviewJobsPage() {
  useDocumentTitle("PR reviews")
  const { user } = useAuth()
  const [refresh, setRefresh] = useState(0)
  const [acting, setActing] = useState<Record<number, JobAction>>({})
  const [expandedJob, setExpandedJob] = useState<number | null>(null)
  const [now, setNow] = useState(() => Date.now())
  const [query, setQuery] = useState("")
  const [filter, setFilter] = useState<Filter>("all")
  const [page, setPage] = useState(0)
  const [trialOpen, setTrialOpen] = useState(false)
  const searchInput = useRef<HTMLInputElement>(null)
  const resultsHeader = useRef<HTMLDivElement>(null)
  const pendingRequest = useRef<Promise<ReviewJobModel[]> | null>(null)
  const { data, loading, error } = useAsync(() => {
    pendingRequest.current ??= api.listReviewJobs(JOB_LIMIT).finally(() => { pendingRequest.current = null })
    return pendingRequest.current
  }, [refresh])
  const { jobs, history, results, matches } = reviewList(data ?? [], query)
  const pollingInterval = !data || jobs.some((job) => matchesStatus(job, "active") || matchesStatus(job, "pending"))
    ? 5000 : 20_000

  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState !== "visible") return
      setNow(Date.now())
      setRefresh((count) => count + 1)
    }, pollingInterval)
    return () => window.clearInterval(timer)
  }, [pollingInterval])

  const refreshJobs = () => {
    setNow(Date.now())
    setRefresh((count) => count + 1)
  }

  const act = async (job: ReviewJobModel, action: JobAction) => {
    if (acting[job.id] || actionAvailability(job, !!user?.is_admin, action)) return
    setActing((pending) => ({ ...pending, [job.id]: action }))
    try {
      if (action === "cancel") await api.cancelReviewJob(job.id)
      else if (action === "resume") await api.resumeReviewJob(job.id)
      else await api.retryReviewJob(job.id)
      toast.success(action === "cancel" ? "Cancellation requested" : "Review queued")
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : ""
      const detail = message.match(/"detail"\s*:\s*"([^"\n]+)"/)?.[1]
      toast.error(detail || "Couldn't update the review. Refresh and try again.")
    } finally {
      setActing((pending) => {
        const next = { ...pending }
        delete next[job.id]
        return next
      })
      refreshJobs()
    }
  }

  const filtered = results.filter((job) => matchesStatus(job, filter))
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE))
  const currentPage = Math.min(page, pageCount - 1)
  const start = currentPage * PAGE_SIZE
  const displayed = filtered.slice(start, start + PAGE_SIZE)
  const isAdmin = !!user?.is_admin
  const canDiagnose = isAdmin || !!user?.permissions?.includes("ai.view")

  const changeFilter = (next: Filter) => {
    setFilter(next)
    setPage(0)
  }
  const changeQuery = (value: string) => {
    setQuery(value)
    setPage(0)
  }
  const clearQuery = () => {
    changeQuery("")
    searchInput.current?.focus()
  }
  const changePage = (value: number) => {
    setPage(value)
    window.requestAnimationFrame(() => resultsHeader.current?.focus())
  }

  return (
    <div className="@container mx-auto min-w-0 max-w-7xl space-y-5 px-3 pb-8 pt-3 sm:px-6 sm:pt-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <span className="grid size-9 shrink-0 place-items-center sm:size-11 rounded-xl border border-sky-600/25 bg-sky-600/10 text-sky-800 dark:text-sky-300">
            <ListChecks aria-hidden="true" className="size-5" />
          </span>
          <h1 className="text-balance text-xl font-semibold tracking-tight sm:text-3xl">PR reviews</h1>
        </div>
        <Button type="button" variant="outline" className="h-9 px-2.5 @sm:px-3" onClick={refreshJobs} aria-busy={loading} aria-label="Refresh">
          <RefreshCw aria-hidden="true" className={loading ? "motion-safe:animate-spin" : undefined} /><span className="hidden @sm:inline">Refresh</span>
        </Button>
      </header>

      {isAdmin && <ReviewContingency onChange={refreshJobs} />}
      {isAdmin && <details className="rounded-xl border bg-card p-3.5 sm:p-4" onToggle={(event) => setTrialOpen(event.currentTarget.open)}>
        <summary className="cursor-pointer font-medium">Pilot comparison · time, tokens, and accuracy</summary>
        {trialOpen && <LiveTrialResults />}
      </details>}

      <section aria-label="Review filters" className="space-y-3 rounded-xl border bg-card p-3.5 sm:p-4">
        <div role="group" aria-label="Quick status filter" className="flex flex-wrap gap-2">
          {FILTERS.map(({ value, label }) => (
            <Button key={value} type="button" variant="outline" aria-pressed={filter === value}
              className={cn("h-9 gap-2 px-3", filter === value && "border-sky-600/35 bg-sky-600/10 text-sky-900 dark:text-sky-200")}
              onClick={() => changeFilter(value)}>
              {label}
              {data && <span className="rounded bg-muted px-1.5 tabular-nums">{results.filter((job) => matchesStatus(job, value)).length}</span>}
            </Button>
          ))}
        </div>
        <div className="grid gap-2 @xl:grid-cols-[minmax(0,1fr)_minmax(10rem,13rem)]">
          <div className="relative min-w-0">
            <Search aria-hidden="true" className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input ref={searchInput} type="search" aria-label="Search reviews" autoComplete="off" spellCheck={false} name="review-search"
              className="h-10 rounded-lg pl-9 pr-10 text-sm [&::-webkit-search-cancel-button]:appearance-none"
              placeholder="PR, SHA, worker, or model…" value={query}
              onChange={(event) => changeQuery(event.target.value)} />
            {query && (
              <Button type="button" variant="ghost" size="icon" className="absolute right-1.5 top-1/2 -translate-y-1/2"
                aria-label="Clear search" onClick={clearQuery}><X aria-hidden="true" /></Button>
            )}
          </div>
          <select aria-label="Filter by status" value={filter} onChange={(event) => changeFilter(event.target.value as Filter)}
            className="h-10 min-w-0 rounded-lg border border-input bg-background px-3 text-sm focus-visible:ring-2 focus-visible:ring-ring">
            <option value="all">All statuses</option>
            <option value="active">Running or canceling</option>
            <option value="issues">With issues</option>
            <option value="history">History only</option>
            {Object.entries(STATUS).filter(([value]) => value !== "superseded").map(([value, { label }]) => <option value={value} key={value}>{label}</option>)}
          </select>
        </div>
      </section>

      {error && (
        <p role="status" className="flex gap-2 rounded-lg border border-destructive/20 bg-destructive/5 p-3 text-sm text-destructive">
          <AlertCircle aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
          {data ? "Couldn't refresh. Showing the last available data." : "Couldn't load the queue. Select Refresh to try again."}
        </p>
      )}

      {data && (
        <div ref={resultsHeader} tabIndex={-1} className="flex scroll-mt-4 flex-wrap items-center justify-between gap-2 rounded-sm text-xs text-muted-foreground focus-visible:outline-2 focus-visible:outline-ring">
          <p>{filtered.length} {filtered.length === 1 ? "pull request" : "pull requests"}{data.length === JOB_LIMIT && " · " + JOB_LIMIT + " review records loaded"}</p>
          {pageCount > 1 && <p>Page {currentPage + 1} of {pageCount}</p>}
        </div>
      )}

      {!displayed.length && (!error || data) && (
        <div className="rounded-xl border border-dashed bg-card px-5 py-9 text-center text-sm text-muted-foreground" role="status">
          {loading && !data ? "Loading reviews…" : jobs.length ? "No reviews match these filters." : "There are no reviews in the queue yet."}
          {jobs.length > 0 && (
            <div className="mt-3">
              <Button type="button" variant="outline" className="h-9 px-3"
                onClick={() => { clearQuery(); changeFilter("all") }}>Clear filters</Button>
            </div>
          )}
        </div>
      )}

      {displayed.length > 0 && (
        <ul aria-label="Reviews by pull request" className="space-y-2">
          {displayed.map((job) => (
            <JobCard key={job.id} job={job} history={history.get(job.id) ?? []} matches={matches} open={expandedJob === job.id}
              setOpen={(isOpen) => setExpandedJob(isOpen ? job.id : null)}
              acting={acting[job.id]} isAdmin={isAdmin} canDiagnose={canDiagnose}
              refresh={refresh} now={now} onAction={(action) => act(job, action)} />
          ))}
        </ul>
      )}

      {pageCount > 1 && (
        <nav aria-label="Review pages" className="flex flex-wrap items-center justify-between gap-3 rounded-xl border bg-card px-4 py-3">
          <span className="text-xs tabular-nums text-muted-foreground">{start + 1}–{start + displayed.length} of {filtered.length}</span>
          <div className="flex flex-wrap gap-2">
            <Button type="button" variant="outline" className="h-9 px-3" disabled={currentPage === 0}
              onClick={() => changePage(currentPage - 1)}><ChevronLeft aria-hidden="true" />Previous</Button>
            <Button type="button" variant="outline" className="h-9 px-3" disabled={currentPage === pageCount - 1}
              onClick={() => changePage(currentPage + 1)}>Next<ChevronRight aria-hidden="true" /></Button>
          </div>
        </nav>
      )}
    </div>
  )
}
