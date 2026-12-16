import { deleteJson, fetchJson, postJson, putJson } from "./http"

export type Credential = {
  id: string
  revision: number
  created_at?: number
  kind: string
  status: string
  renewable: boolean
  assigned_to_reviews?: boolean
  checked_at: number | null
  expires_at?: number | null
  account?: SessionAccount
  settings?: SessionSettings | null
}
export type SessionAccount = {
  name: string | null
  email: string | null
  plan: string | null
  billing: "api_key" | null
  checked: boolean
  checked_at: number | null
}
export type SessionSettings = {
  monthly_amount: string | null
  currency: string
}
export type SessionUsage = {
  email: string | null
  account_name?: string | null
  account_checked_at?: number | null
  plan?: string | null
  weekly: { remaining_percent: number; resets_at: number | null } | null
  windows?: {
    scope: string
    window_minutes: number | null
    used_percent: number
    remaining_percent: number
    resets_at: number | null
  }[]
  stale?: boolean
  checked_at: number | null
  status: "ready" | "partial" | "api_key" | "unavailable" | "busy"
  mira_tokens: {
    input: number | null
    output: number | null
    attempts: number
    reported: number
  }
}
export type Connection = {
  id: string
  name: string
  provider: string
  base_url: string
  region: string
  enabled: boolean
  active_credential: string
  credentials: Credential[]
}
export type FlowNode = {
  id: string
  name: string
  connection_id: string
  model: string
  reasoning_effort: string
  timeout: number
  retries: number
  context_window: number
  routing_profile?: "any" | "routine" | "deep"
  position?: { x: number; y: number }
}
export type Flow = {
  id: string
  name: string
  version: number
  routing?: "ordered" | "adaptive"
  nodes: FlowNode[]
  edges: { source: string; target: string }[]
}
export type Step = {
  credential_id?: string
  selection_reason?: "configured" | "alternate_account" | "pinned_credential" | "account_unavailable"
  selection_detail?: string
  connection_name?: string
  node_id: string
  node_name: string
  model: string
  reasoning_effort: string
  provider: string
  result: string
  phase?: string
  cause: string
  action: string
  duration_ms: number
  attempt: number
  refresh_attempted: boolean
  usage: { prompt_tokens?: number; completion_tokens?: number }
  reset_at?: number
  retry_at?: number
}
export type Run = {
  id: string
  created_at: number
  scenario: string
  flow_id: string
  flow_version: number
  mode: string
  status: string
  routing_profile?: "routine" | "deep"
  steps: Step[]
  job_id: string
  output?: string
}
export type Model = {
  id: string
  name: string
  status: string
  source: string
  reasoning_efforts?: string[]
  context_window?: number
  access?: Record<string, { status?: string; checked_at?: number }>
  quota?: { until?: number }
}
export type ModelCatalog = {
  models: Model[]
  status: string
  checked_at: number | null
  cause?: string
}
export type Login = {
  id: string
  connection_id: string
  status: string
  url?: string
  user_code?: string
  credential_id?: string
  expires_at: number
}
export type Diagnostic = {
  id: string
  status: string
  result?: Run
  error?: string
}
export type DiagnosticInput = {
  mode: "simulation" | "real"
  flow_id?: string
  scenario?: string
  connection_id?: string
  credential_id?: string
  model?: string
  reasoning_effort?: string
  action: "connection" | "model" | "rotation" | "flow"
  faults?: Record<string, string>
  prompt?: string
}

const credentialQuery = (credential?: string) =>
  credential ? `?credential_id=${encodeURIComponent(credential)}` : ""

export const aiApi = {
  status: () =>
    fetchJson<{
      mode: string
      permissions: string[]
      scenarios: Record<string, string>
      key_present: boolean
    }>("/api/ai/status"),
  connections: () => fetchJson<Connection[]>("/api/ai/connections"),
  saveConnection: (
    body: Omit<Connection, "id" | "credentials" | "active_credential">,
    id?: string
  ) =>
    id
      ? putJson<{ id: string }>(`/api/ai/connections/${id}`, body)
      : postJson<{ id: string }>("/api/ai/connections", body),
  deleteConnection: (id: string) => deleteJson(`/api/ai/connections/${id}`),
  importCredential: (id: string, kind: string, secret: unknown) =>
    postJson<{ id: string }>(`/api/ai/connections/${id}/credentials`, {
      kind,
      secret,
    }),
  sessionUsage: (connection: string, credential: string) =>
    fetchJson<SessionUsage>(
      `/api/ai/connections/${connection}/credentials/${credential}/usage`
    ),
  activateCredential: (connection: string, credential: string) =>
    postJson(
      `/api/ai/connections/${connection}/credentials/${credential}/activate`,
      {}
    ),
  saveSessionSettings: (connection: string, credential: string, settings: SessionSettings) =>
    putJson(`/api/ai/connections/${connection}/credentials/${credential}/settings`, settings),
  deleteCredential: (connection: string, credential: string) =>
    deleteJson(`/api/ai/connections/${connection}/credentials/${credential}`),
  models: (id: string, credential?: string) =>
    fetchJson<ModelCatalog>(
      `/api/ai/connections/${id}/models${credentialQuery(credential)}`
    ),
  refreshModels: (id: string, credential?: string) =>
    postJson<ModelCatalog>(
      `/api/ai/connections/${id}/models/refresh${credentialQuery(credential)}`,
      {}
    ),
  login: (id: string) => postJson<Login>(`/api/ai/connections/${id}/login`, {}),
  resumeLogin: (id: string) =>
    fetchJson<Login | null>(`/api/ai/connections/${id}/login`),
  loginStatus: (id: string) => fetchJson<Login>(`/api/ai/logins/${id}`),
  loginCode: (id: string, code: string) =>
    postJson<Login>(`/api/ai/logins/${id}/code`, { code }),
  cancelLogin: (id: string) => deleteJson(`/api/ai/logins/${id}`),
  flows: () =>
    fetchJson<Pick<Flow, "id" | "name" | "version">[]>("/api/ai/flows"),
  flow: (id: string, version?: number) =>
    fetchJson<Flow>(
      `/api/ai/flows/${id}${version ? `?version=${version}` : ""}`
    ),
  versions: (id: string) => fetchJson<number[]>(`/api/ai/flows/${id}/versions`),
  saveFlow: (flow: Flow) => {
    const body = {
      name: flow.name,
      routing: flow.routing ?? "ordered",
      nodes: flow.nodes,
      edges: flow.edges,
      expected_version: flow.version,
    }
    return flow.id
      ? putJson<{ id: string }>(`/api/ai/flows/${flow.id}`, body)
      : postJson<{ id: string }>("/api/ai/flows", body)
  },
  assignments: () => fetchJson<Record<string, string>>("/api/ai/assignments"),
  assign: (body: Record<string, string>) =>
    putJson("/api/ai/assignments", body),
  diagnose: (body: DiagnosticInput) =>
    postJson<Diagnostic>("/api/ai/diagnostics/start", body),
  diagnostic: (id: string) =>
    fetchJson<Diagnostic>(`/api/ai/diagnostics/${id}`),
  cancelDiagnostic: (id: string) => deleteJson(`/api/ai/diagnostics/${id}`),
  runs: (job?: string) =>
    fetchJson<Run[]>(
      `/api/ai/runs${job ? `?job_id=${encodeURIComponent(job)}` : ""}`
    ),
  run: (id: string) => fetchJson<Run>(`/api/ai/runs/${id}`),
  audit: () =>
    fetchJson<
      {
        id: string
        actor: number
        action: string
        resource: string
        created_at: number
      }[]
    >("/api/ai/audit"),
  migrate: () => postJson("/api/ai/migration/prepare", {}),
  activate: () => postJson("/api/ai/activate", {}),
  permissions: (id: number, permissions: string[]) =>
    putJson(`/api/ai/users/${id}/permissions`, { permissions }),
}
