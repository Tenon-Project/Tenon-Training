export function groupUploadFiles<T extends { file: { size: number } }>(files: readonly T[], chunkBytes: number): T[][] {
  if (!Number.isSafeInteger(chunkBytes) || chunkBytes <= 0) throw new Error('上传分块参数无效，请重试')
  const batches: T[][] = []
  let batch: T[] = [], chunks = 0
  for (const file of files) {
    const count = Math.max(1, Math.ceil(file.file.size / chunkBytes))
    if (count > 128) throw new Error('文件过大，请拆分后上传')
    if (batch.length >= 16 || chunks + count > 128) {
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
