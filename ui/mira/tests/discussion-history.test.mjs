import assert from "node:assert/strict"
import { test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"

test("discussion history separates earlier closure from the current code verdict", async (t) => {
  const server = await createServer({
    root: fileURLToPath(new URL("../", import.meta.url)),
    logLevel: "error",
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: "custom",
  })
  t.after(() => server.close())
  const { DiscussionHistory } = await server.ssrLoadModule("/src/pages/review-coverage.tsx")
  const render = (item) => renderToStaticMarkup(createElement(DiscussionHistory, { item }))
  assert.equal(render({}), "")
  const history = {
    considered: 2, comparison: "repeat", closure: "intentional",
    outcomes: [{ pr_number: 7, comment_id: 93, closure: "intentional", comparison: "repeat", reply: "private text" },
               { pr_number: 5, comment_id: 90, closure: "fixed", comparison: "distinct" }],
  }
  const markup = render({ thread_history: history, thread_delivery: { linked: true } })
  assert.match(markup, /Existing conversation/)
  assert.match(markup, /Closed as intentional/)
  assert.match(markup, /Different issue/)
  assert.doesNotMatch(markup, /private text/)
  assert.doesNotMatch(render({thread_history: history}), /Existing conversation/)
})

