import type { Connection } from "@/lib/api/ai"

export const selectClass =
  "h-9 w-full min-w-0 rounded-md border border-input bg-background px-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"

export const efforts = ["off", "low", "medium", "high", "xhigh", "max"]

export const statusLabel: Record<string, string> = {
  pending: "Awaiting test",
  ready: "Tested",
  auth_blocked: "Reconnection required",
  listed: "Listed by provider",
  unverified: "Unverified",
  verified: "Access verified",
  success: "Succeeded",
  failed: "Failed",
  skipped: "Skipped",
  cancelled: "Canceled",
  running: "Running",
}

export const issueLabels: Record<string, string> = {
  access: "Model access denied",
  auth: "The connection requires authentication",
  cancelled: "Request canceled",
  capacity_busy: "Another review is using this connection",
  connection_disabled: "Connection disabled",
  context_incompatible: "Context limit exceeded",
  input_too_large: "Request exceeds the input limit",
  invalid: "Invalid model response",
  policy: "Provider declined this request",
  provider: "Provider error",
  quota: "Quota unavailable",
  reasoning_incompatible: "Unsupported reasoning level",
  session_expiring: "Session needs renewal before this request",
  session_timeout: "Timed out waiting for a connection",
  timeout: "Timed out waiting for the model",
  tools_incompatible: "Unsupported tools",
  vault: "Credential store unavailable",
}

export const providerNames: Record<string, string> = {
  "claude-cli": "Claude",
  "codex-cli": "Codex",
  openai: "OpenAI-compatible API",
  responses: "OpenAI Responses",
  bedrock: "Amazon Bedrock",
}

export const connectionLabels = {
  disabled: "Disabled",
  expired: "Session expired",
  ready: "Ready to use",
  auth_blocked: "Reconnection required",
  inactive: "No active session",
  empty: "No sessions",
} as const

export function connectionState(connection: Connection, now?: number) {
  if (!connection.enabled) return "disabled"
  const active = connection.credentials.find((session) => session.id === connection.active_credential)
  if (active?.expires_at && !active.renewable && now != null && active.expires_at <= now) return "expired"
  if (active?.status === "ready") return "ready"
  if (active?.status === "auth_blocked") return "auth_blocked"
  return connection.credentials.length ? "inactive" : "empty"
}

export const effortNames: Record<string, string> = {
  off: "Automatic",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra high",
  max: "Maximum",
}

export function friendlyError(error: unknown) {
  const message = error instanceof Error ? error.message : String(error)
  try {
    const detail = JSON.parse(message.replace(/^API error \d+: /, "")).detail
    if (typeof detail === "string") return detail
  } catch {
    return message
  }
  return message
}
