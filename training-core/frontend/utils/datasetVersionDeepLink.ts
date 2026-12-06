export interface DatasetVersionPrefillOption {
  id: string
}

export type DatasetVersionPrefillResult =
  | { status: 'absent' }
  | { status: 'matched'; id: string }
  | { status: 'invalid' }

/**
 * Resolve the optional datasetVersionId query value against versions already
 * loaded for the current experiment project. An array value is rejected so a
 * malformed or ambiguous URL can never silently select an arbitrary version.
 */
export function resolveDatasetVersionPrefill(
  queryValue: unknown,
  options: readonly DatasetVersionPrefillOption[],
): DatasetVersionPrefillResult {
  if (queryValue === undefined || queryValue === null || queryValue === '') {
    return { status: 'absent' }
  }
  if (Array.isArray(queryValue) || typeof queryValue !== 'string') {
    return { status: 'invalid' }
  }
  const requestedId = queryValue.trim()
  if (!requestedId) return { status: 'absent' }
  return options.some(option => option.id === requestedId)
    ? { status: 'matched', id: requestedId }
    : { status: 'invalid' }
}
