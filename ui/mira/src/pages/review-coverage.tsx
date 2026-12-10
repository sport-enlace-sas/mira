import { ArrowLeft } from "lucide-react"
import { Link, useParams } from "react-router"

import { fetchJson } from "@/lib/api/http"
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
  kind?: "pending" | "consumer" | "test"
  symbol?: string
  line?: number
}

interface FindingVerdict {
  stage: string
  disposition?: "accepted" | "pending" | "discarded"
  title?: string
  publication_status?: string
  publication_reason?: string
  path: string
  line: number
  reason: string
  sources?: RelatedReference[]
}

const priorStatuses = {
  still_present: "Sigue presente",
  unverifiable: "Pendiente de verificar",
  outdated_or_moved: "Ubicación cambiada",
  fixed_by_code: "Corregido en el código",
  rejected_false_positive: "Descartado",
  resolved_before_audit: "Resuelto antes de la auditoría",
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

function EvidenceLinks({ sources, platform }: { sources?: RelatedReference[]; platform?: string }) {
  if (!sources?.length) return null
  return (
    <ul aria-label="Evidencia de la decisión" className="space-y-1">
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
  strategy_revision?: string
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
  reviewed: "Archivos analizados",
  ignored: "Archivos ignorados",
  pending: "Archivos pendientes",
  failed: "Archivos con fallos",
}

function linesLabel(start: number, count: number) {
  if (count === 0) return "sin líneas"
  return count === 1 ? String(start) : `${start}–${start + count - 1}`
}

function Usage({ measurement }: { measurement: ReviewMeasurement }) {
  if (measurement.input_tokens == null && measurement.output_tokens == null) return null
  const tokens = (measurement.input_tokens ?? 0) + (measurement.output_tokens ?? 0)
  const partial = (measurement.calls_with_usage ?? 0) < (measurement.calls ?? 0)
  return (
    <span>
      {TOKEN_FORMATTER.format(tokens)} tokens
      {partial && ` · Uso de ${measurement.calls_with_usage} de ${measurement.calls} llamadas`}
    </span>
  )
}

function CoveragePaths({ rows, status }: { rows: CoverageEntry[]; status: CoverageStatus }) {
  if (!rows.length && (status === "pending" || status === "failed")) return null
  return (
    <details className="rounded-lg border bg-card p-3" open={status === "pending" || status === "failed"}>
      <summary className="cursor-pointer font-medium">{LABELS[status]} ({rows.length})</summary>
      {rows.length ? (
        <ul className="mt-2 divide-y text-sm">
          {rows.map((row) => (
            <li key={row.path} className="flex flex-wrap gap-x-3 gap-y-1 py-1.5">
              <code className="break-all">{row.path}</code>
              {row.reason && <span className="text-muted-foreground">{row.reason}</span>}
              {row.flow && <span className="text-muted-foreground">Flujo {row.flow}</span>}
              {row.previous_path && <span className="break-all text-muted-foreground">Anteriormente {row.previous_path}</span>}
            </li>
          ))}
        </ul>
      ) : <p className="mt-2 text-sm text-muted-foreground">Sin archivos en esta categoría.</p>}
    </details>
  )
}

export function ReviewCoveragePage() {
  const { reportId = "" } = useParams<{ reportId: string }>()
  const endpoint = "/api/review-coverage/" + encodeURIComponent(reportId)
  const { data, loading, error } = useAsync(() => fetchJson<CoverageManifest>(endpoint), [endpoint])
  const manifest = data?.id === reportId ? data : null
  useDocumentTitle("Cobertura de revisión")

  return (
    <section className="mx-auto max-w-5xl space-y-4 p-3 sm:p-6">
      <Link to="/advisory-jobs" className="inline-flex items-center gap-2 text-sm font-medium hover:underline">
        <ArrowLeft className="size-4" aria-hidden="true" /> Revisiones de PR
      </Link>
      <h1 className="text-xl font-semibold">Cobertura de revisión</h1>
      {loading && !manifest && <p role="status">Cargando cobertura…</p>}
      {error && <p role="alert" className="text-destructive">No se pudo cargar el manifiesto.</p>}
      {manifest && (
        <>
          <div className="space-y-2 rounded-lg border bg-card p-3">
            <p className="font-medium">{manifest.repository} #{manifest.pr_number}{manifest.strategy_revision === "v4" ? " · V4" : manifest.strategy_revision === "bounded" ? " · Lotes protegidos" : ""}</p>
            {manifest.validation?.kind === "historical_replay" && (
              <p className="text-sm">
                Validación retrospectiva con MIRA <code>{manifest.validation.app_revision.slice(0, 12)}</code>
                {" · "}{manifest.validation.reused_review_batches} lotes de revisión reutilizados.
                { /^[a-f0-9]{32}$/.test(manifest.validation.original_manifest_id) && (
                  <> <Link className="underline underline-offset-2" to={`/advisory-jobs/coverage/${manifest.validation.original_manifest_id}`}>Ver la auditoría original</Link></>
                )}
              </p>
            )}
            <p className="text-sm">{manifest.complete ? "Cobertura completa" : "Cobertura incompleta"} · {formatDateTime(manifest.created_at)}</p>
            {manifest.technical_verdict && (
              <div className="space-y-1 rounded-md border px-3 py-2 text-sm">
                <p className="font-medium">Certeza de aprobación · {manifest.technical_verdict.score}/5</p>
                <p>{manifest.technical_verdict.reason}</p>
                <p className="text-muted-foreground">
                  Nuevos {manifest.technical_verdict.counts.new} · Previos abiertos {manifest.technical_verdict.counts.prior}
                  {" · "}Pendientes de verificar {manifest.technical_verdict.counts.pending} · Descartados {manifest.technical_verdict.counts.discarded}
                </p>
              </div>
            )}
            {!manifest.inventory_complete && <p className="text-sm">El inventario de cambios quedó incompleto.</p>}
            <dl className="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-[auto_minmax(0,1fr)]">
              <dt>SHA auditado</dt><dd className="break-all font-mono">{manifest.head_sha}</dd>
              <dt>SHA de base</dt><dd className="break-all font-mono">{manifest.base_sha}</dd>
              {manifest.merge_base_sha && <><dt>Ancestro común</dt><dd className="break-all font-mono">{manifest.merge_base_sha}</dd></>}
              {manifest.policy_digest && <><dt>Huella de la política</dt><dd className="break-all font-mono">{manifest.policy_digest}</dd></>}
            </dl>
            {manifest.estimate?.message && <p className="text-sm">{manifest.estimate.message}</p>}
            {manifest.metrics && (
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-muted-foreground">
                {manifest.metrics.worker != null && <span>Worker {manifest.metrics.worker}</span>}
                {manifest.metrics.observed_queue_ms != null && <span>Espera observada {formatDuration(manifest.metrics.observed_queue_ms)}</span>}
                {manifest.metrics.analysis_duration_ms != null && <span>Duración del análisis {formatDuration(manifest.metrics.analysis_duration_ms)}</span>}
                <Usage measurement={manifest.metrics} />
              </div>
            )}
            <a href={endpoint} className="text-sm underline">Ver manifiesto JSON</a>
          </div>
          {manifest.groups.length > 0 && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">Lotes por flujo ({manifest.groups.length})</summary>
              <ul className="mt-2 divide-y text-sm">
                {manifest.groups.map((group, index) => (
                  <li key={group.id ?? index} className="flex flex-wrap gap-x-3 gap-y-1 py-1.5">
                    <span className="font-medium">{group.label || group.name || group.flow || group.id}</span>
                    {group.reused && (
                      <span className="break-all text-muted-foreground" title={group.input_digest}>
                        {group.reused_from_sha
                          ? `Reutilizado de ${group.reused_from_sha.slice(0, 10)} · Trabajo ${group.reused_from_job}`
                          : "Reanudado en este SHA"}
                      </span>
                    )}
                    <span className="text-muted-foreground">Lote {index + 1}</span>
                    {group.status === "reviewed" && <span>Revisado</span>}
                    {group.status === "failed" && <span>Fallido</span>}
                    {group.models?.length ? <span>{group.models.join(", ")}</span> : null}
                    {group.duration_ms != null && <span>{formatDuration(group.duration_ms)}</span>}
                    <Usage measurement={group} />
                    {group.input_tokens == null && group.output_tokens == null && group.estimated_input_tokens != null && (
                      <span>{TOKEN_FORMATTER.format(group.estimated_input_tokens)} tokens de entrada estimados</span>
                    )}
                    {group.findings != null && <span>{group.findings} hallazgos</span>}
                    {group.reason && <span className="text-muted-foreground">{group.reason}</span>}
                    {group.session_wait_ms != null && <span>Espera de IA {formatDuration(group.session_wait_ms)}</span>}
                    {group.inference_ms != null && <span>Inferencia {formatDuration(group.inference_ms)}</span>}
                    {group.context_estimates?.diff_budget != null && (
                      <details className="basis-full rounded border px-3 py-2">
                        <summary className="cursor-pointer">Contexto y consumo de IA</summary>
                        <div className="mt-2 grid gap-1 sm:grid-cols-2">
                          <span>Diff estimado · {TOKEN_FORMATTER.format(group.context_estimates.diff_budget)} tokens</span>
                          <span>Archivos eliminados · {group.context_estimates.deletions}</span>
                          <span>Contexto de código · {TOKEN_FORMATTER.format(group.context_estimates.code_context)}</span>
                          <span>Discusión · {TOKEN_FORMATTER.format(group.context_estimates.discussion)}</span>
                          <span>Instrucciones y reglas · {TOKEN_FORMATTER.format(group.context_estimates.instructions_and_rules)}</span>
                          {!!group.estimated_request_tokens && <span>Solicitud estimada · {TOKEN_FORMATTER.format(group.estimated_request_tokens)}</span>}
                          <span>Caché incluida en la entrada · {group.cached_input_tokens == null ? "Sin medición" : TOKEN_FORMATTER.format(group.cached_input_tokens)}</span>
                          {group.turn_wait_ms != null && <span>Espera del turno · {formatDuration(group.turn_wait_ms)}</span>}
                        </div>
                        <p className="mt-1 text-muted-foreground">Las estimaciones por componente pueden diferir del consumo real del proveedor.</p>
                      </details>
                    )}
                    {!!group.blocks?.length && (
                      <details className="basis-full rounded border px-3 py-2">
                        <summary className="cursor-pointer">Archivos y líneas de este lote ({group.blocks.length})</summary>
                        <ul className="mt-2 space-y-2">
                          {group.blocks.map((block) => (
                            <li key={block.path}>
                              <code className="break-all text-xs">{block.path}</code>
                              {block.ranges.map(([oldLine, oldCount, newLine, newCount], offset) => (
                                <div key={offset} className="text-xs text-muted-foreground">
                                  Base {linesLabel(oldLine, oldCount)} · cambio {linesLabel(newLine, newCount)}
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
                Verificación de hallazgos ({manifest.finding_verification.verdicts.length})
              </summary>
              <p className="my-2 text-sm text-muted-foreground">
                {manifest.finding_verification.sources?.length ?? 0} referencias específicas del cambio.
                {manifest.finding_verification.status === "partial" && " Búsqueda incompleta."}
              </p>
              <ul className="divide-y text-sm">
                {manifest.finding_verification.verdicts.map((item, index) => {
                  const disposition = item.disposition ?? (item.stage === "self_critique_verified" ? "accepted" : "pending")
                  const label = item.publication_status === "unanchorable"
                    ? "Verificado · Pendiente de publicar en la línea"
                    : { accepted: "Verificado", pending: "Pendiente", discarded: "Descartado" }[disposition]
                  return (
                    <li className="space-y-1.5 break-words py-2" key={index}>
                      <p><strong>{label}</strong>{item.title && ` · ${item.title}`}</p>
                      <code className="block break-all text-xs text-muted-foreground">{item.path}:{item.line}</code>
                      <p>{item.reason}</p>
                      {item.publication_reason && <p>{item.publication_reason}</p>}
                      <EvidenceLinks sources={item.sources} platform={manifest.platform} />
                    </li>
                  )
                })}
              </ul>
            </details>
          )}
          {!!manifest.finding_verification?.prior_findings?.length && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">Seguimiento de hilos previos ({manifest.finding_verification.prior_findings.length})</summary>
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
              <summary className="cursor-pointer font-medium">Consumidores y pruebas consultados ({manifest.related_context.length})</summary>
              <ul className="mt-2 divide-y text-sm">
                {manifest.related_context.map((reference) => {
                  const source = manifest.platform === "github" ? relatedSourceUrl(reference) : null
                  const anchor = reference.path + (reference.line ? ":" + reference.line : "")
                  const kind = reference.kind === "test" ? "Prueba" : reference.kind === "consumer" ? "Consumidor" : null
                  return (
                    <li key={`${reference.repository}/${reference.sha}/${reference.path}/${reference.line ?? ""}/${reference.symbol ?? ""}`} className="space-y-1 py-1.5">
                      <p className="break-all font-medium">
                        {reference.repository}{kind && <span className="ml-2 text-xs font-normal text-muted-foreground">{kind}</span>}
                      </p>
                      {reference.kind === "pending" ? (
                        <p className="text-muted-foreground">Cobertura de consumidor pendiente{reference.sha ? " · " + reference.sha : ""}</p>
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
          {manifest.verification_pending && <p role="status">La verificación de los hallazgos quedó pendiente.</p>}
          {Boolean(manifest.findings?.length) && (
            <details className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">Hallazgos de esta versión ({manifest.findings?.length})</summary>
              <ul className="mt-2 space-y-3">
                {manifest.findings?.map((finding, index) => (
                  <li key={index} className="border-t pt-2 text-sm">
                    <div className="break-words font-medium">{finding.title}</div>
                    <code className="break-all text-xs">{finding.path} · línea {finding.line} · {finding.severity}</code>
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
