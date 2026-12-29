import assert from "node:assert/strict"
import { after, before, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"

let server
before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL("../", import.meta.url)),
    logLevel: "error",
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: "custom",
  })
})
after(() => server?.close())

test("review metrics use English even when the user's system locale is Spanish", async () => {
  const { TOKEN_FORMATTER, formatDuration, relativeTime } =
    await server.ssrLoadModule("/src/pages/advisory-format.ts")
  assert.equal(TOKEN_FORMATTER.format(1234567), "1,234,567")
  assert.equal(formatDuration(1500), "1.5 s")
  assert.equal(relativeTime(0, 120_000), "2 minutes ago")
})

test("the session usage panel starts with English instructions and an English accessible name", async () => {
  const { SessionUsagePanel } = await server.ssrLoadModule("/src/pages/ai-session-usage.tsx")
  const html = renderToStaticMarkup(createElement(SessionUsagePanel, { connectionId: "c", credentialId: "s" }))
  assert.match(html, /aria-label="Account and usage"/)
  assert.match(html, /Checking session/)
})

test("the account panel shows each provider window and marks old limits", async () => {
  const { SessionUsageDetails } = await server.ssrLoadModule("/src/pages/ai-session-usage.tsx")
  assert.ok(SessionUsageDetails, "the account panel must expose provider limits and recorded demand")
  const html = renderToStaticMarkup(createElement(SessionUsageDetails, { usage: {
    status: "partial", stale: true, email: "operator@example.test", weekly: null, checked_at: 86400,
    windows: [
      { scope: "account", window_minutes: 300, used_percent: 25, remaining_percent: 75, resets_at: 172800 },
      { scope: "opus", window_minutes: 10080, used_percent: 100, remaining_percent: 0, resets_at: null },
    ],
    mira_tokens: { input: 500, output: 100, attempts: 1, reported: 1 },
  } }))
  for (const text of ["5-hour window", "7-day window", "Opus", "75% remaining", "0% remaining",
                      "25% used", "100% used", "Reset time not reported", "Last known limits",
                      "operator@example.test", "1970-01-02T00:00:00.000Z", "1970-01-03T00:00:00.000Z"]) {
    assert.ok(html.includes(text), text)
  }
  assert.equal((html.match(/<meter /g) ?? []).length, 2)
})

test("missing provider quotas preserve recorded demand and unknown token counts", async () => {
  const { SessionUsageDetails } = await server.ssrLoadModule("/src/pages/ai-session-usage.tsx")
  assert.ok(SessionUsageDetails, "recorded demand must be available independently of provider limits")
  const usage = {
    status: "unavailable", email: null, weekly: null, windows: [], checked_at: null, stale: false,
    mira_tokens: { input: 1234, output: null, attempts: 2, reported: 0 },
  }
  const html = renderToStaticMarkup(createElement(SessionUsageDetails, { usage }))
  assert.ok(html.includes("Provider limits unavailable"))
  assert.match(html, /Input tokens<\/dt><dd[^>]*>1,234</)
  assert.match(html, /Output tokens<\/dt><dd[^>]*>Not reported</)
  assert.ok(html.includes("0 of 2 attempts reported both counts"))
  assert.ok(!html.includes("<meter "))

  const empty = renderToStaticMarkup(createElement(SessionUsageDetails, { usage: {
    ...usage, status: "api_key", mira_tokens: { input: null, output: null, attempts: 0, reported: 0 },
  } }))
  assert.ok(empty.includes("No recorded attempts"))
  assert.match(empty, /Input tokens<\/dt><dd[^>]*>0</)
  assert.match(empty, /Output tokens<\/dt><dd[^>]*>0</)
})

test("older weekly snapshots still show the provider's reported remaining quota", async () => {
  const { SessionUsageDetails } = await server.ssrLoadModule("/src/pages/ai-session-usage.tsx")
  assert.ok(SessionUsageDetails, "weekly snapshots must remain readable")
  const html = renderToStaticMarkup(createElement(SessionUsageDetails, { usage: {
    status: "ready", email: null, weekly: { remaining_percent: 65, resets_at: null }, checked_at: 86400,
    mira_tokens: { input: 7, output: 2, attempts: 1, reported: 1 },
  } }))
  assert.ok(html.includes("7-day window"))
  assert.ok(html.includes("65% remaining"))
  assert.ok(html.includes("35% used"))
})

test("run traces explain stored cause codes in English and preserve operator-provided names", async () => {
  const { RunTrace } = await server.ssrLoadModule("/src/pages/ai.tsx")
  const run = {
    id: "r", mode: "simulation", scenario: "review", status: "skipped", flow_version: 2,
    steps: [{
      node_id: "primary", node_name: "Modelo del equipo", connection_name: "Cuenta de pagos",
      provider: "codex-cli", model: "modelo/primario", reasoning_effort: "high",
      result: "skipped", cause: "capacity_busy", action: "", attempt: 1, usage: {},
    }],
  }
  const html = renderToStaticMarkup(createElement(RunTrace, { run }))
  assert.match(html, /Another review is using this connection/)
  for (const original of ["Modelo del equipo", "Cuenta de pagos", "modelo/primario"]) {
    assert.ok(html.includes(original))
  }
})

test("run traces identify alternate accounts with the saved session's short reference", async () => {
  const { RunTrace } = await server.ssrLoadModule("/src/pages/ai.tsx")
  const step = {
    node_id: "review", node_name: "Review", connection_name: "Review accounts", provider: "codex-cli",
    model: "review-model", reasoning_effort: "high", result: "success", attempt: 1,
    duration_ms: 321, usage: {}, cause: "", action: "",
  }
  const render = (selection) => renderToStaticMarkup(createElement(RunTrace, { run: {
    id: "review", mode: "real", scenario: "review", status: "success", flow_version: 1,
    steps: [{ ...step, ...selection }],
  } }))
  const alternate = render({ credential_id: "f4e57d2c-example", selection_reason: "alternate_account" })
  assert.ok(alternate.includes("f4e57d2c"))
  assert.ok(alternate.includes("Alternate account for this model"))
  assert.ok(!alternate.includes("f4e57d2c-example"))
  for (const [detail, explanation] of [
    ["previous_account_unavailable", "Previous account unavailable"],
    ["preferred_account_unavailable", "Preferred account unavailable"],
    ["preferred_account_quota", "Preferred account on cooldown"],
    ["preferred_account_busy", "Preferred account busy"],
    ["model_access", "Model access took priority"],
    ["available_capacity", "Available capacity"],
  ]) {
    const html = render({ credential_id: "f4e57d2c-example", selection_reason: "alternate_account", selection_detail: detail })
    assert.ok(html.includes(explanation), detail)
    assert.ok(!html.includes(detail))
  }
  const preferred = render({ credential_id: "f4e57d2c-example", selection_reason: "configured", selection_detail: "preferred_account" })
  assert.ok(preferred.includes("Configured account"))
  assert.ok(!preferred.includes("Alternate account"))
  const pinned = render({ credential_id: "89b3d18b-example", selection_reason: "pinned_credential" })
  assert.ok(pinned.includes("Pinned session"))
  assert.ok(!pinned.includes("Alternate account"))
  assert.ok(!render({}).includes("Alternate account"))
})

test("coverage disclosures only open categories that contain evidence", async () => {
  const { CoveragePaths } = await server.ssrLoadModule("/src/pages/review-coverage.tsx")
  for (const status of ["reviewed", "ignored", "pending", "failed"]) {
    assert.equal(renderToStaticMarkup(createElement(CoveragePaths, { status, rows: [] })), "")
  }
  const row = { path: "receipts.snapshot.json", reason: "Generated snapshot" }
  const html = renderToStaticMarkup(createElement(CoveragePaths, { status: "ignored", rows: [row] }))
  assert.match(html, /Ignored files \(1\)/)
  assert.match(html, /receipts\.snapshot\.json/)
  assert.match(html, /Generated snapshot/)
})

test("finding verification distinguishes a retry from a human evidence decision", async () => {
  const { FindingVerificationProgress } = await server.ssrLoadModule("/src/components/finding-verification-progress.tsx")
  const html = renderToStaticMarkup(createElement(FindingVerificationProgress, { queue: {
    counts: { queued: 2, running: 1, confirmed: 3, rejected: 4, inconclusive: 5 }, retrying: 1,
    generation: 8, published_generation: 7, publication_error: "audit_comment_mismatch",
  } }))
  for (const label of ["12 of 15 checked", "2 queued", "1 in progress", "3 confirmed", "4 dismissed", "5 possible findings",
                       "1 scheduled for retry", "GitHub delivery is pending"]) assert.ok(html.includes(label), label)
})

test("the verifier shows pinned unit boundaries and distinguishes a partial read", async () => {
  const { InspectedUnits } = await server.ssrLoadModule("/src/pages/review-coverage.tsx")
  const sha = "a".repeat(40)
  const unit = { repository: "acme/shop", sha, path: "checkout.spec.ts", kind: "test", line: 68, end_line: 80 }
  const html = renderToStaticMarkup(createElement(InspectedUnits, {
    platform: "github", sources: [
      {...unit, complete: true, read_ranges: [[68, 80]]},
      {...unit, line: 120, end_line: 150, complete: false, read_ranges: [[120, 125], [149, 150]]},
    ],
  }))
  for (const text of ["Inspected tests and functions", "#L68-L80", "Read in full",
                      "#L120-L150", "Partial read", "120–125, 149–150"]) assert.ok(html.includes(text), text)
  assert.equal(renderToStaticMarkup(createElement(InspectedUnits, { sources: [unit] })), "")
})

test("technical blocks remain unverified and separate from review questions", async () => {
  const { FindingVerificationProgress } = await server.ssrLoadModule("/src/components/finding-verification-progress.tsx")
  const html = renderToStaticMarkup(createElement(FindingVerificationProgress, { queue: {
    counts: { queued: 0, running: 0, confirmed: 1, rejected: 2, inconclusive: 4 },
    technical_blocks: 3, retrying: 0, generation: 8, published_generation: 8,
  } }))
  for (const text of ["4 of 7 checked", "3 technical blocks", "1 possible finding for human review"]) {
    assert.ok(html.includes(text), text)
  }
})
