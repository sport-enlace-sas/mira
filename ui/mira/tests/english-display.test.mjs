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
