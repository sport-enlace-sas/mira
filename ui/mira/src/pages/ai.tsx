import { useCallback, useEffect, useRef, useState } from "react"
import { Link, useSearchParams } from "react-router"
import {
  Check,
  ChevronDown,
  Database,
  ExternalLink,
  FlaskConical,
  KeyRound,
  Loader2,
  Plus,
  RefreshCw,
  Route,
  ShieldCheck,
  Sparkles,
  Star,
  TerminalSquare,
  Trash2,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { Input } from "@/components/ui/input"
import {
  aiApi,
  type Connection,
  type Credential,
  type Diagnostic,
  type DiagnosticInput,
  type Flow,
  type Login,
  type ModelCatalog,
  type Run,
  type SessionAccount,
} from "@/lib/api/ai"
import { useAuth } from "@/lib/auth"
import { useDocumentTitle } from "@/lib/hooks"

import { connectionLabels, connectionState, effortNames, efforts, friendlyError, issueLabels, providerNames, selectClass, statusLabel } from "./ai-display"
import { FlowEditor } from "./ai-flow-editor"
import { accountFromUsage, SessionUsagePanel } from "./ai-session-usage"

function Label({
  children,
  className = "",
  htmlFor,
}: {
  children: React.ReactNode
  className?: string
  htmlFor?: string
}) {
  return (
    <label htmlFor={htmlFor} className={`text-sm font-medium ${className}`}>
      {children}
    </label>
  )
}
const date = (value?: number | null) =>
  value ? new Date(value * 1000).toLocaleString("en-US") : "Not checked"
const sessionReference = (id: string) => id.slice(0, 8)
const selectionLabels = {
  configured: "Configured account",
  alternate_account: "Alternate account for this model",
  pinned_credential: "Pinned session",
  account_unavailable: "No eligible account",
}
const selectionDetails = new Map([
  ["previous_account_unavailable", "Previous account unavailable"],
  ["preferred_account_unavailable", "Preferred account unavailable"],
  ["preferred_account_quota", "Preferred account on cooldown"],
  ["preferred_account_quota_reserve", "Preferred account reached its quota reserve"],
  ["preferred_account_expiring", "Preferred session needs renewal"],
  ["preferred_account_busy", "Preferred account busy"],
  ["waiting_for_preferred_session_for_pr", "Waiting for this PR's preferred session"],
  ["model_access", "Model access took priority"],
  ["available_capacity", "Available capacity"],
  ["quota_reserve", "Quota reserved for recovery"],
  ["session_expiring", "Session near expiration"],
])
const phaseNames: Record<string, string> = {
  waiting_for_session: "Waiting for the account to become available",
  requesting: "Provider is processing the request",
  saving: "Saving connection status",
}

const scenarioNames: Record<string, string> = {
  review: "PR review",
  security: "Security",
  indexing: "Indexing",
  walkthrough: "Walkthrough",
  summary: "Summaries",
  self_critique: "Self-critique",
  fix_verification: "Fix verification",
  conversation: "Conversations",
  thread_reply: "Thread replies",
  learning: "Learning",
  dependencies: "Dependencies",
  overlap: "PR overlap",
  diagnostic: "Connection test",
}
export function RunTrace({ run }: { run: Run }) {
  return (
    <Card className="overflow-hidden rounded-2xl">
      <CardHeader className="border-b bg-muted/20">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle className="text-base">
            {scenarioNames[run.scenario] || run.scenario}
          </CardTitle>
          <Badge
            variant="outline"
            className={run.status === "success" ? successTone : pendingTone}
          >
            {statusLabel[run.status] || run.status}
          </Badge>
        </div>
        <p className="text-xs text-muted-foreground">
          {run.mode === "simulation"
            ? "Simulation · no provider requests"
            : "Live test · uses provider quota"}{" "}
          · {date(run.created_at)}
          {run.routing_profile && ` · ${run.routing_profile === "deep" ? "Deep review" : "Routine"} routing`}
        </p>
      </CardHeader>
      <CardContent className="space-y-4 pt-5">
        <ol className="space-y-3">
          {run.steps.map((step, index) => (
            <li key={`${step.node_id}-${index}`} className="flex gap-3">
              <span
                className={`mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-full border text-xs font-semibold ${step.result === "success" ? successTone : "bg-muted/50"}`}
              >
                {index + 1}
              </span>
              <div className="min-w-0 flex-1 space-y-2 rounded-xl border p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-sm font-semibold">{step.node_name}</p>
                  <Badge
                    variant="outline"
                    className={step.result === "success" ? successTone : ""}
                  >
                    {statusLabel[step.result] || step.result}
                  </Badge>
                </div>
                <p className="text-xs break-words text-muted-foreground">
                  {step.connection_name ||
                    providerNames[step.provider] ||
                    step.provider}{" "}
                  · {step.model} ·{" "}
                  {effortNames[step.reasoning_effort] || step.reasoning_effort}
                </p>
                {step.credential_id && (
                  <p className="flex flex-wrap items-baseline gap-x-2 text-xs text-muted-foreground">
                    <span>Session <code className="font-mono">{sessionReference(step.credential_id)}</code></span>
                    {step.selection_reason && (
                      <span>
                        {[selectionLabels[step.selection_reason], selectionDetails.get(step.selection_detail ?? "")]
                          .filter(Boolean).join(" · ")}
                      </span>
                    )}
                  </p>
                )}
                {step.cause && (
                  <div className="rounded-lg bg-muted/40 p-2.5 text-xs">
                    <p className="font-medium">
                      {issueLabels[step.cause] || step.cause}
                    </p>
                    <p className="mt-1 text-muted-foreground">
                      {step.action}
                      {step.reset_at
                        ? ` · reported reset: ${date(step.reset_at)}`
                        : step.retry_at
                          ? ` · next attempt: ${date(step.retry_at)}`
                          : ""}
                    </p>
                  </div>
                )}
                <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                  <span>Attempt {step.attempt}</span>
                  <span>
                    {step.result === "running"
                      ? phaseNames[step.phase || ""] || "Preparing request"
                      : step.result === "skipped"
                        ? "Not run"
                        : `${(step.duration_ms / 1000).toFixed(1)} s`}
                  </span>
                  <span>
                    Input:{" "}
                    {step.usage.prompt_tokens?.toLocaleString("en-US") ??
                      "not reported"}{" "}
                    · output:{" "}
                    {step.usage.completion_tokens?.toLocaleString("en-US") ??
                      "not reported"}
                  </span>
                  {step.refresh_attempted && <span>Renewal attempted</span>}
                </div>
              </div>
            </li>
          ))}
        </ol>
        <details className="text-xs text-muted-foreground">
          <summary className="cursor-pointer">
            Support IDs
          </summary>
          <p className="mt-2 break-all">
            Run {run.id} · flow version {run.flow_version}
            {run.job_id ? ` · job ${run.job_id}` : ""}
          </p>
        </details>
      </CardContent>
    </Card>
  )
}

const successTone =
  "border-emerald-500/20 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
const pendingTone =
  "border-amber-500/20 bg-amber-500/10 text-amber-700 dark:text-amber-300"

const credentialKind: Record<string, string> = {
  session: "Session",
  api_key: "API key",
  oauth_token: "OAuth token",
  aws: "AWS credential",
}

type ConnectionControls = {
  connection: Connection
  canManage: boolean
  canTest: boolean
  reload: () => Promise<void>
  perform: (input: DiagnosticInput) => Promise<void>
  testing: boolean
  now: number
}

function SessionCard({
  connection,
  session,
  canManage,
  canTest,
  reload,
  perform,
  testing,
  now,
  diagnostic,
}: ConnectionControls & { session: Credential; diagnostic?: Diagnostic }) {
  const [expanded, setExpanded] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [modelCatalog, setModelCatalog] = useState<ModelCatalog | null>(null)
  const [accountReport, setAccountReport] = useState<{ data: SessionAccount; revision: number } | null>(null)
  const models = modelCatalog?.models ?? []
  const [model, setModel] = useState(
    connection.provider === "codex-cli"
      ? "gpt-6.1-sol"
      : connection.provider === "claude-cli"
        ? "claude-haiku-4-5"
        : ""
  )
  const [effort, setEffort] = useState(
    connection.provider === "codex-cli" ? "max" : "off"
  )
  const [prompt, setPrompt] = useState("")
  const active = session.id === connection.active_credential
  const nativeCatalog = connection.provider === "codex-cli" || connection.provider === "claude-cli"
  const autoCatalog = nativeCatalog && connection.enabled && session.status === "ready" && (
    active || (session.kind === "session" && connection.credentials?.some((item) =>
      item.id === connection.active_credential && item.kind === "session"
    ))
  )
  const expired = !!session.expires_at && session.expires_at <= now
  const providerName = providerNames[connection.provider] || connection.provider
  const label = credentialKind[session.kind] || "Session"
  const reference = sessionReference(session.id)
  const running = diagnostic?.status === "running"
  const disabled = busy || testing
  const canProbe = canTest && connection.enabled && !!model.trim() && !disabled
  const freshAccount = accountReport?.revision === session.revision ? accountReport.data : null
  const account = freshAccount && (freshAccount.checked_at ?? 0) >= (session.account?.checked_at ?? 0)
    ? freshAccount : session.account
  const accountName = account?.name || account?.email
  const secondaryEmail = account?.name && account.email !== account.name ? account.email : null
  const plan = account?.plan?.replace(/[_.-]+/g, " ").replace(/\b\p{L}/gu, (char) => char.toUpperCase())
  const apiBilled = account?.billing === "api_key" || session.kind === "api_key" || session.kind === "aws"
  const price = session.settings?.monthly_amount
  const showAccount = useCallback((data: SessionAccount) => {
    setAccountReport({ data, revision: session.revision })
  }, [session.revision])

  useEffect(() => {
    const native = connection.provider === "codex-cli" || connection.provider === "claude-cli"
    if (!native || !connection.enabled || session.status !== "ready" || session.account?.checked) return
    let stale = false
    let retry: number | undefined
    async function read(retryIfBusy: boolean) {
      try {
        const result = await aiApi.sessionUsage(connection.id, session.id)
        if (stale) return
        if (result.status !== "busy") showAccount(accountFromUsage(result))
        else if (retryIfBusy) retry = window.setTimeout(() => void read(false), 30_000)
      } catch {
        // The card still shows the saved profile if the provider is unavailable.
      }
    }
    void read(true)
    return () => { stale = true; window.clearTimeout(retry) }
  }, [connection.id, connection.enabled, connection.provider, session.id, session.status, session.account?.checked, showAccount])

  useEffect(() => {
    if (!expanded || busy) return
    let stale = false
    const readCatalog = () => {
      void aiApi.models(connection.id, session.id)
        .then((catalog) => {
          if (!stale) setModelCatalog(catalog)
        })
        .catch(() => {})
    }
    readCatalog()
    const poll = autoCatalog ? window.setInterval(() => {
      if (document.visibilityState === "visible") readCatalog()
    }, 30_000) : undefined
    return () => {
      stale = true
      window.clearInterval(poll)
    }
  }, [connection.id, session.id, expanded, diagnostic?.status, busy, autoCatalog])

  const action = async (fn: () => Promise<void>) => {
    setError("")
    setBusy(true)
    try {
      await fn()
    } catch (failure) {
      setError(friendlyError(failure))
    } finally {
      setBusy(false)
    }
  }
  const probe = (action: "model" | "rotation", message?: string) =>
    perform({
      action,
      mode: "real",
      connection_id: connection.id,
      credential_id: session.id,
      model: model.trim(),
      reasoning_effort: effort,
      prompt: message,
    })

  return (
    <article className="relative min-w-0 overflow-hidden rounded-xl border border-border bg-card shadow-xs">
      <details
        className="group/session"
        onToggle={(event) => setExpanded(event.currentTarget.open)}
      >
        <summary className={`flex min-h-20 cursor-pointer list-none items-center gap-3 p-3 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-ring sm:p-4 [&::-webkit-details-marker]:hidden ${canManage ? "pr-24 sm:pr-27" : ""}`}>
          <ChevronDown className="size-4 shrink-0 text-muted-foreground transition-transform group-open/session:rotate-180 motion-reduce:transition-none" />
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="font-medium wrap-anywhere">
                {accountName ?? `${providerName} · ${label}`}
              </span>
              <span className="rounded border bg-muted/40 px-1.5 py-0.5 font-mono text-xs text-muted-foreground">
                {reference}
              </span>
              {active && (
                <Badge
                  variant="outline"
                  className={connection.enabled ? successTone : ""}
                >
                  Preferred
                </Badge>
              )}
              {session.assigned_to_reviews && (
                <Badge variant="outline" className={successTone}>Assigned to PR reviews</Badge>
              )}
            </div>
            {(accountName || plan || price || apiBilled) && (
              <p className="flex flex-wrap gap-x-2 gap-y-1 text-xs text-muted-foreground wrap-anywhere">
                {secondaryEmail && <span>{secondaryEmail}</span>}
                <span>{apiBilled ? "Usage-based billing" : (plan || "Plan not reported")}</span>
                {price != null && <span title="Monthly price entered in MIRA">{session.settings?.currency} {price} / month</span>}
              </p>
            )}
            <p className="text-xs text-muted-foreground">
              {session.renewable
                ? "Automatic renewal"
                : "Manual renewal"}
              {" · "}
              {session.checked_at
                ? `Tested on ${date(session.checked_at)}`
                : "Awaiting test"}
            </p>
          </div>
          <Badge
            variant="outline"
            className={
              session.status === "ready" && (!expired || session.renewable)
                ? successTone
                : pendingTone
            }
          >
            {expired && !session.renewable
              ? "Expired"
              : statusLabel[session.status] || session.status}
          </Badge>
        </summary>
        <div className="space-y-4 border-t bg-background/40 p-4 sm:p-5">
          {expanded && (
            <SessionUsagePanel connectionId={connection.id} credentialId={session.id} onAccount={showAccount} />
          )}
          {canManage && (
            <form key={`${session.settings?.currency}:${price}`} className="space-y-3 rounded-lg border bg-background p-3 sm:p-4"
              onSubmit={(event) => {
                event.preventDefault()
                const form = new FormData(event.currentTarget)
                void action(async () => {
                  await aiApi.saveSessionSettings(connection.id, session.id, {
                    monthly_amount: String(form.get("amount") ?? "").trim() || null,
                    currency: String(form.get("currency") ?? "USD").trim().toUpperCase(),
                  })
                  await reload()
                })
              }}>
              <div>
                <h4 className="text-sm font-semibold">Monthly plan price</h4>
                <p className="mt-1 text-xs text-muted-foreground">Record the amount on your bill. Leave it blank to clear the price.</p>
              </div>
              <div className="flex flex-wrap items-end gap-2">
                <div className="min-w-28 flex-1 space-y-1">
                  <Label htmlFor={`plan-amount-${session.id}`}>Amount</Label>
                  <Input id={`plan-amount-${session.id}`} name="amount" inputMode="decimal" autoComplete="off"
                    pattern="[0-9]{1,7}([.][0-9]{1,2})?" placeholder="200.00" defaultValue={price ?? ""} disabled={busy} />
                </div>
                <div className="w-24 space-y-1">
                  <Label htmlFor={`plan-currency-${session.id}`}>Currency</Label>
                  <Input id={`plan-currency-${session.id}`} name="currency" autoComplete="off" required
                    pattern="[A-Za-z]{3}" maxLength={3} defaultValue={session.settings?.currency ?? "USD"} disabled={busy} />
                </div>
                <Button type="submit" variant="outline" disabled={busy}>Save price</Button>
              </div>
            </form>
          )}
          <dl className="grid grid-cols-2 gap-3 rounded-lg border bg-muted/20 p-3 text-xs sm:grid-cols-3">
            <div>
              <dt className="text-muted-foreground">Saved</dt>
              <dd className="mt-1">{date(session.created_at)}</dd>
            </div>
            <div>
              <dt className="text-muted-foreground">Reported expiration</dt>
              <dd className="mt-1">
                {session.expires_at ? date(session.expires_at) : "No date"}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">Revision</dt>
              <dd className="mt-1 tabular-nums">{session.revision}</dd>
            </div>
          </dl>
          <div className="space-y-3 rounded-lg border bg-background p-3 sm:p-4">
            <h4 className="flex items-center gap-2 text-sm font-semibold">
              <FlaskConical className="size-4 text-muted-foreground" />
              Test this session
            </h4>
            <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_10rem]">
              <div className="space-y-1.5">
                <Label htmlFor={`model-${session.id}`}>Model</Label>
                <Input
                  id={`model-${session.id}`}
                  list={`models-${session.id}`}
                  value={model}
                  placeholder="Choose a model or enter its ID"
                  disabled={disabled}
                  onChange={(event) => setModel(event.target.value)}
                />
                <datalist id={`models-${session.id}`}>
                  {models.map((entry) => (
                    <option key={entry.id} value={entry.id}>
                      {entry.name}
                    </option>
                  ))}
                </datalist>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor={`effort-${session.id}`}>Reasoning</Label>
                <select
                  id={`effort-${session.id}`}
                  className={selectClass}
                  value={effort}
                  disabled={disabled}
                  onChange={(event) => setEffort(event.target.value)}
                >
                  {efforts.map((level) => (
                    <option key={level} value={level}>
                      {effortNames[level]}
                    </option>
                  ))}
                </select>
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                disabled={!canProbe}
                onClick={() => void action(() => probe("model"))}
              >
                {running ? (
                  <Loader2 className="size-4 animate-spin" />
                ) : (
                  <FlaskConical className="size-4" />
                )}
                Test model
              </Button>
              {!active && canManage && session.status !== "ready" && (
                <Button
                  disabled={!canProbe}
                  onClick={() => void action(() => probe("rotation"))}
                >
                  <ShieldCheck className="size-4" /> Test and activate
                </Button>
              )}
              {!connection.enabled && (
                <span className="self-center text-xs text-muted-foreground">
                  Enable the connection to test it.
                </span>
              )}
            </div>
            <details className="group/prompt rounded-lg border">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-2 p-3 text-sm font-medium focus-visible:outline-ring [&::-webkit-details-marker]:hidden">
                Test message
                <ChevronDown className="size-4 transition-transform group-open/prompt:rotate-180 motion-reduce:transition-none" />
              </summary>
              <div className="space-y-2 border-t p-3">
                <Label htmlFor={`prompt-${session.id}`}>
                  Message for the model
                </Label>
                <textarea
                  id={`prompt-${session.id}`}
                  value={prompt}
                  maxLength={1000}
                  disabled={disabled}
                  onChange={(event) => setPrompt(event.target.value)}
                  className="min-h-20 w-full rounded-md border border-input bg-background p-2.5 text-sm focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-50"
                  placeholder="Enter a short message"
                />
                <Button
                  variant="outline"
                  disabled={!canProbe || !prompt.trim()}
                  onClick={() =>
                    void action(() => probe("model", prompt.trim()))
                  }
                >
                  Send message
                </Button>
              </div>
            </details>
            <p className="text-xs text-muted-foreground">
              Tests send real requests and use provider quota.
            </p>
          </div>
          {diagnostic && (
            <div
              className="space-y-2 rounded-lg border bg-background p-3"
              aria-live="polite"
            >
              {running ? (
                <div className="flex flex-wrap items-center gap-3">
                  <p className="flex items-center gap-2 text-sm">
                    <Loader2 className="size-4 animate-spin" /> Test in progress
                  </p>
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={busy}
                    onClick={() =>
                      void action(() => aiApi.cancelDiagnostic(diagnostic.id))
                    }
                  >
                    Cancel test
                  </Button>
                </div>
              ) : (
                <>
                  <p className="text-sm font-medium">
                    {statusLabel[diagnostic.status] || diagnostic.status}
                  </p>
                  {diagnostic.error && (
                    <p className="text-sm text-destructive">
                      {diagnostic.error}
                    </p>
                  )}
                  {diagnostic.result?.output && (
                    <pre className="max-h-56 overflow-auto rounded-lg border bg-muted/30 p-3 font-mono text-xs wrap-anywhere whitespace-pre-wrap">
                      {diagnostic.result.output}
                    </pre>
                  )}
                  {diagnostic.result && (
                    <details className="rounded-lg border">
                      <summary className="cursor-pointer p-3 text-sm font-medium">
                        View trace
                      </summary>
                      <div className="border-t p-2 sm:p-3">
                        <RunTrace run={diagnostic.result} />
                      </div>
                    </details>
                  )}
                </>
              )}
            </div>
          )}
          <details className="group/catalog rounded-lg border bg-background">
            <summary className="flex cursor-pointer list-none items-center justify-between gap-2 p-3 text-sm font-medium focus-visible:outline-ring [&::-webkit-details-marker]:hidden">
              <span>
                Models and checks{" "}
                <span className="text-xs text-muted-foreground">
                  ({models.length})
                </span>
              </span>
              <ChevronDown className="size-4 text-muted-foreground transition-transform group-open/catalog:rotate-180 motion-reduce:transition-none" />
            </summary>
            <div className="space-y-3 border-t p-3">
              <Button
                size="sm"
                variant="outline"
                disabled={!canTest || disabled || !connection.enabled}
                onClick={() =>
                  void action(async () => {
                    const catalog = await aiApi.refreshModels(
                      connection.id,
                      session.id
                    )
                    setModelCatalog(catalog)
                  })
                }
              >
                <RefreshCw className="size-3.5" /> Refresh catalog
              </Button>
              <div className="space-y-1 text-xs text-muted-foreground">
                {autoCatalog && <p>{connection.provider === "claude-cli" ? "Refreshes automatically every day" : "Refreshes automatically every hour"}</p>}
                {modelCatalog?.checked_at != null && <p>Last successful check · {date(modelCatalog.checked_at)}</p>}
                {modelCatalog?.cause === "catalog_unavailable" && (
                  <p role="status">The provider did not respond to the last request. Showing the last available list.</p>
                )}
              </div>
              {models.length === 0 && (
                <p className="text-xs text-muted-foreground">
                  Enter the model ID to test it.
                </p>
              )}
              <div className="max-h-72 divide-y overflow-auto rounded-lg border empty:hidden">
                {models.map((entry) => (
                  <div key={entry.id} className="space-y-1 p-3 text-xs">
                    <p className="font-mono break-all">{entry.id}</p>
                    {nativeCatalog && (
                      <p className="text-muted-foreground">
                        {entry.source === "codex:model/list" ? "Listed by Codex"
                          : entry.source === "claude:initialize" ? "Listed by Claude Code" : "MIRA reference"}
                      </p>
                    )}
                    {Object.entries(entry.access || {}).map(
                      ([level, access]) => (
                        <p key={level} className="text-muted-foreground">
                          {effortNames[level] || level} ·{" "}
                          {statusLabel[access.status || ""] || access.status} ·{" "}
                          {date(access.checked_at)}
                        </p>
                      )
                    )}
                    {entry.quota?.until && entry.quota.until > now && (
                      <p className="text-muted-foreground">
                        Next attempt available at {date(entry.quota.until)}
                      </p>
                    )}
                  </div>
                ))}
              </div>
            </div>
          </details>
        </div>
      </details>
      {canManage && (
        <div className="absolute top-3 right-3 flex items-center gap-1.5 sm:top-4">
        <Button type="button" size="icon" variant="outline" aria-pressed={active}
          aria-label={active ? `Preferred session ${reference}` : `Make session ${reference} preferred`}
          title={active ? "Preferred session" : "Make preferred"}
          disabled={busy || active || session.status !== "ready" || (expired && !session.renewable)}
          className={`size-9 ${active ? "text-amber-600 disabled:opacity-100 dark:text-amber-400" : "text-muted-foreground"}`}
          onClick={() => void action(async () => {
            await aiApi.activateCredential(connection.id, session.id)
            await reload()
          })}>
          <Star aria-hidden="true" className={`size-4 ${active ? "fill-current" : ""}`} />
        </Button>
        <Button
          type="button"
          size="icon"
          variant="outline"
          aria-label={`Delete ${providerName} ${label} ${reference}`}
          title="Delete session"
          disabled={busy || running}
          className="size-9 text-destructive hover:text-destructive"
          onClick={() => {
            setError("")
            setConfirm(true)
          }}
        >
          <Trash2 className="size-4" />
        </Button>
        </div>
      )}
      {error && (
        <p
          role="alert"
          className="border-t bg-destructive/5 p-3 text-sm text-destructive"
        >
          {error}
        </p>
      )}
      <ConfirmDialog
        open={confirm}
        onOpenChange={(open) => {
          if (!busy) setConfirm(open)
        }}
        destructive
        loading={busy}
        title="Delete this session?"
        description={`The ${providerName} session ${reference} will be deleted from MIRA. Earlier reports will remain available.${active ? " If a published flow uses this connection, activate another session first." : ""}`}
        confirmLabel="Delete session"
        cancelLabel="Cancel"
        onConfirm={() =>
          void action(async () => {
            setConfirm(false)
            await aiApi.deleteCredential(connection.id, session.id)
            await reload()
          })
        }
      />
    </article>
  )
}

function ConnectionCard({
  connection,
  canManage,
  canTest,
  reload,
  perform,
  testing,
  now,
  diagnostics,
}: ConnectionControls & { diagnostics: Record<string, Diagnostic> }) {
  const native = ["claude-cli", "codex-cli"].includes(connection.provider)
  const providerName = providerNames[connection.provider] || connection.provider
  const state = connectionState(connection, now)
  const [kind, setKind] = useState(
    connection.provider === "bedrock" ? "aws" : native ? "session" : "api_key"
  )
  const [secret, setSecret] = useState("")
  const [login, setLogin] = useState<Login | null>(null)
  const [code, setCode] = useState("")
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const [adding, setAdding] = useState(connection.credentials.length === 0)
  const [confirm, setConfirm] = useState(false)
  const loginPending = login?.status === "pending" && login.expires_at > now
  const disabled = busy || testing
  const sessions = [...connection.credentials].sort(
    (a, b) =>
      Number(b.id === connection.active_credential) -
        Number(a.id === connection.active_credential) ||
      (b.created_at || 0) - (a.created_at || 0)
  )

  useEffect(() => {
    if (canManage && native) {
      void aiApi
        .resumeLogin(connection.id)
        .then((value) => {
          setLogin(value)
          if (value?.status === "pending") setAdding(true)
        })
        .catch(() => {})
    }
  }, [connection.id, canManage, native])
  useEffect(() => {
    if (!login || login.status !== "pending") return
    const timer = setInterval(() => {
      void aiApi
        .loginStatus(login.id)
        .then(async (value) => {
          setLogin(value)
          if (value.status === "connected") {
            setAdding(false)
            await reload()
          }
        })
        .catch((failure) => setError(friendlyError(failure)))
    }, 1500)
    return () => clearInterval(timer)
  }, [login, reload])

  const action = async (fn: () => Promise<unknown>) => {
    setError("")
    setBusy(true)
    try {
      await fn()
    } catch (failure) {
      setError(friendlyError(failure))
    } finally {
      setBusy(false)
    }
  }
  const save = async () => {
    let value: unknown = secret.trim()
    if (["session", "aws"].includes(kind)) {
      try {
        value = JSON.parse(secret)
      } catch {
        throw new Error("The file must contain valid JSON.")
      }
    }
    await aiApi.importCredential(connection.id, kind, value)
    setSecret("")
    setAdding(false)
    await reload()
  }

  return (
    <section className="min-w-0 space-y-3 overflow-hidden rounded-xl border bg-card p-3 shadow-xs sm:p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <div
            className={`flex size-10 shrink-0 items-center justify-center rounded-lg border ${connection.provider === "claude-cli" ? "border-orange-500/20 bg-orange-500/10 text-orange-700 dark:text-orange-300" : "bg-muted text-foreground"}`}
          >
            {connection.provider === "codex-cli" ? (
              <TerminalSquare className="size-4" />
            ) : (
              <KeyRound className="size-4" />
            )}
          </div>
          <div className="min-w-0">
            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
              <h3 className="font-semibold wrap-anywhere">{connection.name}</h3>
              <Badge variant="outline" className={state === "ready" ? successTone : connection.enabled ? pendingTone : "text-muted-foreground"}>
                {connectionLabels[state]}
              </Badge>
            </div>
            <p className="text-xs text-muted-foreground">
              {providerName} · {sessions.length}{" "}
              {sessions.length === 1 ? "session" : "sessions"}
            </p>
          </div>
        </div>
        {canManage && (
          <div className="flex flex-wrap gap-2">
            <Button
              className="h-8"
              variant="outline"
              aria-expanded={adding}
              onClick={() => setAdding((value) => !value)}
            >
              <Plus aria-hidden="true" className="size-4" /> {adding ? "Close form" : "Add session"}
            </Button>
            <Button
              className="h-8"
              variant="outline"
              disabled={disabled}
              onClick={() =>
                void action(async () => {
                  await aiApi.saveConnection(
                    {
                      name: connection.name,
                      provider: connection.provider,
                      base_url: connection.base_url,
                      region: connection.region,
                      enabled: !connection.enabled,
                    },
                    connection.id
                  )
                  await reload()
                })
              }
            >
              {connection.enabled ? "Disable" : "Enable"}
            </Button>
            {sessions.length === 0 && (
              <Button
                size="icon"
                variant="outline"
                aria-label={`Delete connection ${connection.name}`}
                title="Delete connection"
                className="size-8 text-destructive hover:text-destructive"
                disabled={busy || loginPending}
                onClick={() => setConfirm(true)}
              >
                <Trash2 className="size-4" />
              </Button>
            )}
          </div>
        )}
      </div>
      {sessions.map((session) => (
        <SessionCard
          key={session.id}
          connection={connection}
          session={session}
          canManage={canManage}
          canTest={canTest}
          reload={reload}
          perform={perform}
          testing={testing}
          now={now}
          diagnostic={diagnostics[session.id]}
        />
      ))}
      {sessions.length === 0 && (!adding || !canManage) && (
        <p className="px-1 pb-2 text-sm text-muted-foreground">
          This connection has no sessions yet.
        </p>
      )}
      {canManage && adding && (
        <div className="space-y-3 rounded-xl border bg-card p-4">
          {native && !loginPending && (
            <Button
              variant="outline"
              disabled={disabled}
              onClick={() =>
                void action(async () =>
                  setLogin(await aiApi.login(connection.id))
                )
              }
            >
              <KeyRound className="size-4" /> Connect your account with {providerName}
            </Button>
          )}
          {loginPending && login && (
            <div
              className="space-y-3 rounded-lg border bg-muted/30 p-3"
              role="status"
            >
              <p className="text-sm font-medium">
                Authorize your account with {providerName}
              </p>
              {login.url ? (
                <Button asChild variant="outline" size="sm">
                  <a href={login.url} target="_blank" rel="noreferrer">
                    Open provider sign-in <ExternalLink className="size-3.5" />
                  </a>
                </Button>
              ) : (
                <p className="flex items-center gap-2 text-sm">
                  <Loader2 className="size-4 animate-spin" /> Preparing sign-in link…
                </p>
              )}
              {login.user_code && (
                <div className="rounded-lg border bg-background p-3">
                  <p className="text-xs text-muted-foreground">
                    Enter this code on the Codex sign-in page
                  </p>
                  <code className="text-xl font-semibold tracking-widest">
                    {login.user_code}
                  </code>
                </div>
              )}
              {connection.provider === "claude-cli" && (
                <div className="space-y-2">
                  <Label htmlFor={`login-code-${connection.id}`}>
                    Claude authorization code
                  </Label>
                  <div className="flex flex-wrap gap-2">
                    <Input
                      id={`login-code-${connection.id}`}
                      type="password"
                      autoComplete="off"
                      value={code}
                      className="min-w-44 flex-1"
                      onChange={(event) => setCode(event.target.value)}
                    />
                    <Button
                      variant="outline"
                      disabled={!code || busy}
                      onClick={() =>
                        void action(async () => {
                          await aiApi.loginCode(login.id, code)
                          setCode("")
                        })
                      }
                    >
                      Submit code
                    </Button>
                  </div>
                </div>
              )}
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                <span>
                  Expires at{" "}
                  {new Date(login.expires_at * 1000).toLocaleTimeString("en-US")}
                </span>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={busy}
                  onClick={() =>
                    void action(async () => {
                      await aiApi.cancelLogin(login.id)
                      setLogin(null)
                      setCode("")
                    })
                  }
                >
                  Cancel sign-in
                </Button>
              </div>
            </div>
          )}
          {login &&
            !loginPending &&
            ["pending", "failed"].includes(login.status) && (
              <p role="status" className="text-sm text-destructive">
                Authorization expired or failed. Reconnect the account to try again.
              </p>
            )}
          <details
            open={native ? undefined : true}
            className="rounded-lg border"
          >
            <summary className="cursor-pointer p-3 text-sm font-medium">
              Import a key or session file
            </summary>
            <div className="space-y-3 border-t p-3">
              <Label htmlFor={`kind-${connection.id}`}>
                Credential type
              </Label>
              <select
                id={`kind-${connection.id}`}
                className={selectClass}
                value={kind}
                onChange={(event) => {
                  setKind(event.target.value)
                  setSecret("")
                }}
              >
                {connection.provider !== "bedrock" && (
                  <option value="api_key">API key</option>
                )}
                {native && (
                  <option value="session">JSON session file</option>
                )}
                {connection.provider === "claude-cli" && (
                  <option value="oauth_token">Manual OAuth token</option>
                )}
                {connection.provider === "bedrock" && (
                  <option value="aws">AWS credential JSON</option>
                )}
              </select>
              {["session", "aws"].includes(kind) ? (
                <Input
                  type="file"
                  aria-label={`Credential file for ${providerName}`}
                  accept="application/json,.json"
                  onChange={(event) => {
                    const file = event.target.files?.[0]
                    setSecret("")
                    if (file)
                      void file
                        .text()
                        .then(setSecret)
                        .catch(() => setError("Couldn't read the file."))
                  }}
                />
              ) : (
                <Input
                  type="password"
                  aria-label={`Key for ${providerName}`}
                  autoComplete="new-password"
                  value={secret}
                  onChange={(event) => setSecret(event.target.value)}
                />
              )}
              <Button
                variant="outline"
                disabled={!secret.trim() || disabled}
                onClick={() => void action(save)}
              >
                Save session
              </Button>
            </div>
          </details>
        </div>
      )}
      {error && (
        <p
          role="alert"
          className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive"
        >
          {error}
        </p>
      )}
      <ConfirmDialog
        open={confirm}
        onOpenChange={(open) => {
          if (!busy) setConfirm(open)
        }}
        destructive
        loading={busy}
        title="Delete this connection?"
        description={`Connection “${connection.name}” will be deleted from MIRA. Earlier reports will remain available.`}
        confirmLabel="Delete connection"
        cancelLabel="Cancel"
        onConfirm={() =>
          void action(async () => {
            setConfirm(false)
            await aiApi.deleteConnection(connection.id)
            await reload()
          })
        }
      />
    </section>
  )
}

export function AIPage() {
  useDocumentTitle("AI settings")
  const { user } = useAuth()
  const [query] = useSearchParams()
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), 30000)
    return () => clearInterval(timer)
  }, [])
  const [section, setSection] = useState(
    query.has("job") || query.has("run") ? "diagnostics" : "connections"
  )
  const [status, setStatus] = useState<Awaited<
    ReturnType<typeof aiApi.status>
  > | null>(null)
  const [connections, setConnections] = useState<Connection[]>([])
  const [flows, setFlows] = useState<Pick<Flow, "id" | "name" | "version">[]>(
    []
  )
  const [flow, setFlow] = useState<Flow | null>(null)
  const [versions, setVersions] = useState<number[]>([])
  const [draftKey, setDraftKey] = useState(0)
  const [flowDirty, setFlowDirty] = useState(false)
  const [leaveDraft, setLeaveDraft] = useState<(() => void) | null>(null)
  const [assignments, setAssignments] = useState<Record<string, string>>({})
  const [runs, setRuns] = useState<Run[]>([])
  const [audit, setAudit] = useState<Awaited<ReturnType<typeof aiApi.audit>>>(
    []
  )
  const [error, setError] = useState("")
  const [message, setMessage] = useState("")
  const [busy, setBusy] = useState(false)
  const [diagnostic, setDiagnostic] = useState<Diagnostic | null>(null)
  const [diagnosticInput, setDiagnosticInput] =
    useState<DiagnosticInput | null>(null)
  const [sessionDiagnostics, setSessionDiagnostics] = useState<
    Record<string, Diagnostic>
  >({})
  const [startingDiagnostic, setStartingDiagnostic] = useState(false)
  const startingRef = useRef(false)
  const [showConnectionForm, setShowConnectionForm] = useState(false)
  const [firstConnection, setFirstConnection] = useState("")
  const [mode, setMode] = useState<"simulation" | "real">("simulation")
  const [testScenario, setTestScenario] = useState("review")
  const [faults, setFaults] = useState<Record<string, string>>({})
  const [connectionName, setConnectionName] = useState("")
  const [provider, setProvider] = useState("claude-cli")
  const [endpoint, setEndpoint] = useState("https://api.openai.com/v1")
  const [region, setRegion] = useState("us-east-1")
  const permissions = status?.permissions || user?.permissions || []
  const can = (p: string) => !!user?.is_admin || permissions.includes(p)
  const reload = useCallback(async () => {
    const [s, c, f, a, r, history] = await Promise.all([
      aiApi.status(),
      aiApi.connections(),
      aiApi.flows(),
      aiApi.assignments(),
      aiApi.runs(query.get("job") || undefined),
      aiApi.audit(),
    ])
    setStatus(s)
    setConnections(c)
    setFlows(f)
    setAssignments(a)
    setRuns(r)
    setAudit(history)
  }, [query])
  useEffect(() => {
    void Promise.resolve()
      .then(reload)
      .catch((e) => setError(String(e)))
  }, [reload])
  useEffect(() => {
    if (!diagnostic || diagnostic.status !== "running") return
    let stale = false
    const timer = setInterval(() => {
      aiApi
        .diagnostic(diagnostic.id)
        .then(async (result) => {
          if (stale) return
          setDiagnostic(result)
          const credential = diagnosticInput?.credential_id
          if (credential)
            setSessionDiagnostics((previous) => ({
              ...previous,
              [credential]: result,
            }))
          if (result.status !== "running") await reload()
        })
        .catch((e) => setError(String(e)))
    }, 1500)
    return () => {
      stale = true
      clearInterval(timer)
    }
  }, [diagnostic, diagnosticInput, reload])
  const action = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    setError("")
    setMessage("")
    try {
      await fn()
    } catch (e) {
      setError(String(e))
    } finally {
      setBusy(false)
    }
  }
  const perform = async (input: DiagnosticInput) => {
    if (startingRef.current || diagnostic?.status === "running") {
      throw new Error("A test is already running.")
    }
    startingRef.current = true
    setStartingDiagnostic(true)
    try {
      const started = await aiApi.diagnose(input)
      setDiagnosticInput(input)
      setDiagnostic(started)
      if (input.credential_id) {
        const credential = input.credential_id
        setSessionDiagnostics((previous) => ({
          ...previous,
          [credential]: started,
        }))
      }
      if (input.action === "flow") setSection("diagnostics")
      if (started.status !== "running") await reload()
    } finally {
      setStartingDiagnostic(false)
      startingRef.current = false
    }
  }
  const chooseFlow = async (id: string) => {
    const [selected, history] = id
      ? await Promise.all([aiApi.flow(id), aiApi.versions(id)])
      : [null, []]
    setFlow(selected)
    setVersions(history)
    setFlowDirty(false)
    setFaults({})
  }
  const guardDraft = (navigate: () => void) => {
    if (section === "flows" && flowDirty) setLeaveDraft(() => navigate)
    else navigate()
  }
  const selectSection = (next: string) => {
    if (section === next) return
    guardDraft(() => {
      setSection(next)
      setFlowDirty(false)
      if (next === "diagnostics" && flow) void action(() => chooseFlow(flow.id))
      if (next === "flows" && !flow && flows.length) {
        void action(() => chooseFlow(assignments.review || flows[0].id))
      }
    })
  }
  const createFlow = () => guardDraft(() => {
    setFlow({ id: "", name: "", version: 0, nodes: [], edges: [] })
    setDraftKey((current) => current + 1)
    setVersions([])
    setFlowDirty(false)
    setFaults({})
  })
  const publishFlow = async (draft: Flow) => {
    const result = await aiApi.saveFlow(draft)
    const published = { ...draft, id: result.id, version: draft.version + 1 }
    setFlows((previous) => [...previous.filter((entry) => entry.id !== published.id), {
      id: published.id, name: published.name, version: published.version,
    }].sort((left, right) => left.name.localeCompare(right.name, "en-US")))
    setFlow(published)
    setVersions((previous) => [published.version, ...previous])
    setFlowDirty(false)
    setMessage(draft.id ? "New version published." : "Flow published. You can now assign it to a scenario.")
  }
  const activeConnections = connections.filter(
    (connection) => connectionState(connection, now) === "ready"
  )
  const assignedCount = Object.keys(assignments).length
  const scenarioCount = Object.keys(status?.scenarios || {}).length
  if (!can("ai.view"))
    return (
      <div className="p-6">
        You need the ai.view permission to view this section.
      </div>
    )
  if (!status)
    return (
      <div className="mx-auto max-w-7xl space-y-4 p-6">
        <h1 className="text-2xl font-semibold">AI connections and flows</h1>
        {error ? (
          <>
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
            <Button variant="outline" onClick={() => void action(reload)}>
              Try again
            </Button>
          </>
        ) : (
          <p
            role="status"
            className="flex items-center gap-2 text-sm text-muted-foreground"
          >
            <Loader2 className="size-4 animate-spin" />
            Loading your connections and flows…
          </p>
        )}
      </div>
    )
  return (
    <div className="mx-auto w-full max-w-7xl space-y-6 px-4 py-5 sm:px-6 lg:px-8">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <span className="grid size-10 shrink-0 place-items-center rounded-xl border border-sky-600/25 bg-sky-600/10 text-sky-800 dark:text-sky-300">
            <Sparkles aria-hidden="true" className="size-5" />
          </span>
          <div className="min-w-0">
            <h1 className="text-xl font-semibold tracking-tight sm:text-2xl">AI connections and flows</h1>
            <p className="mt-1 text-sm text-muted-foreground">Manage your accounts and the order in which MIRA uses models.</p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="outline" className={status.mode === "managed" ? successTone : pendingTone}>
            <Database aria-hidden="true" className="size-3.5" />
            {status.mode === "managed" ? "Configuration active" : "Activation pending"}
          </Badge>
          <Button type="button" variant="outline" className="h-8 px-2.5" disabled={busy} onClick={() => void action(reload)}>
            <RefreshCw aria-hidden="true" className={busy ? "motion-safe:animate-spin" : undefined} />Refresh
          </Button>
        </div>
      </header>
      {status?.mode === "legacy" && (
        <div className="rounded-2xl border bg-muted/20 p-4 sm:p-5">
          <p className="font-medium">Set up MIRA in three steps</p>
          <p className="mt-1 text-sm text-muted-foreground">
            MIRA will use the existing configuration until you finish activation.
          </p>
          <div className="mt-4 grid gap-3 sm:grid-cols-3">
            {[
              {
                label: "Connect your accounts",
                done: connections.some((c) => c.credentials.length > 0),
                text: "Sign in with the provider or import a key.",
              },
              {
                label: "Test and activate",
                done: activeConnections.length > 0,
                text: "Test a model and activate its credential.",
              },
              {
                label: "Activate your flows",
                done: false,
                text: "Assign flows to scenarios and finish setup.",
              },
            ].map((step, i) => (
              <div key={step.label} className="flex gap-2.5">
                <span
                  className={`flex size-6 shrink-0 items-center justify-center rounded-full text-xs font-medium ${step.done ? successTone : "border bg-background"}`}
                >
                  {step.done ? <Check className="size-3.5" /> : i + 1}
                </span>
                <div>
                  <p className="text-sm font-medium">{step.label}</p>
                  <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
                    {step.text}
                  </p>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
      <nav aria-label="AI settings sections" className="flex flex-wrap gap-1.5 rounded-xl border bg-muted/20 p-1.5">
        {[
          { key: "connections", label: "Connections", icon: KeyRound },
          { key: "flows", label: "Flows and fallbacks", icon: Route },
          { key: "diagnostics", label: "Diagnostics", icon: FlaskConical },
        ].map(({ key, label, icon: Icon }) => (
          <Button key={key} type="button" variant="ghost" aria-current={section === key ? "page" : undefined}
            disabled={busy} onClick={() => selectSection(key)}
            className="h-9 px-3 text-sm aria-[current=page]:bg-sky-600/10 aria-[current=page]:text-sky-900 dark:aria-[current=page]:text-sky-200">
            <Icon aria-hidden="true" className="size-4" />{label}
          </Button>
        ))}
      </nav>
      <ConfirmDialog open={leaveDraft !== null} onOpenChange={(open) => { if (!open) setLeaveDraft(null) }}
        title="Leave the flow editor?" description="This draft has unpublished changes."
        confirmLabel="Discard changes" cancelLabel="Keep editing"
        onConfirm={() => {
          const navigate = leaveDraft
          setLeaveDraft(null)
          navigate?.()
        }} />
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {message && (
        <p role="status" className="text-sm">
          {message}
        </p>
      )}
      {section === "connections" && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-lg font-semibold">Saved connections</h2>
                <Badge variant="outline">{activeConnections.length} of {connections.length} ready</Badge>
              </div>
              <p className="mt-1 text-sm text-muted-foreground">Star a session to give it priority in adaptive flows. Open it to check access or edit its plan price.</p>
            </div>
            <Button
              className="h-9 px-3"
              aria-expanded={showConnectionForm}
              disabled={!can("ai.credentials.manage")}
              onClick={() => setShowConnectionForm((value) => !value)}
            >
              <Plus className="mr-2 size-4" />
              {showConnectionForm ? "Close form" : "Add connection"}
            </Button>
          </div>
          {(showConnectionForm ||
            (connections.length === 0 && can("ai.credentials.manage"))) && (
            <Card className="rounded-2xl border">
              <CardHeader>
                <CardTitle className="text-base">Add a connection</CardTitle>
                <p className="text-sm text-muted-foreground">
                  Give this account a name so you can identify it in your flows.
                </p>
              </CardHeader>
              <CardContent>
                <form
                  className="grid items-end gap-3 md:grid-cols-3"
                  onSubmit={(e) => {
                    e.preventDefault()
                    void action(async () => {
                      const created = await aiApi.saveConnection({
                        name: connectionName.trim(),
                        provider,
                        base_url: endpoint,
                        region,
                        enabled: true,
                      })
                      setConnectionName("")
                      setShowConnectionForm(false)
                      setFirstConnection(created.id)
                      await reload()
                      setMessage(
                        "Connection created. Sign in or import the account credential to continue."
                      )
                    })
                  }}
                >
                  <div className="space-y-1">
                    <Label htmlFor="new-connection-name">
                      Connection name
                    </Label>
                    <Input
                      id="new-connection-name"
                      required
                      maxLength={120}
                      value={connectionName}
                      onChange={(e) => setConnectionName(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor="new-connection-provider">Provider</Label>
                    <select
                      id="new-connection-provider"
                      className={selectClass}
                      value={provider}
                      onChange={(e) => setProvider(e.target.value)}
                    >
                      {[
                        "claude-cli",
                        "codex-cli",
                        "openai",
                        "responses",
                        "bedrock",
                      ].map((p) => (
                        <option key={p} value={p}>
                          {providerNames[p] || p}
                        </option>
                      ))}
                    </select>
                  </div>
                  {["openai", "responses"].includes(provider) && (
                    <div className="space-y-1">
                      <Label htmlFor="new-connection-endpoint">Endpoint</Label>
                      <Input
                        id="new-connection-endpoint"
                        required
                        type="url"
                        value={endpoint}
                        onChange={(e) => setEndpoint(e.target.value)}
                      />
                    </div>
                  )}
                  {provider === "bedrock" && (
                    <div className="space-y-1">
                      <Label htmlFor="new-connection-region">AWS region</Label>
                      <Input
                        id="new-connection-region"
                        value={region}
                        onChange={(e) => setRegion(e.target.value)}
                      />
                    </div>
                  )}
                  <Button
                    type="submit"
                    disabled={
                      !can("ai.credentials.manage") ||
                      busy ||
                      !connectionName.trim()
                    }
                  >
                    Create connection
                  </Button>
                </form>
              </CardContent>
            </Card>
          )}
          <div className="grid min-w-0 items-start gap-4">
            {[...connections]
              .sort(
                (a, b) =>
                  Number(b.id === firstConnection) -
                  Number(a.id === firstConnection)
              )
              .map((c) => (
                <ConnectionCard
                  key={c.id}
                  connection={c}
                  canManage={can("ai.credentials.manage")}
                  canTest={can("ai.diagnostics.run")}
                  reload={reload}
                  perform={perform}
                  diagnostics={sessionDiagnostics}
                  now={now}
                  testing={
                    startingDiagnostic || diagnostic?.status === "running"
                  }
                />
              ))}
          </div>
          {user?.is_admin && status?.mode !== "managed" && (
            <Card>
              <CardHeader>
                <CardTitle className="text-base">
                  Activate MIRA flows
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                <p className="text-sm text-muted-foreground">
                  After activating your accounts and testing the models, activate the flows assigned to each scenario. MIRA will then use the configuration stored in the database.
                </p>
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="outline"
                    disabled={busy}
                    onClick={() =>
                      void action(async () => {
                        await aiApi.migrate()
                        await reload()
                        setMessage(
                          "Configuration imported. Test and activate the imported credentials."
                        )
                      })
                    }
                  >
                    Import current configuration
                  </Button>
                  <Button
                    disabled={busy}
                    onClick={() =>
                      void action(async () => {
                        await aiApi.activate()
                        await reload()
                        setMessage("Database configuration activated.")
                      })
                    }
                  >
                    Activate MIRA configuration
                  </Button>
                </div>
              </CardContent>
            </Card>
          )}
        </>
      )}
      {section === "flows" && (
        <section aria-labelledby="flow-settings-heading" className="min-w-0 space-y-4">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <h2 id="flow-settings-heading" className="text-lg font-semibold">AI flows</h2>
              <p className="mt-1 text-sm text-muted-foreground">Arrange models in the order MIRA should try them and assign the flow to a scenario.</p>
            </div>
            <Button type="button" className="h-9 px-3" disabled={!can("ai.flows.manage") || busy} onClick={createFlow}>
              <Plus aria-hidden="true" />New flow
            </Button>
          </div>
          {(flows.length > 0 || !!flow) && (
            <div className="grid gap-3 rounded-xl border bg-muted/15 p-3 sm:grid-cols-[1fr_14rem] sm:p-4">
              <div className="min-w-0 space-y-1">
                <Label htmlFor="ai-flow-selection">Saved flow</Label>
                <select id="ai-flow-selection" className={selectClass} value={flow?.id || ""} disabled={busy}
                  onChange={(event) => {
                    const id = event.target.value
                    guardDraft(() => void action(() => chooseFlow(id)))
                  }}>
                  <option value="">{flow && !flow.id ? "New draft" : "Choose a flow"}</option>
                  {flows.map((entry) => <option key={entry.id} value={entry.id}>{entry.name} · v{entry.version}</option>)}
                </select>
              </div>
              {!!flow?.id && (
                <div className="min-w-0 space-y-1">
                  <Label htmlFor="ai-flow-version">Version</Label>
                  <select id="ai-flow-version" className={selectClass} value={flow.version} disabled={busy}
                    onChange={(event) => {
                      const version = Number(event.target.value)
                      const flowId = flow.id
                      guardDraft(() => void action(async () => {
                        setFlow(await aiApi.flow(flowId, version))
                        setFlowDirty(false)
                      }))
                    }}>
                    {versions.map((version) => (
                      <option key={version} value={version}>
                        v{version} {version === flows.find((entry) => entry.id === flow.id)?.version ? "· Current" : "· Historical"}
                      </option>
                    ))}
                  </select>
                </div>
              )}
            </div>
          )}
          {flow ? (
            <FlowEditor
              key={flow.id ? flow.id + "-" + flow.version : "draft-" + draftKey}
              flow={flow}
              connections={connections}
              now={now}
              editable={can("ai.flows.manage") && (!flow.id || flow.version === flows.find((entry) => entry.id === flow.id)?.version)}
              onDirtyChange={setFlowDirty}
              save={publishFlow}
            />
          ) : (
            <p className="rounded-xl border border-dashed px-4 py-6 text-sm text-muted-foreground">
              {busy ? "Loading flow…" : flows.length ? "Choose a flow to view or edit its execution order." : "No flows have been published. Choose a connection and primary model to get started."}
            </p>
          )}
          <details className="group/assign rounded-xl border bg-card">
            <summary className="flex cursor-pointer list-none flex-wrap items-center gap-2 rounded-xl px-4 py-3 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring [&::-webkit-details-marker]:hidden">
              <ChevronDown aria-hidden="true" className="size-4 transition-transform group-open/assign:rotate-180 motion-reduce:transition-none" />
              <span className="font-semibold">Scenario assignments</span>
              <Badge variant="outline">{assignedCount} of {scenarioCount} assigned</Badge>
            </summary>
            <div className="space-y-3 border-t p-4">
              <div className="grid gap-3 sm:grid-cols-2">
                {Object.entries(status.scenarios).map(([scenario, label]) => (
                  <div key={scenario} className="min-w-0 space-y-1">
                    <Label htmlFor={"ai-scenario-" + scenario}>{scenarioNames[scenario] ?? label}</Label>
                    <select id={"ai-scenario-" + scenario} disabled={!can("ai.flows.manage") || busy}
                      className={selectClass} value={assignments[scenario] || ""}
                      onChange={(event) => setAssignments((previous) => ({ ...previous, [scenario]: event.target.value }))}>
                      <option value="" disabled>Choose a flow</option>
                      {flows.map((entry) => <option key={entry.id} value={entry.id}>{entry.name}</option>)}
                    </select>
                  </div>
                ))}
              </div>
              <Button disabled={!can("ai.flows.manage") || busy || !flows.length}
                onClick={() => void action(async () => {
                  await aiApi.assign(assignments)
                  setMessage("Assignments saved.")
                })}>Save assignments</Button>
            </div>
          </details>
        </section>
      )}
      {section === "diagnostics" && (
        <>
          <Card>
            <CardHeader>
              <CardTitle className="text-base">
                Test a published flow
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <select
                aria-label="Flow to test"
                className={selectClass}
                value={flow?.id || ""}
                onChange={(e) => void action(() => chooseFlow(e.target.value))}
              >
                <option value="">Choose a flow</option>
                {flows.map((f) => (
                  <option key={f.id} value={f.id}>
                    {f.name} · v{f.version}
                  </option>
                ))}
              </select>
              {flow?.routing === "adaptive" && (
                <select aria-label="Review stage to test" className={selectClass} value={testScenario}
                  onChange={(event) => setTestScenario(event.target.value)}>
                  {Object.entries(scenarioNames).filter(([name]) => name !== "diagnostic").map(([name, label]) => (
                    <option key={name} value={name}>{label}</option>
                  ))}
                </select>
              )}
              <select
                aria-label="Test mode"
                className={selectClass}
                value={mode}
                onChange={(e) =>
                  setMode(e.target.value as "simulation" | "real")
                }
              >
                <option value="simulation">
                  Simulation · leaves live connection health unchanged
                </option>
                <option value="real">
                  Live test · uses provider quota
                </option>
              </select>
              {mode === "simulation" &&
                flow?.nodes.map((n) => (
                  <div key={n.id} className="flex items-center gap-3">
                    <Label className="min-w-36">{n.name}</Label>
                    <select
                      className={selectClass}
                      value={faults[n.id] || "success"}
                      onChange={(e) =>
                        setFaults((previous) => ({
                          ...previous,
                          [n.id]: e.target.value,
                        }))
                      }
                    >
                      {[
                        ["success", "Valid response"],
                        ["quota", "Quota exhausted"],
                        ["auth", "Invalid authentication"],
                        ["timeout", "Timeout"],
                        ["invalid", "Invalid response"],
                      ].map(([key, label]) => (
                        <option key={key} value={key}>
                          {label}
                        </option>
                      ))}
                    </select>
                  </div>
                ))}
              <Button
                disabled={
                  !can("ai.diagnostics.run") ||
                  !flow?.id ||
                  busy ||
                  diagnostic?.status === "running"
                }
                onClick={() =>
                  void action(() =>
                    perform({ mode, flow_id: flow!.id, action: "flow", faults,
                      scenario: flow?.routing === "adaptive" ? testScenario : undefined })
                  )
                }
              >
                Test flow
              </Button>
              {diagnostic?.status === "running" && (
                <Button
                  variant="outline"
                  onClick={() =>
                    void action(() => aiApi.cancelDiagnostic(diagnostic.id))
                  }
                >
                  Cancel run
                </Button>
              )}
              {diagnostic?.error && <p role="alert">{diagnostic.error}</p>}
            </CardContent>
          </Card>
          {diagnostic?.result && <RunTrace run={diagnostic.result} />}
          {diagnostic?.status === "running" && (
            <p role="status">Test in progress…</p>
          )}
          {query.get("job") && (
            <p className="text-sm">
              Advisory job traces {query.get("job")} ·{" "}
              <Link className="underline" to="/advisory-jobs">
                Back to jobs
              </Link>
            </p>
          )}
          <div className="flex items-center justify-between">
            <h2 className="font-semibold">Run history</h2>
            <Button variant="ghost" onClick={() => void action(reload)}>
              Refresh
            </Button>
          </div>
          {runs.map((r) => (
            <details key={r.id} open={query.get("run") === r.id}>
              <summary className="cursor-pointer rounded-md border p-3 text-sm">
                {date(r.created_at)} · {r.scenario} · {r.mode} ·{" "}
                {statusLabel[r.status] || r.status} · {r.steps.length} steps
              </summary>
              <RunTrace run={r} />
            </details>
          ))}
          {runs.length === 0 && (
            <p className="text-sm text-muted-foreground">
              No traces are available for this selection.
            </p>
          )}
          <details>
            <summary className="cursor-pointer font-semibold">
              Administrative activity
            </summary>
            <div className="mt-3 max-h-96 overflow-auto text-xs">
              {audit.map((a) => (
                <p key={a.id} className="border-b py-2">
                  {date(a.created_at)} · user {a.actor} · {a.action} ·{" "}
                  {a.resource}
                </p>
              ))}
            </div>
          </details>
        </>
      )}
    </div>
  )
}
