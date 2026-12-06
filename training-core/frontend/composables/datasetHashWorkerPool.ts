interface HashSlot {
  worker: Worker
  url: string
  busy: boolean
  reject: ((reason: Error) => void) | null
}

export class DatasetHashWorkerPool {
  private slots: HashSlot[] = []
  private closed = false

  constructor(private readonly createUrl: () => string, private readonly limit = 2,
    private readonly createWorker: (url: string) => Worker = url => new Worker(url)) {}

  hash(file: File, chunkSizeBytes: number, constants: readonly number[], onProgress: (loaded: number) => void): Promise<string> {
    if (this.closed) return Promise.reject(new DOMException('Hash cancelled', 'AbortError'))
    let slot = this.slots.find(item => !item.busy)
    if (!slot) {
      if (this.slots.length >= this.limit) return Promise.reject(new Error('Hash concurrency limit exceeded'))
      const url = this.createUrl()
      try { slot = { worker: this.createWorker(url), url, busy: false, reject: null } }
      catch (error) { URL.revokeObjectURL(url); return Promise.reject(error) }
      this.slots.push(slot)
    }
    const active = slot
    active.busy = true
    return new Promise((resolve, reject) => {
      active.reject = reject
      const release = () => {
        active.busy = false
        active.reject = null
        active.worker.onmessage = null
        active.worker.onerror = null
      }
      const fail = () => {
        release()
        this.remove(active)
        reject(new Error('Worker hash failed'))
      }
      active.worker.onmessage = event => {
        const value: unknown = event.data
        if (!value || typeof value !== 'object') { fail(); return }
        const data = value as Record<string, unknown>
        if (data.type === 'progress' && typeof data.loadedBytes === 'number' && data.loadedBytes >= 0 && data.loadedBytes <= file.size) {
          onProgress(data.loadedBytes)
        } else if (data.type === 'done' && typeof data.hash === 'string' && /^[a-f0-9]{64}$/i.test(data.hash)) {
          release(); resolve(data.hash)
        } else if (data.type !== 'progress') fail()
      }
      active.worker.onerror = fail
      try { active.worker.postMessage({ file, chunkSizeBytes, k: constants }) }
      catch { fail() }
    })
  }

  private remove(slot: HashSlot): void {
    slot.worker.terminate()
    URL.revokeObjectURL(slot.url)
    this.slots = this.slots.filter(item => item !== slot)
  }

  dispose(): void {
    this.closed = true
    for (const slot of [...this.slots]) {
      slot.worker.onmessage = null
      slot.worker.onerror = null
      slot.reject?.(new DOMException('Hash cancelled', 'AbortError'))
      this.remove(slot)
    }
  }
}
