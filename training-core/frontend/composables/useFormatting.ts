/**
 * 训练插件通用展示格式化工具。
 *
 * 只处理前端展示文案，不参与业务计算，避免各数据集组件重复实现。
 */
export function formatSize(value: unknown): string {
  const bytes = Number(value || 0)
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let size = bytes
  let unitIndex = 0
  while (size >= 1024 && unitIndex < units.length - 1) {
    size /= 1024
    unitIndex += 1
  }
  const precision = size >= 10 || unitIndex === 0 ? 0 : 1
  return `${size.toFixed(precision)} ${units[unitIndex]}`
}

export function formatTime(value: unknown): string {
  if (!value) return '-'
  const date = new Date(String(value))
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString(undefined, {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

/** 固定格式 YYYY-MM-DD HH:mm（与视觉稿一致，不依赖浏览器 locale）。 */
export function formatDateTime(value: unknown): string {
  if (!value) return '-'
  const date = new Date(String(value))
  if (Number.isNaN(date.getTime())) return String(value)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function formatFramework(value: string | null | undefined, translate: (key: string, fallback?: string) => string): string {
  const text = value?.trim() || ''
  switch (text.toLowerCase()) {
    case 'pytorch': return translate('training_core.envPresetEdit.frameworks.pytorch', 'PyTorch')
    case 'tensorflow': return translate('training_core.envPresetEdit.frameworks.tensorflow', 'TensorFlow')
    case 'jax': return translate('training_core.envPresetEdit.frameworks.jax', 'JAX')
    case 'mindspore': return translate('training_core.envPresetEdit.frameworks.mindspore', 'MindSpore')
    case 'other': return translate('training_core.envPresetEdit.frameworks.other', '其他')
    default: return text || translate('training_core.common.empty', '-')
  }
}
