export interface DatasetVersionCompareOption {
  id: string
}

export interface DatasetVersionCompareSelection {
  baseVersionId: string
  compareVersionId: string
}

/**
 * Resolve the initial base/compare pair for the dataset diff page.
 *
 * The dataset versions endpoint is ordered newest first.  A requested
 * version is therefore the compare side and the next row is its previous
 * (older) base version.  If the requested version is the oldest row, use the
 * nearest other version so the page remains usable and lets the user adjust
 * the pair explicitly.
 */
export function resolveDatasetVersionCompareSelection(
  options: readonly DatasetVersionCompareOption[],
  requestedCompareVersionId: unknown = '',
): DatasetVersionCompareSelection {
  if (options.length < 2) {
    return {
      baseVersionId: '',
      compareVersionId: options[0]?.id || '',
    }
  }

  const requested = typeof requestedCompareVersionId === 'string'
    ? requestedCompareVersionId.trim()
    : ''
  const requestedIndex = requested
    ? options.findIndex(option => option.id === requested)
    : -1
  const compareIndex = requestedIndex >= 0 ? requestedIndex : 0
  const compareVersionId = options[compareIndex]?.id || ''
  const baseVersionId = options[compareIndex + 1]?.id
    || options[compareIndex - 1]?.id
    || options[1]?.id
    || ''

  return { baseVersionId, compareVersionId }
}
