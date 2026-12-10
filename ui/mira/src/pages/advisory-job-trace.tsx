import { Activity, AlertCircle, ChevronDown, Timer } from "lucide-react"
import { useRef } from "react"

import { api, type ReviewAuditStage, type ReviewAuditTrace, type ReviewJobModel } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { cn } from "@/lib/utils"

import { issueLabels } from "./ai-display"
import { formatDateTime, formatDuration, relativeTime, STAGE_NAME, TOKEN_FORMATTER } from "./advisory-format"

const STAGE_STATUS: Record<ReviewAuditStage["status"], string> = {
  pending: "Pending",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
  cancelled: "Canceled",
  skipped: "No activity recorded",
}

const PHASE_LABEL: Record<string, string> = {
  preparing: "Preparing request",
  waiting_for_session: "Waiting for a connection",
  requesting: "Waiting for the model to respond",
}

const FAILURE_LABEL: Record<string, string> = {
  ai_flow_exhausted: "The flow exhausted its fallback models.",
  FlowExhaustedError: "The flow exhausted its fallback models.",
  review_chunks_failed: "All review batches failed.",
  TimeoutError: "The operation timed out.",
  ProviderError: "Communication with the PR provider failed.",
}

function failureLabel(error: string) {
  const code = error.split(":", 1)[0]
  return FAILURE_LABEL[code] ?? (/^[\w]{1,80}$/.test(code) ? "Recorded error · " + code : null)
}

function AuditFailure({ job, trace }: { job: ReviewJobModel; trace: ReviewAuditTrace | null }) {
  const failed = job.status === "failed"
  const stages = trace?.stages.filter((stage) => stage.status === "failed") ?? []
  if (!failed && !(job.status === "completed" && stages.length)) return null

  const collision = failed && job.error === "review already running"
  const where = collision ? "Review started" : "No stage recorded"
  const why = collision
    ? "Another audit of this PR was already running."
    : failureLabel(job.error) ?? "No failure reason was recorded."

  return (
    <section aria-label={failed ? "Why it failed" : "Failed stages"} className={cn(
      "min-w-0 rounded-lg border px-3 py-3 sm:px-3.5",
      failed
        ? "border-destructive/30 bg-destructive/5"
        : "border-amber-600/30 bg-amber-600/5",
    )}>
      <h3 className="flex items-center gap-2 text-sm font-semibold">
        <AlertCircle aria-hidden="true" className="size-4 shrink-0" />
        {failed ? "Why it failed" : "Failed stages"}
      </h3>
      {collision || !stages.length ? (
        <div className="mt-2 min-w-0 text-sm">
          <p className="font-medium">{where}</p>
          <p className="mt-0.5 wrap-anywhere text-muted-foreground">{why}</p>
        </div>
      ) : (
        <ul className="mt-2 space-y-2 text-sm">
          {stages.map((stage) => {
            const issues = stage.issues ?? []
            const errors = stage.errors?.map(failureLabel).filter(Boolean) ?? []
            return (
              <li key={stage.id} className="min-w-0">
                <p className="font-medium">{STAGE_NAME[stage.id] ?? stage.label}</p>
                {issues.length > 0 ? (
                  <ul className="mt-0.5 space-y-1 text-xs text-muted-foreground">
                    {issues.map((issue) => (
                      <li key={`${issue.provider}/${issue.model}/${issue.cause}/${issue.result}`} className="wrap-anywhere">
                        {issueLabels[issue.cause] ?? issue.label} · <code translate="no">{issue.model}</code> ({issue.provider})
                        {issue.count > 1 && ` ×${issue.count}`}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="mt-0.5 wrap-anywhere text-muted-foreground">
                    {errors.length ? errors.join(" · ") : failed ? why : "No failure reason was recorded."}
                  </p>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}

const STAGE_TONE = {
  running: "border-sky-600/25 bg-sky-700/10 text-sky-900 dark:text-sky-200",
  completed: "border-emerald-600/25 bg-emerald-700/10 text-emerald-900 dark:text-emerald-200",
  failed: "border-destructive/25 bg-destructive/10 text-destructive",
  warning: "border-amber-600/30 bg-amber-600/10 text-amber-900 dark:text-amber-200",
  quiet: "border-border bg-muted/45 text-muted-foreground",
}

const STAGE_MARKER = {
  running: "border-sky-600 bg-sky-600 dark:border-sky-400 dark:bg-sky-400",
  completed: "border-emerald-600 bg-emerald-600 dark:border-emerald-400 dark:bg-emerald-400",
  failed: "border-destructive bg-destructive",
  warning: "border-amber-600 bg-amber-600 dark:border-amber-400 dark:bg-amber-400",
  quiet: "border-muted-foreground/65 bg-card",
}

const CLOCK = new Intl.DateTimeFormat("en-US", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
})

const STAGE_CHIP = "inline-flex max-w-full items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium leading-4"

type TraceActivity = "running" | "cancelling" | "closed"

function ModelMeasurements({ model, activity }: { model: ReviewAuditStage["models"][number]; activity: TraceActivity }) {
  const active = model.active_attempts ?? 0
  const measured = model.calls > active
  const wait = model.session_wait_ms
  const inference = model.inference_ms
  const tokenPrefix = model.calls_with_usage < model.calls ? "≥ " : ""
  const activeLabel = { running: "running", cancelling: "canceling", closed: "no end recorded" }[activity]
  const metrics = [
    {
      label: "Connection wait",
      value: wait != null && (wait > 0 || measured) ? formatDuration(wait) : null,
    },
    {
      label: "Inference time",
      value: inference != null && (inference > 0 || model.usage_reported) ? formatDuration(inference) : null,
    },
    {
      label: "Input tokens",
      value: model.usage_reported ? tokenPrefix + TOKEN_FORMATTER.format(model.input_tokens) : null,
    },
    {
      label: "Output tokens",
      value: model.usage_reported ? tokenPrefix + TOKEN_FORMATTER.format(model.output_tokens) : null,
    },
  ]

  return (
    <li className="min-w-0 space-y-2 py-2.5">
      <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <p className="min-w-0 break-words text-xs">
          <code className="break-all font-semibold text-foreground" translate="no">{model.model}</code>
          <span className="ml-1.5 break-all text-muted-foreground" translate="no">{model.provider}</span>
          {!!model.session_slots?.length && (
            <span className="ml-1.5 text-muted-foreground">
              · Shared session · {model.session_slots.length === 1 ? "slot" : "slots"} {model.session_slots.join(" and ")}
            </span>
          )}
        </p>
        <p className="min-w-0 text-xs text-muted-foreground tabular-nums">
          {model.calls} {model.calls === 1 ? "attempt" : "attempts"}
          {active > 0 && ` · ${active} ${activeLabel}`}
          {measured && ` · ${formatDuration(model.duration_ms)} total`}
        </p>
      </div>
      <dl className="grid min-w-0 grid-cols-2 gap-x-3 gap-y-1.5 text-xs xl:grid-cols-4">
        {metrics.map(({ label, value }) => (
          <div className="min-w-0" key={label}>
            <dt className="leading-snug text-muted-foreground">{label}</dt>
            <dd className={cn("mt-0.5 wrap-anywhere tabular-nums", value ? "font-medium" : "text-muted-foreground")}>
              {value ?? "Not recorded"}
            </dd>
          </div>
        ))}
      </dl>
    </li>
  )
}

function AuditStage({ stage, activity, now }: { stage: ReviewAuditStage; activity: TraceActivity; now: number }) {
  const title = STAGE_NAME[stage.id] ?? stage.label
  const startedAt = stage.started_at
  const running = stage.status === "running"
  const active = running && activity === "running"
  const cancelling = running && activity === "cancelling"
  const missingClosure = running && activity === "closed"
  const phases = stage.phases.map((phase) => PHASE_LABEL[phase] ?? phase)
  const waiting = active && stage.phases.includes("waiting_for_session") && !stage.phases.includes("requesting")
  const tone = waiting || cancelling || missingClosure
    ? "warning"
    : active ? "running" : stage.status === "completed" || stage.status === "failed" ? stage.status : "quiet"
  const duration = active && startedAt != null
    ? Math.max(0, now - startedAt * 1000)
    : stage.duration_ms
  const issues = stage.issues ?? []
  const issueCount = issues.reduce((sum, issue) => sum + issue.count, 0)

  return (
    <li className="relative min-w-0 pl-5 sm:pl-6">
      <span className={cn("absolute left-0 top-3.5 size-2.5 rounded-full border-2 ring-4 ring-card", STAGE_MARKER[tone])} aria-hidden="true" />
      <div className="min-w-0 rounded-lg border border-border bg-card px-2.5 py-2.5 sm:px-3">
        <div className="flex min-w-0 flex-wrap items-start justify-between gap-x-3 gap-y-1.5">
          <div className="min-w-0">
            <h4 className="wrap-anywhere text-sm font-semibold leading-snug">{title}</h4>
            {startedAt != null && (
              <p className="mt-0.5 text-xs text-muted-foreground tabular-nums">
                Started{" "}
                <time dateTime={new Date(startedAt * 1000).toISOString()} title={formatDateTime(startedAt)}>
                  {CLOCK.format(startedAt * 1000)}
                </time>
              </p>
            )}
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
            <span className={cn(STAGE_CHIP, STAGE_TONE[tone])}>
              {missingClosure ? "No end recorded" : cancelling ? "Canceling" : STAGE_STATUS[stage.status]}
            </span>
            {duration != null && (
              <span className="inline-flex items-center gap-1 text-xs text-muted-foreground tabular-nums">
                <Timer className="size-3.5 shrink-0" aria-hidden="true" />
                <span>{active ? "Elapsed" : "Recorded duration"} · {formatDuration(duration)}</span>
              </span>
            )}
          </div>
        </div>
        {phases.length > 0 && running && (
          <p className="mt-2 wrap-anywhere text-xs text-muted-foreground">
            {!active && "Last recorded phase · "}
            {phases.join(" · ")}
          </p>
        )}
        {stage.models.length > 0 && (
          <ul className="mt-2 divide-y border-t">
            {stage.models.map((model) => (
              <ModelMeasurements key={`${model.provider}/${model.model}`} model={model} activity={running ? activity : "closed"} />
            ))}
          </ul>
        )}
        {issueCount > 0 && (
          <details className="group/issue mt-1 border-t pt-1 text-xs">
            <summary className="flex min-h-9 cursor-pointer list-none flex-wrap items-center gap-2 rounded-sm text-muted-foreground marker:content-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring motion-reduce:transition-none [&::-webkit-details-marker]:hidden">
              <ChevronDown className="size-3.5 shrink-0 transition-transform group-open/issue:rotate-180 motion-reduce:transition-none" aria-hidden="true" />
              {issueCount} {issueCount === 1 ? "issue" : "issues"} across attempts
            </summary>
            <ul className="space-y-1.5 pb-1 pl-2 text-muted-foreground">
              {issues.map((issue) => (
                <li key={`${issue.provider}/${issue.model}/${issue.cause}/${issue.result}`} className="flex flex-wrap gap-x-1.5">
                  <code className="break-all text-foreground" translate="no">{issue.model}</code>
                  <span className="wrap-anywhere">{issueLabels[issue.cause] ?? issue.label}</span>
                  <span className="tabular-nums">×{issue.count}</span>
                </li>
              ))}
            </ul>
          </details>
        )}
      </div>
    </li>
  )
}

export function AdvisoryJobTrace({ job, refresh, now }: { job: ReviewJobModel; refresh: number; now: number }) {
  const request = useRef<{ jobId: number; pending: Promise<ReviewAuditTrace | null> } | null>(null)
  const { data, error, loading } = useAsync(async () => {
    const jobId = job.id
    const current = request.current
    if (current?.jobId === jobId) return { jobId, trace: await current.pending }
    const pending = api.reviewJobTrace(jobId)
    request.current = { jobId, pending }
    try {
      return { jobId, trace: await pending }
    } finally {
      if (request.current?.pending === pending) request.current = null
    }
  }, [job.id, refresh])
  const trace = data?.jobId === job.id ? data.trace : null

  if (!trace) {
    const message = error
      ? "Couldn't load the trace. Select Refresh to try again."
      : loading
        ? "Loading trace…"
        : job.status === "pending" || job.status === "running"
          ? "The trace will appear when this attempt records its first stages."
          : "No trace was recorded for this review."
    return (
      <>
        <AuditFailure job={job} trace={null} />
        <section aria-label="Audit trace" className="rounded-lg border border-dashed px-3 py-4">
          <p className="wrap-anywhere text-sm text-muted-foreground" role={loading ? "status" : undefined}>
            {message}
          </p>
        </section>
      </>
    )
  }

  const previousAttempt = trace.attempt !== job.attempts || (job.status === "running" && trace.updated_at < job.updated_at)
  const openTrace = trace.finished_at == null && trace.status === "running"
  const activity = openTrace && !previousAttempt && (job.status === "running" || job.status === "cancelling")
    ? job.status
    : "closed"
  const missingClosure = openTrace && activity === "closed"
  const started = trace.stages
    .filter((stage) => stage.started_at != null || stage.models.length || stage.issues?.length)
    .sort((left, right) => (left.started_at ?? Infinity) - (right.started_at ?? Infinity))
  const withoutStart = trace.stages.filter((stage) => !started.includes(stage))
  const activeCount = activity === "running" ? started.filter((stage) => stage.status === "running").length : 0
  const hasPartialUsage = trace.stages.some((stage) => stage.models.some((model) => model.usage_reported && model.calls_with_usage < model.calls))
  const hasTokens = trace.stages.some((stage) => stage.models.some((model) => model.usage_reported))

  return (
    <section aria-label="Audit trace" className="min-w-0 space-y-3">
      <AuditFailure job={job} trace={previousAttempt ? null : trace} />
      <header className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="flex items-center gap-2 text-sm font-semibold">
            <Activity className="size-4 shrink-0 text-sky-800 dark:text-sky-300" aria-hidden="true" />
            Audit trace
          </h3>
          <p className="mt-1 wrap-anywhere text-xs text-muted-foreground">
            Attempt {trace.attempt}{trace.worker != null && ` · Worker ${trace.worker}`}
            {previousAttempt && " · Trace from a previous attempt"}
          </p>
        </div>
        <p className="max-w-full wrap-anywhere text-xs text-muted-foreground tabular-nums" title={formatDateTime(trace.updated_at)}>
          Last update {relativeTime(trace.updated_at, now).toLocaleLowerCase("en-US")}
        </p>
      </header>
      {missingClosure && (
        <p className="rounded-md border border-amber-600/30 bg-amber-600/10 px-3 py-2 text-xs text-amber-900 dark:text-amber-200">
          The last record has no end time. The measurements reflect that point in time.
        </p>
      )}
      {error && <p className="text-xs text-muted-foreground">Couldn't refresh. Showing the most recent data.</p>}
      {started.length > 0 && (
        <div className="min-w-0 space-y-2">
          <p className="text-xs text-muted-foreground">
            Stages are listed by start time and may overlap.
            {activeCount > 0 && ` ${activeCount} ${activeCount === 1 ? "active stage" : "active stages"}.`}
          </p>
          <ul className="relative min-w-0 space-y-2 before:absolute before:bottom-5 before:left-[4px] before:top-5 before:w-px before:bg-border">
            {started.map((stage) => <AuditStage key={stage.id} stage={stage} activity={activity} now={now} />)}
          </ul>
        </div>
      )}
      {withoutStart.length > 0 && (
        <section aria-label="Stages with no recorded start time" className="rounded-md border bg-muted/25 px-2.5 py-2">
          <h4 className="text-xs font-medium">Stages with no recorded start time</h4>
          <ul className="mt-1.5 flex min-w-0 flex-wrap gap-1.5">
            {withoutStart.map((stage) => (
              <li key={stage.id} className={cn(STAGE_CHIP, STAGE_TONE.quiet, "max-w-full wrap-anywhere rounded-md")}>
                {STAGE_NAME[stage.id] ?? stage.label} · {STAGE_STATUS[stage.status]}
              </li>
            ))}
          </ul>
        </section>
      )}
      {trace.stages.length === 0 && <p className="text-xs text-muted-foreground">No stages were recorded for this attempt.</p>}
      {hasTokens && (
        <p className="text-xs text-muted-foreground">
          CLI tools may report estimated token counts.{hasPartialUsage && " ≥ indicates a recorded minimum."}
        </p>
      )}
    </section>
  )
}
