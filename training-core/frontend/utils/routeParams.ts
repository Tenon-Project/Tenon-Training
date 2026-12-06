const UUID_SEGMENT = '[^/]+'
const PATTERNS = {
  projectId: new RegExp(`/plugins/training-core/projects/(${UUID_SEGMENT})(?:/|$)`),
  experimentId: new RegExp(`/plugins/training-core/experiments/(${UUID_SEGMENT})(?:/|$)`),
  datasetId: new RegExp(`/plugins/training-core/datasets/(${UUID_SEGMENT})(?:/|$)`),
  jobId: new RegExp(`/plugins/training-core/jobs/(${UUID_SEGMENT})(?:/|$)`),
}

type TrainingRouteLike = {
  path?: string
  params: Record<string, string | string[] | undefined>
}

export function trainingRouteParam(
  route: TrainingRouteLike,
  key: keyof typeof PATTERNS,
): string {
  const rawParam = route.params[key]
  if (Array.isArray(rawParam)) return String(rawParam[0] || '')
  if (rawParam) return String(rawParam)
  const match = String(route.path || '').match(PATTERNS[key])
  return match?.[1] ? decodeURIComponent(match[1]) : ''
}
