import type { ReviewJobModel } from "@/lib/api"

export function isCurrent(job: ReviewJobModel) {
  return !job.historical && job.status !== "superseded"
}

function groupReviews(rows: ReviewJobModel[]) {
  const byPr = new Map<string, ReviewJobModel[]>()
  for (const job of rows) {
    const key = JSON.stringify([job.platform, job.owner, job.repo, job.pr_number])
    const versions = byPr.get(key) ?? []
    versions.push(job)
    byPr.set(key, versions)
  }

  const history = new Map<number, ReviewJobModel[]>()
  for (const versions of byPr.values()) {
    // Restoring an exact pair can make an older row current again. Legacy head-only
    // jobs can resume only when there is no newer row for the PR.
    versions.sort((a, b) => b.id - a.id)
    const current = versions.find((job, index) => isCurrent(job) && (index === 0 || !!job.base_sha))
    history.set((current ?? versions[0]).id, versions.filter((job) => job !== current))
  }
  // Keep the API's priority order for the selected rows.
  return { jobs: rows.filter((job) => history.has(job.id)), history }
}

export function currentSummary(job: ReviewJobModel) {
  return job.attempts > 0 && job.audit_summary?.attempt === job.attempts
    ? job.audit_summary
    : null
}

export function reviewList(rows: ReviewJobModel[], query: string) {
  const { jobs, history } = groupReviews(rows)
  const normalizedQuery = query.toLowerCase().trim()
  const workerQuery = normalizedQuery.match(/\bworker\s+(\d+)\b/)
  const terms = normalizedQuery.replace(/\bworker\s+\d+\b/, "").split(/\s+/).filter(Boolean)
  const matches = new Set<number>()
  const results = jobs.filter((job) => {
    const current = isCurrent(job)
    const summary = current ? currentSummary(job) : null
    if (workerQuery && summary?.worker !== Number(workerQuery[1])) return false
    const text = [job.owner, job.repo, "#" + job.pr_number,
      ...(current ? [job.pr_title, job.head_sha, job.base_sha, job.models_attempted] : []),
      summary?.worker == null ? "" : "worker " + summary.worker,
      ...(summary?.models.map((model) => model.model) ?? [])].join(" ").toLowerCase()
    return terms.every((term) => {
      if (/^#\d+$/.test(term)) return term === "#" + job.pr_number
      if (!/^[a-f0-9]{4,40}$/.test(term)) return text.includes(term)
      const earlier = history.get(job.id)?.filter((version) =>
        version.head_sha.includes(term) || version.base_sha?.includes(term))
      for (const version of earlier ?? []) matches.add(version.id)
      return !!earlier?.length || text.includes(term)
    })
  })
  return { jobs, history, results, matches }
}
