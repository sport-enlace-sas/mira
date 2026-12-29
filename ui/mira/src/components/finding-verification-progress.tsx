import type { FindingQueue } from "@/lib/api/types"

export function FindingVerificationProgress({ queue }: { queue: FindingQueue }) {
  const counts = queue.counts
  const blocked = queue.technical_blocks ?? 0
  const human = counts.inconclusive - blocked
  const total = Object.values(counts).reduce((sum, count) => sum + count, 0)
  return (
    <div className="space-y-1 text-sm" aria-label="Finding verification">
      <p className="font-medium">Finding verification · {total - counts.queued - counts.running - blocked} of {total} checked</p>
      <p>{[
        `${counts.queued} queued`, `${counts.running} in progress`, `${counts.confirmed} confirmed`, `${counts.rejected} dismissed`,
        ...(blocked ? [`${blocked} technical block${blocked === 1 ? "" : "s"}`] : []),
        ...(human ? [`${human} possible finding${human === 1 ? "" : "s"} for human review`] : []),
      ].join(" · ")}</p>
      {queue.retrying > 0 && <p className="text-muted-foreground">{queue.retrying} scheduled for retry after a technical error.</p>}
      {queue.publication_error && <p className="text-muted-foreground">GitHub delivery is pending. The latest decisions are available here.</p>}
    </div>
  )
}
