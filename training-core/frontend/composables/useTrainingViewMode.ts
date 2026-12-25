import { ref, watch, type Ref } from 'vue'

export type TrainingViewMode = 'cards' | 'table'

const STORAGE_PREFIX = 'tenon:training:view-mode:'

function readStoredMode(key: string, fallback: TrainingViewMode): TrainingViewMode {
  if (typeof window === 'undefined') return fallback
  try {
    const raw = window.localStorage.getItem(`${STORAGE_PREFIX}${key}`)
    if (raw === 'cards' || raw === 'table') return raw
  } catch {
    // 隐私模式或存储受限时静默回退默认值
  }
  return fallback
}

export function useTrainingViewMode(key: string, defaultMode: TrainingViewMode = 'cards'): Ref<TrainingViewMode> {
  const mode = ref<TrainingViewMode>(readStoredMode(key, defaultMode))
  watch(mode, (value) => {
    if (typeof window === 'undefined') return
    try {
      window.localStorage.setItem(`${STORAGE_PREFIX}${key}`, value)
    } catch {
      // 忽略存储写入异常
    }
  })
  return mode
}
