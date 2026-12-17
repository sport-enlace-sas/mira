import assert from "node:assert/strict"
import { after, before, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router"
import { createServer } from "vite"

function job(id, extra = {}) {
  return {
    id, platform: "github", owner: "acme", repo: "shop", pr_number: 7,
    pr_title: "Update totals", pr_url: "https://github.com/acme/shop/pull/7",
    head_sha: id.toString(16).repeat(40), base_sha: "a".repeat(40), historical: false,
    status: "pending", attempts: 0, error: "", provider_used: "", fallback_used: false,
    models_attempted: "", audit_duration_ms: 0, input_tokens: 0, output_tokens: 0,
    ocr_status: "disabled", ocr_version: "", ocr_duration_ms: 0, ocr_error: "",
    next_attempt_at: 0, created_at: id, updated_at: id, ...extra,
  }
}

const verifying = {
  counts: { queued: 1, running: 0, confirmed: 0, rejected: 0, inconclusive: 1 },
  retrying: 0, generation: 1, published_generation: 0,
}

const jobs = [
  job(1, { status: "running", historical: true }),
  job(2),
  job(3, { repo: "other", status: "running" }),
  job(4, { owner: "other" }),
  job(5, { platform: "forgejo" }),
  job(6, { pr_number: 8, status: "completed", finding_queue: verifying }),
  job(7, { status: "completed", historical: true, finding_queue: verifying }),
  job(8, { status: "superseded" }),
  job(0),
  job(9, { historical: true }),
]

let server
before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL("../", import.meta.url)),
    logLevel: "error",
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: "custom",
    plugins: [{
      name: "loaded-review-jobs",
      enforce: "pre",
      resolveId(id) { if (id.endsWith("/src/lib/hooks")) return "\0hooks" },
      load(id) {
        if (id === "\0hooks") return `
          export function useDocumentTitle() {}
          export function useAsync() { return { data: ${JSON.stringify(jobs)} } }
        `
      },
    }],
  })
})
after(() => server?.close())

test("PR reviews show one current version per repository and count only live work", async () => {
  const { AuthProvider } = await server.ssrLoadModule("/src/lib/auth.tsx")
  const { ReviewJobsPage } = await server.ssrLoadModule("/src/pages/review-jobs.tsx")
  const html = renderToStaticMarkup(createElement(MemoryRouter, null,
    createElement(AuthProvider, null, createElement(ReviewJobsPage))))
  assert.equal((html.match(/<article /g) ?? []).length, 5)
  assert.match(html, /All<span[^>]*>5</)
  assert.match(html, /Running<span[^>]*>2</)
  assert.match(html, /Queued<span[^>]*>3</)
  assert.match(html, /With issues<span[^>]*>1</)
  assert.ok(html.includes(jobs[1].head_sha))
  for (const stale of [jobs[0], ...jobs.slice(6)]) assert.ok(!html.includes(stale.head_sha))
})

async function renderCard(current, history, matches = new Set()) {
  const { JobCard } = await server.ssrLoadModule("/src/pages/review-jobs.tsx")
  return renderToStaticMarkup(createElement(MemoryRouter, null, createElement(JobCard, {
    job: current, history, matches, open: true, isAdmin: true, canDiagnose: true, refresh: 0, now: 9000,
  })))
}

test("Earlier base and head pairs expose audit evidence without review actions", async () => {
  const current = job(2)
  const earlier = job(7, {
    historical: true, status: "completed", head_sha: current.head_sha, base_sha: "b".repeat(40),
    attempts: 1, finding_queue: verifying,
    audit_totals: { duration_ms: 65000, input_tokens: 3400, output_tokens: 100, tokens_partial: true },
    audit_summary: {
      attempt: 1, worker: 4, status: "completed", models: [], active_stages: [],
      result: {
        coverage_manifest_id: "c".repeat(32), conclusion: "findings",
        report_url: "https://example.com/check/7", report_kind: "check",
      },
    },
    report_delivery: { status: "completed", flows: [], history: [] },
  })
  const html = await renderCard(current, [
    earlier, job(4, { historical: true, status: "cancelling", error: "revision_replaced" }),
    job(1, { status: "superseded" }),
  ])
  assert.match(html, /<summary[^>]*>Version history \(3\)/)
  const history = html.slice(html.indexOf("Version history"), html.indexOf("</details>"))
  assert.ok(history.includes(earlier.head_sha))
  assert.ok(history.includes(earlier.base_sha))
  assert.match(history, /SHA superseded/)
  assert.match(history, /1 min 5 s/)
  assert.match(history, /≥ 3,500 tokens/)
  assert.match(history, /Replaced by a newer revision/)
  assert.match(history, /href="\/advisory-jobs\/coverage\/c{32}"/)
  assert.match(history, /href="\/advisory-jobs\/7\/report"/)
  assert.match(history, /href="https:\/\/example.com\/check\/7"/)
  assert.match(history, /href="\/settings\/ai\?job=7"/)
  assert.doesNotMatch(history, /Retry|Resume|Cancel review|Verifying findings/)
  assert.equal((html.match(/Actions for PR #7/g) ?? []).length, 1)
})

test("A history-only PR cannot run or resume an earlier review", async () => {
  const stale = job(9, { historical: true, status: "failed", attempts: 2 })
  const html = await renderCard(stale, [stale])
  assert.match(html, /History only/)
  assert.ok(html.includes(stale.head_sha))
  assert.doesNotMatch(html, /Actions for PR|Retry|Resume|Cancel review/)
})

test("Searching an earlier SHA opens its history on the current PR", async () => {
  const { reviewList } = await server.ssrLoadModule("/src/pages/review-jobs-list.ts")
  const current = job(2)
  const old = job(8, { status: "superseded", base_sha: "b".repeat(40) })
  const other = job(9, { pr_number: 77, head_sha: old.head_sha })
  const rows = [old, current, other]
  const { results, history, matches } = reviewList(rows, "#7 " + old.head_sha)
  assert.deepEqual(results.map((item) => item.id), [2])
  assert.deepEqual(reviewList(rows, "BBBBBBBB").results.map((item) => item.id), [2])
  const rebased = job(5, { historical: true, head_sha: current.head_sha, base_sha: "d".repeat(40) })
  assert.ok(reviewList([current, rebased], current.head_sha).matches.has(rebased.id))
  const html = await renderCard(current, history.get(current.id), matches)
  assert.match(html, /<details[^>]* open[^>]*><summary[^>]*>Version history/)
  assert.match(html, /Matching SHA/)
  assert.ok(html.includes(old.head_sha))
})

test("Archived workers and models cannot match a current review search", async () => {
  const { reviewList } = await server.ssrLoadModule("/src/pages/review-jobs-list.ts")
  const old = job(7, {
    historical: true, status: "completed", attempts: 1, models_attempted: "older-model",
    audit_summary: { attempt: 1, worker: 12, models: [{ model: "older-model" }] },
  })
  const current = job(3, {
    status: "running", attempts: 1, models_attempted: "current-model",
    audit_summary: { attempt: 1, worker: 1, models: [{ model: "current-model" }] },
  })
  for (const rows of [[old], [old, current]]) {
    assert.deepEqual(reviewList(rows, "worker 12").results, [])
    assert.deepEqual(reviewList(rows, "older-model").results, [])
  }
  assert.deepEqual(reviewList([old, current], "worker 1 current-model").results, [current])
})

test("A newer archived version cannot reactivate an older head-only review", async () => {
  const { reviewList } = await server.ssrLoadModule("/src/pages/review-jobs-list.ts")
  const legacy = job(3, { base_sha: "", status: "cancelled", error: "cancelled_by_user" })
  const latest = job(4, { historical: true, status: "completed" })
  const { results, history } = reviewList([legacy, latest], "#7")
  assert.deepEqual(results.map((item) => item.id), [4])
  const html = await renderCard(results[0], history.get(results[0].id))
  assert.ok(html.includes(legacy.head_sha))
  assert.doesNotMatch(html, /Actions for PR|Retry|Resume/)
})
