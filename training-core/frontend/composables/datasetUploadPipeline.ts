export function groupUploadFiles<T extends { file: { size: number } }>(files: readonly T[], chunkBytes: number, advertisedFileLimit?: number): T[][] {
  if (!Number.isSafeInteger(chunkBytes) || chunkBytes <= 0) throw new Error('上传分块参数无效，请重试')
  // 兼容未公布上限的旧后端；新后端支持 64 个文件、128 个分片。
  const fileLimit = typeof advertisedFileLimit === 'number' && Number.isSafeInteger(advertisedFileLimit) && advertisedFileLimit >= 16 && advertisedFileLimit <= 64
    ? advertisedFileLimit : 16
  const batches: T[][] = []
  let batch: T[] = [], chunks = 0
  for (const file of files) {
    const count = Math.max(1, Math.ceil(file.file.size / chunkBytes))
    if (count > 128) throw new Error('文件过大，请拆分后上传')
    if (batch.length >= fileLimit || chunks + count > 128) {
      batches.push(batch); batch = []; chunks = 0
    }
    batch.push(file); chunks += count
  }
  if (batch.length) batches.push(batch)
  return batches
}

export async function runDatasetUploadPipeline<TItem, TChunk>(items: readonly TItem[], options: {
  prepareConcurrency: number
  uploadConcurrency: number
  signal?: AbortSignal
  prepare: (item: TItem, signal: AbortSignal) => Promise<readonly TChunk[]>
  upload: (chunk: TChunk, signal: AbortSignal) => Promise<void>
  completed?: (item: TItem) => void
}): Promise<void> {
  if (![options.prepareConcurrency, options.uploadConcurrency].every(value => Number.isSafeInteger(value) && value > 0 && value <= 16)) {
    throw new Error('Invalid upload concurrency')
  }
  const controller = new AbortController()
  let failed = false, firstError: unknown, nextItem = 0, nextLane = 0
  const stop = (error: unknown) => {
    if (!failed) { failed = true; firstError = error }
    controller.abort()
  }
  const externalAbort = () => stop(new DOMException('Upload cancelled', 'AbortError'))
  options.signal?.addEventListener('abort', externalAbort, { once: true })
  if (options.signal?.aborted) externalAbort()
  const lanes: Promise<void>[] = Array.from({ length: options.uploadConcurrency }, () => Promise.resolve())
  const upload = (chunk: TChunk) => {
    const lane = nextLane++ % lanes.length
    const task = lanes[lane].then(async () => {
      if (controller.signal.aborted) throw new DOMException('Upload cancelled', 'AbortError')
      await options.upload(chunk, controller.signal)
    })
    lanes[lane] = task.catch(stop)
    return task
  }
  const prepare = async () => {
    while (!controller.signal.aborted && nextItem < items.length) {
      const item = items[nextItem++]
      try {
        const chunks = await options.prepare(item, controller.signal)
        if (controller.signal.aborted) break
        await Promise.all(chunks.map(upload))
        if (!controller.signal.aborted) options.completed?.(item)
      } catch (error) { stop(error) }
    }
  }
  try {
    await Promise.all(Array.from({ length: Math.min(options.prepareConcurrency, items.length) }, prepare))
    await Promise.all(lanes)
    if (failed) throw firstError
  } finally {
    options.signal?.removeEventListener('abort', externalAbort)
  }
}

export interface DirectoryPack {
  id: string
  paths: string[]
  size_bytes: number
  upload_required: boolean
}

export function resolveDirectoryPacks<T extends { path: string; file: { size: number }; skipUpload?: boolean }>(packs: readonly DirectoryPack[], entries: readonly T[]) {
  const local = new Map(entries.map(entry => [entry.path, entry]))
  const packedPaths = new Set<string>()
  const groups = packs.map(pack => {
    if (!/^[a-f0-9]{64}$/.test(pack.id)) throw new Error('上传文件包清单无效')
    const parts = pack.paths.map(path => {
      const entry = local.get(path)
      if (!entry || packedPaths.has(path)) throw new Error('上传文件包清单无效')
      packedPaths.add(path)
      return entry
    })
    const size = parts.reduce((sum, entry) => sum + entry.file.size, 0)
    if (!parts.length || parts.length > 512 || size !== pack.size_bytes || size > 4 * 1024 * 1024 || parts.some(entry => entry.file.size > 64 * 1024)) throw new Error('上传文件包大小无效')
    if (!pack.upload_required && parts.some(entry => !entry.skipUpload)) throw new Error('上传文件包状态无效')
    return { pack, parts }
  })
  return { groups, packedPaths }
}
