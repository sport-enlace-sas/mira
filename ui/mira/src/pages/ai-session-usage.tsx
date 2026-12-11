import { useEffect, useState } from "react"
import { Loader2, RefreshCw } from "lucide-react"
import { Button } from "@/components/ui/button"
import { aiApi, type SessionAccount, type SessionUsage } from "@/lib/api/ai"

const number = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 })
const scopeNames = new Map([
  ["account", "Account"],
  ["opus", "Opus"],
  ["sonnet", "Sonnet"],
])
const dates = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
  timeZoneName: "short",
})

function ReportedTime({ seconds }: { seconds: number }) {
  const time = new Date(seconds * 1000)
  return <time dateTime={time.toISOString()}>{dates.format(time)}</time>
}

function quotaWindows(usage: SessionUsage) {
  if (usage.windows) return usage.windows
  if (!usage.weekly) return []
  return [
    {
      scope: "account",
      window_minutes: 7 * 24 * 60,
      used_percent: 100 - usage.weekly.remaining_percent,
      remaining_percent: usage.weekly.remaining_percent,
      resets_at: usage.weekly.resets_at,
    },
  ]
}

function windowLabel(minutes: number | null) {
  if (minutes === null) return "Provider window"
  if (minutes % 1440 === 0) return `${number.format(minutes / 1440)}-day window`
  if (minutes % 60 === 0) return `${number.format(minutes / 60)}-hour window`
  return `${number.format(minutes)}-minute window`
}

const statusText: Record<SessionUsage["status"], string> = {
  ready: "Provider limits reported",
  partial: "Partial provider data",
  busy: "The session is busy. MIRA will check again in 30 seconds.",
  api_key: "This credential has no provider-reported subscription limits.",
  unavailable: "Provider limits unavailable",
}

export function accountFromUsage(usage: SessionUsage): SessionAccount {
  return { name: usage.account_name ?? null, email: usage.email, plan: usage.plan ?? null,
    billing: usage.status === "api_key" ? "api_key" : null,
    checked: ["ready", "partial", "api_key"].includes(usage.status),
    checked_at: usage.account_checked_at ?? usage.checked_at }
}

export function SessionUsageDetails({
  usage,
  refreshFailed = false,
}: {
  usage: SessionUsage
  refreshFailed?: boolean
}) {
  const windows = quotaWindows(usage)
  const tokens = usage.mira_tokens
  const total =
    tokens.input !== null && tokens.output !== null
      ? tokens.input + tokens.output
      : null
  const count = (value: number | null) =>
    value !== null
      ? number.format(value)
      : tokens.attempts === 0
        ? "0"
        : "Not reported"
  return (
    <>
      <dl className="text-sm">
        <dt className="text-xs text-muted-foreground">Account email</dt>
        <dd className="mt-1 font-medium break-all">
          {usage.email ?? "Not reported"}
        </dd>
      </dl>

      <section className="space-y-2 border-t pt-3" aria-label="Provider limits">
        <div className="flex flex-wrap items-baseline justify-between gap-1.5">
          <h5 className="text-sm font-semibold">Provider limits</h5>
          {windows.length > 0 && (usage.stale || refreshFailed) && (
            <span className="text-xs font-medium text-amber-700 dark:text-amber-300">
              Last known limits
            </span>
          )}
        </div>
        {usage.status !== "ready" && (
          <p className="text-xs text-muted-foreground">
            {statusText[usage.status]}
          </p>
        )}
        {windows.length > 0 ? (
          <ul className="divide-y rounded-md border px-3">
            {windows.map((limit, index) => {
              const scope = scopeNames.get(limit.scope) ?? limit.scope
              const label = windowLabel(limit.window_minutes)
              return (
                <li
                  key={`${limit.scope}-${limit.window_minutes}-${index}`}
                  className="space-y-1.5 py-2.5"
                >
                  <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 text-sm">
                    <span className="min-w-0 wrap-anywhere">
                      {scope} · {label}
                    </span>
                    <span className="font-medium tabular-nums">
                      {number.format(limit.remaining_percent)}% remaining
                    </span>
                  </div>
                  <meter
                    className="block h-2 w-full accent-primary"
                    aria-label={`${scope} ${label} remaining`}
                    min={0}
                    max={100}
                    value={limit.remaining_percent}
                  />
                  <div className="flex flex-wrap justify-between gap-x-3 gap-y-1 text-xs text-muted-foreground">
                    <span>{number.format(limit.used_percent)}% used</span>
                    <span>
                      {limit.resets_at != null ? (
                        <>
                          Reset · <ReportedTime seconds={limit.resets_at} />
                        </>
                      ) : (
                        "Reset time not reported"
                      )}
                    </span>
                  </div>
                </li>
              )
            })}
          </ul>
        ) : (
          usage.status !== "api_key" &&
          usage.status !== "unavailable" && (
            <p className="text-xs text-muted-foreground">
              No quota windows reported.
            </p>
          )
        )}
        {usage.checked_at != null && usage.status !== "api_key" && (
          <p className="text-xs text-muted-foreground">
            Provider data as of <ReportedTime seconds={usage.checked_at} />
          </p>
        )}
      </section>

      <section
        className="space-y-2 border-t pt-3"
        aria-label="MIRA usage in the last 7 days"
      >
        <h5 className="text-sm font-semibold">MIRA usage · last 7 days</h5>
        <dl className="grid grid-cols-2 gap-x-3 gap-y-2 text-sm sm:grid-cols-3">
          <div>
            <dt className="text-xs text-muted-foreground">Input tokens</dt>
            <dd className="font-medium tabular-nums">{count(tokens.input)}</dd>
          </div>
          <div>
            <dt className="text-xs text-muted-foreground">Output tokens</dt>
            <dd className="font-medium tabular-nums">{count(tokens.output)}</dd>
          </div>
          <div>
            <dt className="text-xs text-muted-foreground">Recorded total</dt>
            <dd className="font-medium tabular-nums">{count(total)}</dd>
          </div>
        </dl>
        <p className="text-xs text-muted-foreground">
          {tokens.attempts === 0
            ? "No recorded attempts"
            : `${number.format(tokens.reported)} of ${number.format(tokens.attempts)} ${tokens.attempts === 1 ? "attempt" : "attempts"} reported both counts`}
        </p>
      </section>
    </>
  )
}

export function SessionUsagePanel({
  connectionId,
  credentialId,
  onAccount,
}: {
  connectionId: string
  credentialId: string
  onAccount: (account: SessionAccount) => void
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
        if (result.status !== "busy") onAccount(accountFromUsage(result))
        setFailed(false)
        if (result.status === "busy") delay = 30_000
        else if (
          result.stale ||
          result.status === "partial" ||
          result.status === "unavailable"
        )
          delay = 60_000
        const now = Date.now()
        for (const limit of quotaWindows(result)) {
          if (limit.resets_at != null && limit.resets_at * 1000 > now) {
            delay = Math.min(
              delay,
              Math.max(1000, limit.resets_at * 1000 - now)
            )
          }
        }
      } catch {
        if (stale) return
        setFailed(true)
        delay = 60_000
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
  }, [connectionId, credentialId, attempt, onAccount])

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
          {usage
            ? "Couldn't refresh. Showing the last available data."
            : "Couldn't check the session. Try again."}
        </p>
      )}
      {usage && <SessionUsageDetails usage={usage} refreshFailed={failed} />}
    </section>
  )
}
