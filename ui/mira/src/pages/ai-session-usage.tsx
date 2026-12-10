import { useEffect, useState } from "react"
import { Loader2, RefreshCw } from "lucide-react"
import { Button } from "@/components/ui/button"
import { aiApi, type SessionUsage } from "@/lib/api/ai"

const number = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 })
const date = (seconds: number) => new Date(seconds * 1000).toLocaleString("en-US")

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
      : "No data"
  const weekly = usage?.weekly
  const accountMessage =
    usage?.status === "api_key"
      ? "This connection uses an API key. The provider does not report an account email or subscription quota."
      : usage?.status === "busy"
        ? "The session is busy. MIRA will check again in 30 seconds."
        : usage?.status === "partial" || usage?.status === "unavailable"
          ? "The provider returned incomplete session information."
          : null

  return (
    <section
      className="space-y-3 rounded-lg border bg-background p-3 sm:p-4"
      aria-label="Account and usage"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">Account and usage</h4>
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
          Refresh
        </Button>
      </div>
      {loading && !usage && (
        <p role="status" className="text-xs text-muted-foreground">
          Checking session…
        </p>
      )}
      {failed && (
        <p role="status" className="text-xs text-destructive">
          Couldn't check the session. Try again.
        </p>
      )}
      {usage && (
        <>
          <dl className="grid gap-4 text-sm sm:grid-cols-2">
            <div className="sm:col-span-2">
              <dt className="text-xs text-muted-foreground">
                Account email
              </dt>
              <dd className="mt-1 font-medium break-all">
                {usage.email ?? "Not reported"}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">
                Weekly quota remaining
              </dt>
              <dd className="mt-1 space-y-1.5">
                <span className="font-semibold tabular-nums">
                  {weekly
                    ? `${number.format(weekly.remaining_percent)}%`
                    : "Not reported"}
                </span>
                {weekly && (
                  <>
                    <meter
                      className="block h-2 w-full max-w-48"
                      aria-label="Weekly quota remaining"
                      min={0}
                      max={100}
                      value={weekly.remaining_percent}
                    />
                    <span className="block text-xs text-muted-foreground">
                      {weekly.resets_at
                        ? `Resets on ${date(weekly.resets_at)}`
                        : "Reset time not reported"}
                    </span>
                  </>
                )}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">
                Tokens recorded by MIRA in the last 7 days
              </dt>
              <dd className="mt-1 space-y-1.5">
                <span className="font-semibold tabular-nums">{total}</span>
                {tokens && tokens.attempts > 0 && (
                  <span className="block text-xs text-muted-foreground">
                    Input{" "}
                    {tokens.input === null
                      ? "no data"
                      : number.format(tokens.input)}{" "}
                    · Output{" "}
                    {tokens.output === null
                      ? "no data"
                      : number.format(tokens.output)}
                    {tokens.reported < tokens.attempts &&
                      ` · ${number.format(tokens.attempts - tokens.reported)} attempts with incomplete counts`}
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
              Provider checked · {date(usage.checked_at)} · Refreshes every 5 minutes.
            </p>
          )}
        </>
      )}
    </section>
  )
}
