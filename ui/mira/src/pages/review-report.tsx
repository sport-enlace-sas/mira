import { ArrowLeft } from "lucide-react"
import { useEffect, useId, useState } from "react"
import { Link, useParams } from "react-router"

import { fetchJson } from "@/lib/api/http"
import { useAsync, useDocumentTitle } from "@/lib/hooks"

const FLOW_LABELS: Record<string, string> = {
  payments: "Pagos",
  registration: "Registro",
  identity: "Identidad",
  authorization: "Autorización",
  affiliates: "Afiliados",
  reporting: "Reportes",
  infrastructure: "Infraestructura",
  "transactional-email": "Correo transaccional",
  sportsbook: "Apuestas deportivas",
  casino: "Casino",
  shared: "Cambios compartidos",
}

const FLOW_STATUS: Record<string, string> = {
  pending: "Pendiente",
  blocked: "Cobertura técnica pendiente",
  running: "En generación",
  retrying: "Reintento programado",
  completed: "Listo",
  not_applicable: "Sin flujo aplicable",
  failed: "Falló",
  cancelled: "Cancelado",
  partial: "Parcial",
  disabled: "Desactivado",
}

export function reportFlowLabel(id: string) {
  return FLOW_LABELS[id] ?? id.replace(/[-_]/g, " ")
}

export function reportFlowStatus(status: string) {
  return FLOW_STATUS[status] ?? status
}

interface NarrativeReport {
  repository: string
  pr_number: number
  head_sha: string
  base_sha: string
  status: string
  summary: string | null
  technical_diagram: string | null
  diagram_status: string | null
  publication?: string | null
  flows: {
    id: string
    status: string
    reason: string | null
    cases: { title: string; diagram: string }[]
  }[]
}

function Diagram({ source, title }: { source: string; title: string }) {
  const id = "miraDiagram" + useId().replace(/[^a-z0-9]/gi, "")
  const [url, setUrl] = useState("")
  const [error, setError] = useState(false)

  useEffect(() => {
    let cancelled = false
    let objectUrl = ""
    async function render() {
      try {
        const { default: mermaid } = await import("mermaid")
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: "strict",
          htmlLabels: false,
          suppressErrorRendering: true,
        })
        const { svg } = await mermaid.render(id, source)
        if (!cancelled) {
          objectUrl = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }))
          setUrl(objectUrl)
          setError(false)
        }
      } catch {
        if (!cancelled) setError(true)
      }
    }
    void render()
    return () => {
      cancelled = true
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [id, source])

  if (error) return <pre className="overflow-x-auto whitespace-pre-wrap text-xs">{source}</pre>
  return url
    ? <img className="max-h-[36rem] max-w-full rounded-md border bg-white p-2" src={url} alt={title} />
    : <p className="text-sm text-muted-foreground">Cargando diagrama…</p>
}

function DiagramDetails({ title, source }: { title: string; source: string }) {
  const [open, setOpen] = useState(false)
  return (
    <details className="rounded-md border px-3 py-2" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-sm font-medium">{title}</summary>
      {open && <div className="mt-3"><Diagram title={title} source={source} /></div>}
    </details>
  )
}

export function ReviewReportPage() {
  useDocumentTitle("Informe de revisión")
  const { jobId } = useParams()
  const [refresh, setRefresh] = useState(0)
  const { data: report, loading, error } = useAsync(
    () => fetchJson<NarrativeReport>(`/api/review-jobs/${encodeURIComponent(jobId ?? "")}/report`),
    [jobId, refresh],
  )
  const reportStatus = report?.status
  useEffect(() => {
    if (reportStatus !== "pending" && reportStatus !== "running" && reportStatus !== "retrying") return
    const timer = window.setInterval(() => setRefresh((count) => count + 1), 4000)
    return () => window.clearInterval(timer)
  }, [reportStatus])

  return (
    <section className="mx-auto max-w-5xl space-y-4 px-4 py-6 sm:px-6">
      <Link to="/advisory-jobs" className="inline-flex items-center gap-1.5 text-sm text-muted-foreground hover:underline">
        <ArrowLeft className="size-4" aria-hidden="true" />Volver a Advisory Jobs
      </Link>
      <h1 className="text-2xl font-semibold">Informe de revisión</h1>
      {loading && !report && <p className="text-sm text-muted-foreground">Cargando informe…</p>}
      {error && <p className="text-sm text-destructive">{error}</p>}
      {report && (
        <>
          <section className="space-y-2 rounded-lg border bg-card p-4">
            <p className="font-semibold">{report.repository} #{report.pr_number}</p>
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 text-sm">
              <dt>Base</dt><dd className="break-all font-mono">{report.base_sha}</dd>
              <dt>Head</dt><dd className="break-all font-mono">{report.head_sha}</dd>
              <dt>Estado</dt><dd>{reportFlowStatus(report.status)}</dd>
              {report.publication === "dashboard" && <><dt>Entrega</dt><dd>Advisory Jobs</dd></>}
            </dl>
            {report.summary && <p className="pt-1 text-sm">{report.summary}</p>}
          </section>
          {report.technical_diagram ? (
            <DiagramDetails title="Diagrama técnico" source={report.technical_diagram} />
          ) : report.diagram_status && (
            <p className="text-sm text-muted-foreground">Diagrama técnico · {reportFlowStatus(report.diagram_status)}</p>
          )}
          {report.flows.map((flow) => (
            <details key={flow.id} className="rounded-lg border bg-card p-3">
              <summary className="cursor-pointer font-medium">
                {reportFlowLabel(flow.id)} <span className="text-sm font-normal text-muted-foreground">· {reportFlowStatus(flow.status)}</span>
              </summary>
              {flow.reason && <p className="mt-2 text-sm text-muted-foreground">{flow.reason}</p>}
              {flow.cases.length > 0 && (
                <div className="mt-2 space-y-2">
                  {flow.cases.map((item, index) => (
                    <DiagramDetails key={index} title={item.title} source={item.diagram} />
                  ))}
                </div>
              )}
            </details>
          ))}
        </>
      )}
    </section>
  )
}
