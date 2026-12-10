export const TOKEN_FORMATTER = new Intl.NumberFormat("en-US")

export const STAGE_NAME: Record<string, string> = {
  ingestion: "Intake and context",
  indexing: "Indexing",
  review: "PR review",
  security: "Security",
  dependencies: "Dependencies",
  walkthrough: "Change walkthrough",
  summary: "Summary",
  self_critique: "Self-critique",
  fix_verification: "Fix verification",
  overlap: "Overlap with other PRs",
}

const DATE_TIME = new Intl.DateTimeFormat("en-US", { dateStyle: "medium", timeStyle: "short" })
const RELATIVE_TIME = new Intl.RelativeTimeFormat("en-US", { numeric: "auto" })

export function formatDateTime(epochSeconds: number) {
  return DATE_TIME.format(epochSeconds * 1000)
}

export function relativeTime(epochSeconds: number, nowMs: number) {
  const seconds = Math.max(0, Math.floor(nowMs / 1000 - epochSeconds))
  if (seconds < 60) return "Just now"
  if (seconds < 3600) return RELATIVE_TIME.format(-Math.floor(seconds / 60), "minute")
  if (seconds < 86400) return RELATIVE_TIME.format(-Math.floor(seconds / 3600), "hour")
  return RELATIVE_TIME.format(-Math.floor(seconds / 86400), "day")
}

export function formatDuration(durationMs: number) {
  if (durationMs < 1000) return `${Math.round(durationMs)} ms`
  if (durationMs < 60_000) {
    const seconds = durationMs / 1000
    return `${seconds < 10 ? seconds.toFixed(1) : Math.floor(seconds)} s`
  }
  const seconds = Math.floor(durationMs / 1000)
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} min ${seconds % 60} s`
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`
}
