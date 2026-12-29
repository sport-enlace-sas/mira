import { useEffect, useState } from "react"
import { ArrowLeft } from "lucide-react"
import { Link, useParams } from "react-router"

import { FindingVerificationProgress } from "@/components/finding-verification-progress"
import { Button } from "@/components/ui/button"
import type { FindingQueue, FindingQueueStatus } from "@/lib/api/types"
import { fetchJson, postJson } from "@/lib/api/http"
import { useAuth } from "@/lib/auth"
import { useAsync, useDocumentTitle } from "@/lib/hooks"

import { formatDateTime, formatDuration, TOKEN_FORMATTER } from "./advisory-format"

type CoverageStatus = "reviewed" | "ignored" | "pending" | "failed"

interface CoverageEntry {
  path: string
  status: CoverageStatus
  reason: string
  flow: string | null
  previous_path: string | null
}

interface ReviewMeasurement {
  models?: string[]
  calls?: number
  calls_with_usage?: number
  input_tokens?: number | null
  output_tokens?: number | null
  session_wait_ms?: number | null
  turn_wait_ms?: number | null
  estimated_request_tokens?: number
  cached_input_tokens?: number | null
  cache_measured_calls?: number
  inference_ms?: number | null
  observed_queue_ms?: number
  analysis_duration_ms?: number
  worker?: number | null
}

interface CoverageGroup extends ReviewMeasurement {
  reused?: boolean
  reused_from_sha?: string
  reused_from_job?: number
  input_digest?: string
  source_run_id?: string
  source_provider?: string
  source_model?: string
  id?: string | number
  flow?: string
  label?: string
  name?: string
  status?: string
  duration_ms?: number
  estimated_input_tokens?: number
  context_estimates?: {
    diff_budget: number
    code_context: number
    discussion: number
    instructions_and_rules: number
    deletions: number
  }
  findings?: number
  blocks?: { path: string; ranges: [number, number, number, number][] }[]
  reason?: string
}

interface RelatedReference {
  repository: string
  sha: string
  path: string
  kind?: string
  symbol?: string
  line?: number
}

interface FindingVerdict {
  stage: string
  observation?: string
  disposition?: "accepted" | "pending" | "discarded"
  title?: string
  publication_status?: string
  publication_reason?: string
  path: string
  line: number
  reason: string
  sources?: RelatedReference[]
  candidate_key?: string
  candidate_label?: string
  anchor?: RelatedReference
  historical_sources?: RelatedReference[]
  inspected_sources?: InspectedSource[]
  thread_delivery?: { status: string; url?: string; error?: string; linked?: boolean }
  thread_history?: {
    outcomes?: { pr_number: number; comment_id: number; closure: string; comparison: string }[]
  }
  queue_status?: FindingQueueStatus
  technical_block?: string
  attempt?: number
  next_attempt_at?: number
  error?: string
  question?: string
  history?: { attempt: number; outcome: string; error?: string; metrics: {
    duration_ms?: number; input_tokens?: number; output_tokens?: number; tokens_partial?: boolean
    queue_wait_ms?: number; session_elapsed_ms?: number; inference_ms?: number
    saved_pages?: number; reused_pages?: number; recovery_scheduled?: boolean
  } }[]
  highlights?: (RelatedReference & { quote: string })[]
}

const closureLabels: Record<string, string> = {
  open: "Open at review time",
  fixed: "Reported as fixed",
  intentional: "Closed as intentional",
  false_positive: "Reported as a false positive",
  unexplained: "Closed without an explanation",
  other: "Closed after discussion",
}

const comparisonLabels: Record<string, string> = {
  repeat: "Same issue",
  distinct: "Different issue",
  new_evidence: "New evidence",
  uncertain: "Unclear match",
}

export function DiscussionHistory({ item }: { item: FindingVerdict }) {
  const history = item.thread_history?.outcomes
  if (!history?.length) return null
  return (
    <details className="rounded-md border px-3 py-2 text-xs">
      <summary className="cursor-pointer font-medium">
        {item.thread_delivery?.linked ? "Existing conversation" : "Prior discussions checked"} · {history.length}
      </summary>
      <ul className="mt-2 space-y-1 text-muted-foreground">
        {history.map((row, index) => (
          <li key={index}>
            PR #{row.pr_number} · {closureLabels[row.closure] ?? "Unknown closure"} · {comparisonLabels[row.comparison] ?? "Unclear match"}
          </li>
        ))}
      </ul>
    </details>
  )
}

const priorStatuses = {
  still_present: "Still present",
  unverifiable: "Pending verification",
  outdated_or_moved: "Location changed",
  fixed_by_code: "Fixed in code",
  rejected_false_positive: "Dismissed",
  resolved_before_audit: "Resolved before this audit",
}

function relatedSourceUrl(reference: RelatedReference) {
  const { repository, sha, path, line } = reference
  const segments = path.split("/")
  if (!/^[A-Za-z0-9-]+\/[A-Za-z0-9_.-]+$/.test(repository) ||
      repository.endsWith("/.") || repository.endsWith("/..") ||
      !/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(sha) ||
      segments.some((segment) => !segment || segment === "." || segment === "..")) return null
  const encodedPath = segments.map(encodeURIComponent).join("/")
  return `https://github.com/${repository}/blob/${sha}/${encodedPath}${line ? "#L" + line : ""}`
}

interface InspectedSource extends RelatedReference {
  end_line?: number
  complete?: boolean
  read_ranges?: [number, number][]
}

export function InspectedUnits({ sources, platform }: { sources?: InspectedSource[]; platform?: string }) {
  const units = sources?.filter(ref => typeof ref.complete === "boolean" && ref.line && ref.end_line)
  if (!units?.length) return null
  return (
    <details className="text-xs">
      <summary className="cursor-pointer">Inspected tests and functions ({units.length})</summary>
      <ul className="mt-1 space-y-1">
        {units.map(ref => {
          const url = platform === "github" ? relatedSourceUrl(ref) : null
          const location = `${ref.path}:${ref.line}–${ref.end_line}`
          const ranges = ref.read_ranges?.map(([start, end]) => start === end ? start : `${start}–${end}`).join(", ")
          return <li key={`${ref.repository}@${ref.sha}:${location}`} className="break-words">
            {url ? <a className="underline" href={`${url}-L${ref.end_line}`} target="_blank" rel="noreferrer">{location}</a> : location}
            {" · "}{ref.kind}{" · "}{ref.complete ? "Read in full" : `Partial read${ranges ? " · Lines read " + ranges : ""}`}
          </li>
        })}
      </ul>
    </details>
  )
}

function EvidenceLinks({ sources, platform }: { sources?: RelatedReference[]; platform?: string }) {
  if (!sources?.length) return null
  return (
    <ul aria-label="Decision evidence" className="space-y-1">
      {sources.map((ref) => {
        const href = platform === "github" ? relatedSourceUrl(ref) : null
        const location = `${ref.repository}@${ref.sha.slice(0, 9)} · ${ref.path}${ref.line ? ":" + ref.line : ""}`
        return (
          <li className="break-all text-xs" key={location}>
            {href ? <a className="underline underline-offset-2" href={href} target="_blank" rel="noreferrer">{location}</a> : location}
          </li>
        )
      })}
    </ul>
  )
}

interface CoverageManifest {
  job_id?: number
  promotion_review?: {
    base_branch: string
    head_branch: string
    anchor_base_sha: string
    anchor_head_sha: string
    current_base_sha: string
    current_head_sha: string
    scope_changed: boolean
    anchor_unverified?: boolean
    anchor_inventory_available?: boolean
    added_paths: string[]
    removed_paths: string[]
  }
  strategy_revision?: string
  audit_generation?: number
  review_version?: string
  id: string
  repository: string
  platform?: string
  pr_number: number
  created_at: number
  base_sha: string
  head_sha: string
  merge_base_sha: string | null
  policy_digest: string | null
  complete: boolean
  inventory_complete: boolean
  files: CoverageEntry[]
  groups: CoverageGroup[]
  related_context: RelatedReference[]
  verification_pending?: boolean
  finding_queue?: FindingQueue
  validation?: { kind: string; original_manifest_id: string; app_revision: string; reused_review_batches: number }
  technical_verdict?: { score: number; reason: string; counts: { new: number; prior: number; pending: number; discarded: number } }
  finding_verification?: {
    status: string
    sources?: RelatedReference[]
    verdicts: FindingVerdict[]
    prior_findings?: { thread_id: string; path: string; line: number; title: string; status: keyof typeof priorStatuses; reason: string; sources?: RelatedReference[] }[]
  } | null
  findings?: { path: string; line: number; severity: string; title: string; body: string }[]
  related_pending?: number
  metrics: ReviewMeasurement | null
  estimate: { message?: string } | null
}

const LABELS: Record<CoverageStatus, string> = {
  reviewed: "Reviewed files",
  ignored: "Ignored files",
  pending: "Pending files",
  failed: "Files with errors",
}

function linesLabel(start: number, count: number) {
  if (count === 0) return "no lines"
  return count === 1 ? String(start) : `${start}–${start + count - 1}`
}

function Usage({ measurement }: { measurement: ReviewMeasurement }) {
  if (measurement.input_tokens == null && measurement.output_tokens == null) return null
  const tokens = (measurement.input_tokens ?? 0) + (measurement.output_tokens ?? 0)
  const partial = (measurement.calls_with_usage ?? 0) < (measurement.calls ?? 0)
  return (
    <span>
      {TOKEN_FORMATTER.format(tokens)} tokens
      {partial && ` · Usage reported for ${measurement.calls_with_usage} of ${measurement.calls} calls`}
    </span>
  )
}

export function CoveragePaths({ rows, status }: { rows: CoverageEntry[]; status: CoverageStatus }) {
  if (!rows.length) return null
  return (
    <details className="rounded-lg border bg-card p-3" open={status === "pending" || status === "failed"}>
      <summary className="cursor-pointer font-medium">{LABELS[status]} ({rows.length})</summary>
      <ul className="mt-2 divide-y text-sm">
        {rows.map((row) => (
          <li key={row.path} className="flex flex-wrap gap-x-3 gap-y-1 py-1.5">
            <code className="break-all">{row.path}</code>
            {row.reason && <span className="text-muted-foreground">{row.reason}</span>}
            {row.flow && <span className="text-muted-foreground">Flow {row.flow}</span>}
            {row.previous_path && <span className="break-all text-muted-foreground">Previously {row.previous_path}</span>}
          </li>
        ))}
      </ul>
    </details>
  )
}

export function ReleaseScope({ manifest, admin }: { manifest: CoverageManifest; admin: boolean }) {
  const [state, setState] = useState<"idle" | "saving" | "queued" | "error">("idle")
  const promotion = manifest.promotion_review
  if (!promotion?.head_branch || !promotion.base_branch) return null
  const { base_sha, head_sha } = manifest
  const queue = manifest.finding_queue
  const pending = queue && (queue.counts.queued || queue.counts.running || queue.threads_pending ||
    queue.published_generation < queue.generation)
  const canPin = admin && !pending && !promotion.anchor_unverified && promotion.scope_changed && manifest.platform === "github" &&
    !!manifest.job_id && !manifest.validation && manifest.inventory_complete &&
    promotion.current_base_sha === base_sha && promotion.current_head_sha === head_sha

  async function pin() {
    if (!canPin || state === "saving" || state === "queued") return
    if (!window.confirm([
      `Replace the pinned release for ${manifest.repository} #${manifest.pr_number}?`,
      `Base SHA  ${base_sha}`, `Head SHA  ${head_sha}`,
      "MIRA will queue a full re-audit. This action does not approve or merge the PR.",
    ].join("\n"))) return
    setState("saving")
    try {
      await postJson(`/api/review-coverage/${encodeURIComponent(manifest.id)}/pin-release`, { base_sha, head_sha })
      setState("queued")
    } catch {
      setState("error")
    }
  }

  return (
    <section className="space-y-2 rounded-lg border bg-card p-3 text-sm" aria-labelledby="release-scope">
      <h2 id="release-scope" className="font-semibold">
        Release scope · {promotion.head_branch} → {promotion.base_branch}
      </h2>
      <p>{promotion.anchor_unverified ? "The pinned release could not be verified." : promotion.scope_changed ? "The reviewed commits differ from the pinned release." : "The reviewed commits match the pinned release."}</p>
      <dl className="grid gap-x-4 gap-y-1 sm:grid-cols-[auto_minmax(0,1fr)]">
        {!promotion.anchor_unverified && <>
        <dt>Pinned base at review</dt><dd className="break-all font-mono">{promotion.anchor_base_sha}</dd>
        <dt>Pinned head at review</dt><dd className="break-all font-mono">{promotion.anchor_head_sha}</dd>
        </>}
        {(promotion.anchor_unverified || promotion.scope_changed) && <>
          <dt>Reviewed base</dt><dd className="break-all font-mono">{promotion.current_base_sha}</dd>
          <dt>Reviewed head</dt><dd className="break-all font-mono">{promotion.current_head_sha}</dd>
        </>}
      </dl>
      {promotion.scope_changed && promotion.anchor_inventory_available === false &&
        <p>The original inventory is unavailable. Compare both commits before pinning.</p>}
      {promotion.scope_changed && promotion.anchor_inventory_available !== false && (
        <details>
          <summary className="cursor-pointer">Paths added ({promotion.added_paths.length}) and removed ({promotion.removed_paths.length})</summary>
          <ul className="mt-2 space-y-1 break-all font-mono text-xs">
            {promotion.added_paths.map(path => <li key={path}>+ {path}</li>)}
            {promotion.removed_paths.map(path => <li key={path}>− {path}</li>)}
          </ul>
        </details>
      )}
      {admin && promotion.scope_changed && !!pending &&
        <p role="status">Wait for verification and publication to finish before pinning.</p>}
      {canPin && state !== "queued" && (
        <Button type="button" variant="outline" disabled={state === "saving"} onClick={() => void pin()}>
          {state === "saving" ? "Checking release…" : "Pin current release and re-audit"}
        </Button>
      )}
      {state === "queued" && <p role="status">Release pinned. A full re-audit is queued.</p>}
      {state === "error" && <p role="alert" className="text-destructive">Couldn’t confirm this release. Check the latest PR review before retrying.</p>}
    </section>
  )
}

export function ReviewCoveragePage() {
  const { user } = useAuth()
  const { reportId = "" } = useParams<{ reportId: string }>()
  const endpoint = "/api/review-coverage/" + encodeURIComponent(reportId)
  const [refresh, setRefresh] = useState(0)
  const { data, loading, error } = useAsync(() => fetchJson<CoverageManifest>(endpoint), [endpoint, refresh])
  const manifest = data?.id === reportId ? data : null
  const queue = manifest?.finding_queue
  const pending = queue && (queue.counts.queued > 0 || queue.counts.running > 0 ||
    (queue.has_github_target && (queue.generation > queue.published_generation || (queue.threads_pending ?? 0) > 0)))
  useEffect(() => {
    if (!pending) return
    const timer = window.setInterval(() => setRefresh((value) => value + 1), 10000)
    return () => window.clearInterval(timer)
  }, [pending])
  useDocumentTitle("Review coverage")

  return (
    <section className="mx-auto max-w-5xl space-y-4 p-3 sm:p-6">
      <Link to="/advisory-jobs" className="inline-flex items-center gap-2 text-sm font-medium hover:underline">
        <ArrowLeft className="size-4" aria-hidden="true" /> PR reviews
      </Link>
      <h1 className="text-xl font-semibold">Review coverage</h1>
      {loading && !manifest && <p role="status">Loading coverage…</p>}
      {error && <p role="alert" className="text-destructive">Couldn't load the manifest.</p>}
      {manifest && (
        <>
          <div className="space-y-2 rounded-lg border bg-card p-3">
            <p className="font-medium">
              {manifest.repository} #{manifest.pr_number}
              {manifest.review_version && <span title={manifest.strategy_revision}> · MIRA {manifest.review_version.toUpperCase()}</span>}
              {!!manifest.audit_generation && <span> · Manual audit {manifest.audit_generation}</span>}
              {!manifest.review_version && manifest.strategy_revision === "bounded" && " · Protected batches"}
              {!manifest.review_version && manifest.strategy_revision === "v4" && " · Strategy revision v4"}
            </p>
            {manifest.validation?.kind === "historical_replay" && (
              <p className="text-sm">
                Retrospective validation with MIRA <code>{manifest.validation.app_revision.slice(0, 12)}</code>
                {" · "}{manifest.validation.reused_review_batches} review batches reused.
                { /^[a-f0-9]{32}$/.test(manifest.validation.original_manifest_id) && (
                  <> <Link className="underline underline-offset-2" to={`/advisory-jobs/coverage/${manifest.validation.original_manifest_id}`}>View the original audit</Link></>
                )}
              </p>
            )}
            <p className="text-sm">{manifest.complete ? "File coverage complete" : "File coverage incomplete"} · {formatDateTime(manifest.created_at)}</p>
            {queue && <FindingVerificationProgress queue={queue} />}
            {queue && (queue.counts.confirmed > 0 || queue.counts.inconclusive > (queue.technical_blocks ?? 0)) && (
              <p className="text-sm">MIRA links repeated findings to existing conversations when it can verify the match. New issues and questions get their own threads.</p>
            )}
            {manifest.technical_verdict && (
              <div className="space-y-1 rounded-md border px-3 py-2 text-sm">
                <p className="font-medium">Technical approval confidence · {manifest.technical_verdict.score}/5</p>
                <p>{manifest.technical_verdict.reason}</p>
                <p className="text-muted-foreground">
                  New {manifest.technical_verdict.counts.new} · Prior findings needing attention {manifest.technical_verdict.counts.prior}
                  {" · "}{queue ? "Unresolved evidence" : "Pending verification"} {manifest.technical_verdict.counts.pending} · Dismissed {manifest.technical_verdict.counts.discarded}
                </p>
              </div>
            )}
            {!manifest.inventory_complete && <p className="text-sm">The change inventory is incomplete.</p>}
            <dl className="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-[auto_minmax(0,1fr)]">
              <dt>Audited SHA</dt><dd className="break-all font-mono">{manifest.head_sha}</dd>
              <dt>Base SHA</dt><dd className="break-all font-mono">{manifest.base_sha}</dd>
              {manifest.merge_base_sha && <><dt>Merge base</dt><dd className="break-all font-mono">{manifest.merge_base_sha}</dd></>}
              {manifest.policy_digest && <><dt>Policy digest</dt><dd className="break-all font-mono">{manifest.policy_digest}</dd></>}
            </dl>
            {manifest.estimate?.message && <p className="text-sm">{manifest.estimate.message}</p>}
            {manifest.metrics && (
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-muted-foreground">
                {manifest.metrics.worker != null && <span>Worker {manifest.metrics.worker}</span>}
                {manifest.metrics.observed_queue_ms != null && <span>Observed wait {formatDuration(manifest.metrics.observed_queue_ms)}</span>}
                {manifest.metrics.analysis_duration_ms != null && <span>Analysis duration {formatDuration(manifest.metrics.analysis_duration_ms)}</span>}
                <Usage measurement={manifest.metrics} />
              </div>
            )}
            <a href={endpoint} className="text-sm underline">View JSON manifest</a>
          </div>
          {manifest.promotion_review && <ReleaseScope key={manifest.id} manifest={manifest} admin={!!user?.is_admin} />}
          {manifest.groups.length > 0 && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">Batches by flow ({manifest.groups.length})</summary>
              <ul className="mt-2 divide-y text-sm">
                {manifest.groups.map((group, index) => (
                  <li key={group.id ?? index} className="flex flex-wrap gap-x-3 gap-y-1 py-1.5">
                    <span className="font-medium">{group.label || group.name || group.flow || group.id}</span>
                    {group.reused && (
                      <span className="break-all text-muted-foreground" title={group.input_digest}>
                        {group.reused_from_sha
                          ? `Reused from ${group.reused_from_sha.slice(0, 10)} · Job ${group.reused_from_job}`
                          : "Resumed at this SHA"}
                      </span>
                    )}
                    <span className="text-muted-foreground">Batch {index + 1}</span>
                    {group.status === "reviewed" && <span>Reviewed</span>}
                    {group.status === "failed" && <span>Failed</span>}
                    {group.reused && group.source_model
                      ? <span title={[group.source_provider, group.source_run_id].filter(Boolean).join(" · ")}>Original model · {group.source_model}</span>
                      : group.models?.length ? <span>{group.models.join(", ")}</span> : null}
                    {group.duration_ms != null && <span>{formatDuration(group.duration_ms)}</span>}
                    <Usage measurement={group} />
                    {group.input_tokens == null && group.output_tokens == null && group.estimated_input_tokens != null && (
                      <span>{TOKEN_FORMATTER.format(group.estimated_input_tokens)} estimated input tokens</span>
                    )}
                    {group.findings != null && <span>{group.findings} findings</span>}
                    {group.reason && <span className="text-muted-foreground">{group.reason}</span>}
                    {group.session_wait_ms != null && <span>AI wait {formatDuration(group.session_wait_ms)}</span>}
                    {group.inference_ms != null && <span>Inference {formatDuration(group.inference_ms)}</span>}
                    {group.context_estimates?.diff_budget != null && (
                      <details className="basis-full rounded border px-3 py-2">
                        <summary className="cursor-pointer">AI context and usage</summary>
                        <div className="mt-2 grid gap-1 sm:grid-cols-2">
                          <span>Estimated diff · {TOKEN_FORMATTER.format(group.context_estimates.diff_budget)} tokens</span>
                          <span>Deleted files · {group.context_estimates.deletions}</span>
                          <span>Code context · {TOKEN_FORMATTER.format(group.context_estimates.code_context)}</span>
                          <span>Discussion · {TOKEN_FORMATTER.format(group.context_estimates.discussion)}</span>
                          <span>Instructions and rules · {TOKEN_FORMATTER.format(group.context_estimates.instructions_and_rules)}</span>
                          {!!group.estimated_request_tokens && <span>Estimated request · {TOKEN_FORMATTER.format(group.estimated_request_tokens)}</span>}
                          <span>Cached input tokens · {group.cached_input_tokens == null ? "Not measured" : TOKEN_FORMATTER.format(group.cached_input_tokens)}</span>
                          {group.turn_wait_ms != null && <span>Turn wait · {formatDuration(group.turn_wait_ms)}</span>}
                        </div>
                        <p className="mt-1 text-muted-foreground">Estimates for individual components may differ from actual provider usage.</p>
                      </details>
                    )}
                    {!!group.blocks?.length && (
                      <details className="basis-full rounded border px-3 py-2">
                        <summary className="cursor-pointer">Files and lines in this batch ({group.blocks.length})</summary>
                        <ul className="mt-2 space-y-2">
                          {group.blocks.map((block) => (
                            <li key={block.path}>
                              <code className="break-all text-xs">{block.path}</code>
                              {block.ranges.map(([oldLine, oldCount, newLine, newCount], offset) => (
                                <div key={offset} className="text-xs text-muted-foreground">
                                  Base {linesLabel(oldLine, oldCount)} · change {linesLabel(newLine, newCount)}
                                </div>
                              ))}
                            </li>
                          ))}
                        </ul>
                      </details>
                    )}
                  </li>
                ))}
              </ul>
            </details>
          )}
          {!!manifest.finding_verification?.verdicts?.length && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">
                Finding verification ({manifest.finding_verification.verdicts.length})
              </summary>
              <p className="my-2 text-sm text-muted-foreground">
                {manifest.finding_verification.sources?.length ?? 0} change-specific references.
                {manifest.finding_verification.status === "partial" && " Search incomplete."}
              </p>
              <ul className="divide-y text-sm">
                {manifest.finding_verification.verdicts.map((item, index) => {
                  const disposition = item.disposition ?? (item.stage === "self_critique_verified" ? "accepted" : "pending")
                  const queueLabels = { queued: item.error && item.next_attempt_at ? "Retry scheduled" : "Queued", running: "In progress",
                    confirmed: "Confirmed finding", rejected: "Dismissed", inconclusive: item.technical_block ? "Technical block" : "Review question" }
                  const label = item.queue_status ? queueLabels[item.queue_status] : item.publication_status === "unanchorable"
                    ? "Verified · inline publication pending"
                    : { accepted: "Verified", pending: "Pending", discarded: "Dismissed" }[disposition]
                  const location = item.anchor ?? { repository: manifest.repository, sha: manifest.head_sha, path: item.path, line: item.line }
                  const anchor = item.queue_status && manifest.platform === "github" ? relatedSourceUrl(location) : null
                  return (
                    <li className="space-y-1.5 break-words py-2" key={item.candidate_key ?? index}>
                      <p><strong>{label}</strong>{item.title && ` · ${item.candidate_label ?? item.title}`}</p>
                      <code className="block break-all text-xs text-muted-foreground">
                        {anchor
                          ? <a className="underline" href={anchor}
                               target="_blank" rel="noreferrer">{location.sha === manifest.base_sha && location.sha !== manifest.head_sha ? "Historical base · " : ""}{location.path}:{location.line}</a>
                          : <>{item.path}:{item.line}</>}
                      </code>
                      {item.observation && item.queue_status !== "rejected" && <p>{item.observation}</p>}
                      <p>{item.reason}</p>
                      {item.question && <p className="font-medium">{item.question}</p>}
                      <DiscussionHistory item={item} />
                      {item.thread_delivery?.url
                        ? <a className="underline" href={item.thread_delivery.url} target="_blank" rel="noreferrer">Open GitHub conversation</a>
                        : item.thread_delivery && <p className="text-xs text-muted-foreground">
                          {item.thread_delivery.status === "superseded" ? "The PR moved on before this conversation opened."
                            : item.thread_delivery.error ? "GitHub conversation delivery will retry." : "GitHub conversation pending."}
                        </p>}
                      {item.queue_status && <p className="text-xs text-muted-foreground">
                        {item.attempt ? `Attempt ${item.attempt}` : "Awaiting first attempt"}
                        {item.error && item.queue_status === "queued" ? " · Technical retry scheduled" : ""}
                      </p>}
                      {item.highlights?.map(ref => (
                        <pre className="overflow-x-auto rounded bg-muted p-2 text-xs" key={ref.path + ref.line}>
                          <code>{ref.sha === manifest.base_sha && ref.sha !== manifest.head_sha ? "Historical base · " : ""}{ref.path}:{ref.line}{"\n"}{ref.quote}</code>
                        </pre>
                      ))}
                      {!!item.history?.length && <details className="mt-1 text-xs">
                        <summary className="cursor-pointer">Verification attempts ({item.history.length})</summary>
                        <ul className="mt-1 space-y-1">{item.history.map(attempt => (
                          <li key={attempt.attempt}>Attempt {attempt.attempt} · {attempt.outcome}
                            {attempt.error ? ` · ${attempt.error}` : ""}
                            {attempt.metrics.duration_ms != null ? ` · ${formatDuration(attempt.metrics.duration_ms)}` : ""}
                            {attempt.metrics.queue_wait_ms != null ? ` · Queue ${formatDuration(attempt.metrics.queue_wait_ms)}` : ""}
                            {attempt.metrics.session_elapsed_ms != null ? ` · Session wait ${formatDuration(attempt.metrics.session_elapsed_ms)}` : ""}
                            {attempt.metrics.inference_ms != null ? ` · Inference share ${formatDuration(attempt.metrics.inference_ms)}` : ""}
                            {attempt.metrics.saved_pages ? ` · Pages saved ${attempt.metrics.saved_pages}` : ""}
                            {attempt.metrics.reused_pages ? ` · Pages reused ${attempt.metrics.reused_pages}` : ""}
                            {attempt.metrics.recovery_scheduled ? " · Checkpoint recovery scheduled" : ""}
                            {attempt.metrics.input_tokens != null || attempt.metrics.output_tokens != null
                              ? ` · ${attempt.metrics.tokens_partial ? "≥ " : ""}${TOKEN_FORMATTER.format((attempt.metrics.input_tokens ?? 0) + (attempt.metrics.output_tokens ?? 0))} tokens` : ""}
                          </li>
                        ))}</ul>
                      </details>}
                      {item.publication_reason && <p>{item.publication_reason}</p>}
                      <EvidenceLinks sources={item.sources} platform={manifest.platform} />
                      <InspectedUnits sources={item.inspected_sources} platform={manifest.platform} />
                      {!!item.historical_sources?.length && <details className="text-xs">
                        <summary className="cursor-pointer">Historical base evidence</summary>
                        <EvidenceLinks sources={item.historical_sources} platform={manifest.platform} />
                      </details>}
                    </li>
                  )
                })}
              </ul>
            </details>
          )}
          {!!manifest.finding_verification?.prior_findings?.length && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">Follow-up on previous threads ({manifest.finding_verification.prior_findings.length})</summary>
              <ul className="mt-2 divide-y text-sm">
                {manifest.finding_verification.prior_findings.map((item) => (
                  <li className="space-y-1 break-words py-2" key={item.thread_id}>
                    <p><strong>{priorStatuses[item.status] ?? item.status}</strong>{item.title && ` · ${item.title}`}</p>
                    <code className="block break-all text-xs text-muted-foreground">{item.path}{item.line ? ":" + item.line : ""}</code>
                    {item.reason && <p>{item.reason}</p>}
                    <EvidenceLinks sources={item.sources} platform={manifest.platform} />
                  </li>
                ))}
              </ul>
            </details>
          )}
          {manifest.related_context?.length > 0 && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">Consumers and tests checked ({manifest.related_context.length})</summary>
              <ul className="mt-2 divide-y text-sm">
                {manifest.related_context.map((reference) => {
                  const source = manifest.platform === "github" ? relatedSourceUrl(reference) : null
                  const anchor = reference.path + (reference.line ? ":" + reference.line : "")
                  const kind = reference.kind === "test" ? "Test" : reference.kind === "consumer" ? "Consumer" : null
                  return (
                    <li key={`${reference.repository}/${reference.sha}/${reference.path}/${reference.line ?? ""}/${reference.symbol ?? ""}`} className="space-y-1 py-1.5">
                      <p className="break-all font-medium">
                        {reference.repository}{kind && <span className="ml-2 text-xs font-normal text-muted-foreground">{kind}</span>}
                      </p>
                      {reference.kind === "pending" ? (
                        <p className="text-muted-foreground">Consumer coverage pending{reference.sha ? " · " + reference.sha : ""}</p>
                      ) : (
                        <>
                          <code className="block break-all">
                            {source
                              ? <a href={source} target="_blank" rel="noreferrer" className="underline underline-offset-2">{anchor}</a>
                              : anchor}
                            {" · "}{reference.sha}
                          </code>
                          {reference.symbol && <p className="break-all text-xs text-muted-foreground">{reference.symbol}</p>}
                        </>
                      )}
                    </li>
                  )
                })}
              </ul>
            </details>
          )}
          {manifest.verification_pending && !queue && <p role="status">Finding verification is pending.</p>}
          {Boolean(manifest.findings?.length) && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">Findings for this revision ({manifest.findings?.length})</summary>
              <ul className="mt-2 space-y-3">
                {manifest.findings?.map((finding, index) => (
                  <li key={index} className="border-t pt-2 text-sm">
                    <div className="break-words font-medium">{finding.title}</div>
                    <code className="break-all text-xs">{finding.path} · line {finding.line} · {finding.severity}</code>
                    <p className="mt-1 whitespace-pre-wrap break-words">{finding.body}</p>
                  </li>
                ))}
              </ul>
            </details>
          )}
          {(Object.keys(LABELS) as CoverageStatus[]).map((status) => (
            <CoveragePaths key={status} status={status} rows={manifest.files.filter((row) => row.status === status)} />
          ))}
        </>
      )}
    </section>
  )
}
