import { FlaskConical, GitPullRequest, LoaderCircle, RotateCcw } from "lucide-react"
import { useRef, useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api"
import { useAsync } from "@/lib/hooks"

import { formatDuration } from "./advisory-format"

const TEST_STATUS: Record<string, string> = {
  IN_PROGRESS: "En ejecución",
  SUCCEEDED: "Exitosa",
  FAILED: "Fallida",
  FAULT: "Error del ejecutor",
  TIMED_OUT: "Tiempo agotado",
  STOPPED: "Detenida",
}

function errorDetail(error: unknown) {
  if (error instanceof Error) {
    const body = error.message.match(/^API error \d+: (.*)$/s)?.[1]
    if (body) {
      try {
        const detail = JSON.parse(body).detail
        if (typeof detail === "string") return detail
      } catch {
        // Fall through to the generic error when a proxy returned a non-JSON body.
      }
    }
  }
  return "No se pudo completar la solicitud. Inténtalo de nuevo."
}

export function ReviewContingency({ refresh, onChange }: { refresh: number; onChange: () => void }) {
  const [link, setLink] = useState("")
  const [suite, setSuite] = useState("")
  const [testsOpen, setTestsOpen] = useState(false)
  const [busy, setBusy] = useState<"audit" | "reaudit" | "tests" | null>(null)
  const requestId = useRef("")
  const { data, error } = useAsync(async () => testsOpen ? api.listTestRuns() : undefined, [refresh, testsOpen])

  async function submit(action: NonNullable<typeof busy>) {
    if (busy || !link.trim()) return
    setBusy(action)
    try {
      if (action === "tests") {
        requestId.current ||= crypto.randomUUID()
        await api.startTestRun(link.trim(), requestId.current, suite.trim())
        requestId.current = ""
        toast.success("Tests enviados al ejecutor interno")
      } else {
        const result = await api.queueManualReview(link.trim(), action === "reaudit")
        toast.success("Revisión en cola · " + result.head_sha.slice(0, 12))
      }
      onChange()
    } catch (failure) {
      toast.error(errorDetail(failure))
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="space-y-4 rounded-xl border bg-card p-3.5 sm:p-4" aria-labelledby="pr-manual-title">
      <h2 id="pr-manual-title" className="font-semibold">Revisión manual de PR</h2>
      <form className="space-y-2" onSubmit={(event) => { event.preventDefault(); void submit("audit") }}>
        <label htmlFor="manual-pr-link" className="text-sm font-medium">Enlace del PR</label>
        <Input
          id="manual-pr-link" type="url" required value={link} maxLength={1000} spellCheck={false}
          placeholder="https://github.com/organización/repositorio/pull/123"
          onChange={(event) => { setLink(event.target.value); requestId.current = "" }}
        />
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={!!busy || !link.trim()}>
            {busy === "audit" ? <LoaderCircle className="animate-spin" /> : <GitPullRequest />}
            Auditar
          </Button>
          <Button type="button" variant="outline" disabled={!!busy || !link.trim()}
            onClick={() => void submit("reaudit")}>
            {busy === "reaudit" ? <LoaderCircle className="animate-spin" /> : <RotateCcw />}
            Reauditar
          </Button>
        </div>
      </form>
      <details className="rounded-lg border px-3 py-2" onToggle={(event) => setTestsOpen(event.currentTarget.open)}>
        <summary className="cursor-pointer text-sm font-semibold">Tests internos de Gannar</summary>
        <div className="mt-3 space-y-3">
          {error && <p role="alert" className="text-sm text-destructive">No se pudo consultar el ejecutor.</p>}
          {!error && data && !data.enabled && (
            <p className="text-sm text-muted-foreground">El ejecutor interno está sin configurar.</p>
          )}
          {data?.enabled && (
            <>
              <div className="flex flex-wrap items-end gap-2">
                <div className="min-w-48 flex-1">
                  <label htmlFor="mira-ci-suite" className="text-sm font-medium">Suite (opcional)</label>
                  <Input id="mira-ci-suite" value={suite} spellCheck={false} maxLength={80}
                    placeholder="Todas las suites del PR"
                    onChange={(event) => { setSuite(event.target.value); requestId.current = "" }} />
                </div>
                <Button type="button" variant="outline" disabled={!!busy || !link.trim()}
                  onClick={() => void submit("tests")}>
                  {busy === "tests" ? <LoaderCircle className="animate-spin" /> : <FlaskConical />}
                  {busy === "tests" ? "Preparando código…" : "Ejecutar tests"}
                </Button>
              </div>
              {data.runs.length > 0 && (
                <ul className="divide-y rounded-lg border">
                  {data.runs.map((run) => (
                    <li key={run.id} className="flex flex-wrap items-center justify-between gap-2 p-2.5 text-sm">
                      <div className="min-w-0 space-y-0.5">
                        <div className="font-medium">PR #{run.number} · {run.suite || "Todas las suites"}</div>
                        <div className="break-all font-mono text-xs text-muted-foreground">
                          {run.head_sha.slice(0, 12)} · Base {run.base_sha.slice(0, 12)}
                          {run.tested_revision && " · Probado " + run.tested_revision.slice(0, 12)}
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <span>{TEST_STATUS[run.status] || run.status}</span>
                        {run.status === "IN_PROGRESS" && <span className="text-muted-foreground">{run.phase}</span>}
                        {run.duration_seconds != null && (
                          <span className="text-muted-foreground">{formatDuration(run.duration_seconds * 1000)}</span>
                        )}
                        {run.logs_url && (
                          <a href={run.logs_url} className="underline" target="_blank" rel="noreferrer">Ver logs</a>
                        )}
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </div>
      </details>
    </section>
  )
}
