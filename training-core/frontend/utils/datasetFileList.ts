export interface DatasetFileEntry {
  path: string
  type: 'file' | 'dir'
  size_bytes: number
  blob_hash: string
  mime_type: string
  created_at?: string | null
  is_symlink: boolean
  link_target: string
}

export function parseDatasetFiles(value: unknown): DatasetFileEntry[] {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('Dataset file index unavailable')
  const response = value as Record<string, unknown>
  if (!Array.isArray(response.list)) throw new Error('Dataset file index unavailable')
  return response.list.map(item => {
    if (typeof item !== 'object' || item === null || Array.isArray(item)) throw new Error('Dataset file entry unavailable')
    const row = item as Record<string, unknown>
    if (typeof row.path !== 'string' || !row.path || (row.type !== 'file' && row.type !== 'dir')
      || typeof row.size_bytes !== 'number' || !Number.isInteger(row.size_bytes) || row.size_bytes < 0
      || typeof row.blob_hash !== 'string' || typeof row.mime_type !== 'string'
      || typeof row.is_symlink !== 'boolean' || typeof row.link_target !== 'string'
      || (row.created_at !== undefined && row.created_at !== null && typeof row.created_at !== 'string')) throw new Error('Dataset file entry unavailable')
    return {
      path: row.path, type: row.type, size_bytes: row.size_bytes,
      blob_hash: row.blob_hash, mime_type: row.mime_type, is_symlink: row.is_symlink,
      link_target: row.link_target, created_at: row.created_at as string | null | undefined,
    }
  })
}

/** A direct lookup must return at most the exact requested file, never a partial match. */
export function parseExactDatasetFile(value: unknown, path: string): DatasetFileEntry | null {
  const rows = parseDatasetFiles(value)
  if (rows.length > 1 || (rows.length && (rows[0].type !== 'file' || rows[0].path !== path))) {
    throw new Error('Dataset file lookup response differs')
  }
  return rows[0] ?? null
}
