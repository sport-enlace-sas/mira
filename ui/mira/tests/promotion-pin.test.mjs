import assert from "node:assert/strict"
import { test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"

test("release scope shows both versions and offers pinning only to admins on eligible drift", async (t) => {
  const server = await createServer({
    root: fileURLToPath(new URL("../", import.meta.url)),
    logLevel: "error",
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: "custom",
  })
  t.after(() => server.close())
  const { ReleaseScope } = await server.ssrLoadModule("/src/pages/review-coverage.tsx")
  assert.ok(ReleaseScope)
  const promotion = {
    anchor_base_sha: "a".repeat(40), anchor_head_sha: "b".repeat(40),
    current_base_sha: "c".repeat(40), current_head_sha: "d".repeat(40),
    added_paths: ["new.py"], removed_paths: ["gone.py"], scope_changed: true,
    installation_id: 2, head_branch: "dev", base_branch: "main",
  }
  const render = (admin, extra = {}) => renderToStaticMarkup(createElement(ReleaseScope, {
    admin, manifest: {
      id: "1".repeat(32), platform: "github", repository: "acme/shop", pr_number: 5,
      base_sha: promotion.current_base_sha, head_sha: promotion.current_head_sha,
      job_id: 6, promotion_review: promotion, inventory_complete: true, ...extra,
    },
  }))
  const missing = render(true, { promotion_review: { ...promotion, anchor_inventory_available: false } })
  assert.match(missing, /inventory is unavailable/)
  assert.doesNotMatch(missing, /Paths added/)
  assert.doesNotMatch(render(true, { promotion_review: { ...promotion, anchor_unverified: true } }), /<button|match the pinned/)
  assert.doesNotMatch(render(true, { finding_queue: { counts: { running: 2 } } }), /<button/)
  const html = render(true)
  for (const sha of ["a", "b", "c", "d"]) assert.ok(html.includes(sha.repeat(40)))
  assert.match(html, /new\.py/)
  assert.match(html, /gone\.py/)
  assert.match(html, /Pin current release and re-audit/)
  assert.doesNotMatch(render(false), /<button/)
  assert.doesNotMatch(render(true, { validation: { kind: "historical_replay" } }), /<button/)
  assert.doesNotMatch(render(true, { inventory_complete: false }), /<button/)
  assert.doesNotMatch(render(true, { promotion_review: { ...promotion, scope_changed: false } }), /<button/)
  assert.equal(render(true, { promotion_review: { conflicts: [{}] } }), "")
})
