import { inject } from 'vue'

interface ReadRetentionStorage {
  get<T>(key: string): T | undefined
  set(key: string, value: unknown): void
}

const pending = new Set<string>()

export function useProjectWriteUncertainty(area: 'notifications' | 'resources' | 'webhooks' | 'secrets') {
  const sdk = inject<{ storage?: ReadRetentionStorage } | null>('pluginSDK', null)
  const records = sdk?.storage ? pending : new Set<string>()
  const section = area === 'secrets' ? 'references' : area
  const key = (projectId: string) => `project-read-uncertain:${section}:${encodeURIComponent(projectId)}`
  function mark(projectId: string): void {
    if (!projectId) return
    const item = key(projectId)
    records.add(item)
    try { sdk?.storage?.set(item, true) } catch { return }
  }
  function has(projectId: string): boolean {
    const item = key(projectId)
    if (records.has(item)) return true
    try { return sdk?.storage?.get<boolean>(item) === true } catch { return false }
  }
  return { mark, has }
}
