import { onScopeDispose, ref } from 'vue'
import { parseRuntimeReleaseDetail, type RuntimeRelease } from './runtimeReleaseParsers.ts'

interface RuntimeReleaseDetailOptions {
  fetch: (id: string) => Promise<unknown>
  fallback: (id: string) => RuntimeRelease | null
  history: (release: RuntimeRelease) => RuntimeRelease[]
  invalidMessage: () => string
  errorMessage: (error: unknown) => string
}

export function useRuntimeReleaseDetail(options: RuntimeReleaseDetailOptions) {
  const release = ref<RuntimeRelease | null>(null)
  const history = ref<RuntimeRelease[]>([])
  const error = ref('')
  const loading = ref(false)
  let generation = 0

  function clear(): void {
    generation += 1
    release.value = null
    history.value = []
    error.value = ''
    loading.value = false
  }

  async function load(id: string): Promise<void> {
    clear()
    const request = generation
    loading.value = true
    try {
      const parsed = parseRuntimeReleaseDetail(await options.fetch(id))
      if (request !== generation) return
      if (!parsed || parsed.release.id !== id || parsed.history.some(item => item.name !== parsed.release.name)) {
        throw new Error(options.invalidMessage())
      }
      release.value = parsed.release
      history.value = parsed.history
    } catch (cause) {
      if (request !== generation) return
      const fallback = options.fallback(id)
      release.value = fallback
      history.value = fallback ? options.history(fallback) : []
      error.value = options.errorMessage(cause)
    } finally {
      if (request === generation) loading.value = false
    }
  }

  onScopeDispose(clear)
  return { release, history, error, loading, load, clear }
}
