import { GitPullRequest, LoaderCircle, RotateCcw } from "lucide-react"
import { useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api"

function errorDetail(error: unknown) {
  if (error instanceof Error) {
    const body = error.message.match(/^API error \d+: (.*)$/s)?.[1]
    if (body) {
      try {
        const detail = JSON.parse(body).detail
        if (typeof detail === "string") return detail
      } catch {
        // Fall through to the generic error when a proxy returned a non-JSON body.
      }
    }
  }
  return "Couldn't complete the request. Try again."
}

export function ReviewContingency({ onChange }: { onChange: () => void }) {
  const [link, setLink] = useState("")
  const [busy, setBusy] = useState<"audit" | "reaudit" | null>(null)

  async function submit(action: NonNullable<typeof busy>) {
    if (busy || !link.trim()) return
    setBusy(action)
    try {
      const result = await api.queueManualReview(link.trim(), action === "reaudit")
      toast.success("Review queued · " + result.head_sha.slice(0, 12))
      onChange()
    } catch (failure) {
      toast.error(errorDetail(failure))
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="space-y-4 rounded-xl border bg-card p-3.5 sm:p-4" aria-labelledby="pr-manual-title">
      <h2 id="pr-manual-title" className="font-semibold">Manual PR review</h2>
      <form className="space-y-2" onSubmit={(event) => { event.preventDefault(); void submit("audit") }}>
        <label htmlFor="manual-pr-link" className="text-sm font-medium">Pull request URL</label>
        <Input
          id="manual-pr-link" type="url" required value={link} maxLength={1000} spellCheck={false}
          placeholder="https://github.com/owner/repository/pull/123"
          onChange={(event) => setLink(event.target.value)}
        />
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={!!busy || !link.trim()}>
            {busy === "audit" ? <LoaderCircle className="animate-spin" /> : <GitPullRequest />}
            Audit
          </Button>
          <Button type="button" variant="outline" disabled={!!busy || !link.trim()}
            onClick={() => void submit("reaudit")}>
            {busy === "reaudit" ? <LoaderCircle className="animate-spin" /> : <RotateCcw />}
            Re-audit
          </Button>
        </div>
      </form>
    </section>
  )
}
