import { useEffect, useState } from "react"
import { Loader2, RefreshCw } from "lucide-react"
import { Button } from "@/components/ui/button"
import { aiApi, type SessionUsage } from "@/lib/api/ai"

const number = new Intl.NumberFormat("es", { maximumFractionDigits: 2 })
const date = (seconds: number) => new Date(seconds * 1000).toLocaleString()

export function SessionUsagePanel({
  connectionId,
  credentialId,
}: {
  connectionId: string
  credentialId: string
}) {
  const [usage, setUsage] = useState<SessionUsage | null>(null)
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let stale = false
    let reading = false
    let timer: number
    async function read() {
      if (stale || reading || document.visibilityState !== "visible") return
      window.clearTimeout(timer)
      reading = true
      setLoading(true)
      let delay = 300_000
      try {
        const result = await aiApi.sessionUsage(connectionId, credentialId)
        if (stale) return
        setUsage(result)
        setFailed(false)
        if (result.status === "busy") delay = 30_000
        if (result.weekly?.resets_at) {
          delay = Math.min(
            delay,
            Math.max(1000, result.weekly.resets_at * 1000 - Date.now())
          )
        }
      } catch {
        if (stale) return
        setFailed(true)
        setUsage(null)
      } finally {
        reading = false
        if (!stale) {
          setLoading(false)
          timer = window.setTimeout(() => void read(), delay)
        }
      }
    }
    void Promise.resolve().then(read)
    document.addEventListener("visibilitychange", read)
    return () => {
      stale = true
      document.removeEventListener("visibilitychange", read)
      window.clearTimeout(timer)
    }
  }, [connectionId, credentialId, attempt])

  const tokens = usage?.mira_tokens
  const total =
    tokens &&
    (tokens.input !== null || tokens.output !== null || !tokens.attempts)
      ? number.format((tokens.input ?? 0) + (tokens.output ?? 0))
      : "Sin datos"
  const weekly = usage?.weekly
  const accountMessage =
    usage?.status === "api_key"
      ? "La conexión usa una clave API. El proveedor no informa el correo ni una cuota de suscripción."
      : usage?.status === "busy"
        ? "La sesión está ocupada. Se volverá a consultar en 30 segundos."
        : usage?.status === "partial" || usage?.status === "unavailable"
          ? "El proveedor no devolvió todos los datos de esta sesión."
          : null

  return (
    <section
      className="space-y-3 rounded-lg border bg-background p-3 sm:p-4"
      aria-label="Cuenta y consumo"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">Cuenta y consumo</h4>
        <Button
          size="sm"
          variant="ghost"
          disabled={loading}
          onClick={() => setAttempt((n) => n + 1)}
        >
          {loading ? (
            <Loader2 className="size-3.5 animate-spin" />
          ) : (
            <RefreshCw className="size-3.5" />
          )}
          Actualizar
        </Button>
      </div>
      {loading && !usage && (
        <p role="status" className="text-xs text-muted-foreground">
          Consultando la sesión…
        </p>
      )}
      {failed && (
        <p role="status" className="text-xs text-destructive">
          No se pudo consultar la sesión. Vuelve a intentarlo.
        </p>
      )}
      {usage && (
        <>
          <dl className="grid gap-4 text-sm sm:grid-cols-2">
            <div className="sm:col-span-2">
              <dt className="text-xs text-muted-foreground">
                Correo de la cuenta
              </dt>
              <dd className="mt-1 font-medium break-all">
                {usage.email ?? "No informado"}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">
                Cuota semanal disponible
              </dt>
              <dd className="mt-1 space-y-1.5">
                <span className="font-semibold tabular-nums">
                  {weekly
                    ? `${number.format(weekly.remaining_percent)} %`
                    : "No informada"}
                </span>
                {weekly && (
                  <>
                    <meter
                      className="block h-2 w-full max-w-48"
                      aria-label="Cuota semanal disponible"
                      min={0}
                      max={100}
                      value={weekly.remaining_percent}
                    />
                    <span className="block text-xs text-muted-foreground">
                      {weekly.resets_at
                        ? `Se reinicia el ${date(weekly.resets_at)}`
                        : "Reinicio no informado"}
                    </span>
                  </>
                )}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">
                Tokens registrados por MIRA · últimos 7 días
              </dt>
              <dd className="mt-1 space-y-1.5">
                <span className="font-semibold tabular-nums">{total}</span>
                {tokens && tokens.attempts > 0 && (
                  <span className="block text-xs text-muted-foreground">
                    Entrada{" "}
                    {tokens.input === null
                      ? "sin datos"
                      : number.format(tokens.input)}{" "}
                    · Salida{" "}
                    {tokens.output === null
                      ? "sin datos"
                      : number.format(tokens.output)}
                    {tokens.reported < tokens.attempts &&
                      ` · ${number.format(tokens.attempts - tokens.reported)} intentos sin conteo completo`}
                  </span>
                )}
              </dd>
            </div>
          </dl>
          {accountMessage && (
            <p role="status" className="text-xs text-muted-foreground">
              {accountMessage}
            </p>
          )}
          {usage.checked_at && usage.status !== "api_key" && (
            <p className="text-xs text-muted-foreground">
              Consulta al proveedor · {date(usage.checked_at)} · Se actualiza
              cada 5 minutos.
            </p>
          )}
        </>
      )}
    </section>
  )
}
