export interface DatasetFilePresentation {
  icon: string
  color: string
  formatLabel: string
}

/** 根据文件路径与 MIME 类型解析统一的 GitHub / Hugging Face 图标与格式标签。 */
export function presentDatasetFile(path: string, mimeType = '', isDir = false): DatasetFilePresentation {
  if (isDir) {
    return { icon: 'mdi-folder', color: 'primary', formatLabel: 'DIR' }
  }
  const lower = String(path || '').toLowerCase()
  const ext = lower.includes('.') ? lower.split('.').pop() || '' : ''
  const mime = String(mimeType || '').toLowerCase()

  if (ext === 'md' || ext === 'markdown' || mime.includes('markdown')) {
    return { icon: 'mdi-language-markdown-outline', color: 'info', formatLabel: 'Markdown' }
  }
  if (ext === 'csv' || ext === 'tsv' || mime === 'text/csv' || mime === 'text/tab-separated-values') {
    return { icon: 'mdi-table', color: 'success', formatLabel: ext.toUpperCase() || 'CSV' }
  }
  if (ext === 'parquet' || ext === 'arrow' || ext === 'feather' || ext === 'ipc') {
    return { icon: 'mdi-table-large', color: 'secondary', formatLabel: ext.toUpperCase() }
  }
  if (ext === 'json' || ext === 'jsonl' || ext === 'ndjson' || mime.includes('json')) {
    return { icon: 'mdi-code-json', color: 'warning', formatLabel: ext.toUpperCase() || 'JSON' }
  }
  if (ext === 'yaml' || ext === 'yml' || mime.includes('yaml')) {
    return { icon: 'mdi-file-cog-outline', color: 'info', formatLabel: 'YAML' }
  }
  if (ext === 'py' || ext === 'ts' || ext === 'js' || ext === 'sh' || ext === 'sql') {
    return { icon: 'mdi-file-code-outline', color: 'primary', formatLabel: ext.toUpperCase() }
  }
  if (mime.startsWith('image/') || ['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp'].includes(ext)) {
    return { icon: 'mdi-file-image-outline', color: 'primary', formatLabel: ext ? ext.toUpperCase() : 'IMG' }
  }
  if (mime.startsWith('audio/') || ['wav', 'mp3', 'flac', 'ogg'].includes(ext)) {
    return { icon: 'mdi-file-music-outline', color: 'secondary', formatLabel: ext ? ext.toUpperCase() : 'AUDIO' }
  }
  if (mime.startsWith('video/') || ['mp4', 'webm', 'mov', 'avi'].includes(ext)) {
    return { icon: 'mdi-file-video-outline', color: 'secondary', formatLabel: ext ? ext.toUpperCase() : 'VIDEO' }
  }
  if (ext === 'pdf' || mime === 'application/pdf') {
    return { icon: 'mdi-file-pdf-box', color: 'error', formatLabel: 'PDF' }
  }
  if (['tar', 'gz', 'tgz', 'zip', 'zst', 'bz2', 'xz'].includes(ext)) {
    return { icon: 'mdi-folder-zip-outline', color: 'warning', formatLabel: ext.toUpperCase() }
  }
  if (['pt', 'pth', 'safetensors', 'bin', 'onnx', 'ckpt', 'npy', 'npz', 'h5'].includes(ext)) {
    return { icon: 'mdi-cube-outline', color: 'secondary', formatLabel: ext.toUpperCase() }
  }
  if (mime.startsWith('text/') || ['txt', 'log', 'cfg', 'ini', 'toml'].includes(ext)) {
    return { icon: 'mdi-file-document-outline', color: 'default', formatLabel: ext ? ext.toUpperCase() : 'TEXT' }
  }
  return { icon: 'mdi-file-outline', color: 'default', formatLabel: ext ? ext.toUpperCase() : 'BIN' }
}

/** 识别仓库目录内可作为 Dataset Card 渲染的说明文件名。 */
export function findReadmeEntry<T extends { path: string; type?: string }>(items: readonly T[], directoryPrefix = ''): T | null {
  const normalizedPrefix = directoryPrefix.replace(/^\/+|\/+$/g, '')
  const scopePrefix = normalizedPrefix ? `${normalizedPrefix}/` : ''
  const priorityNames = ['readme.md', 'readme.markdown', 'dataset_card.md', 'readme.txt']
  const candidates: Array<{ item: T; rank: number }> = []

  for (const item of items) {
    if (item.type === 'dir') continue
    const path = String(item.path || '').replace(/^\/+/, '')
    if (scopePrefix && !path.startsWith(scopePrefix)) continue
    const rel = scopePrefix ? path.slice(scopePrefix.length) : path
    if (!rel || rel.includes('/')) continue
    const rank = priorityNames.indexOf(rel.toLowerCase())
    if (rank >= 0) candidates.push({ item, rank })
  }

  candidates.sort((left, right) => left.rank - right.rank)
  return candidates[0]?.item ?? null
}
