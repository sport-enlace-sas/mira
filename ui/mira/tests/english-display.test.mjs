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
