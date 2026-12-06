/**
 * 实验概览任务行的「可读资源标签」解析。
 *
 * 后端 `jobs` 列表项已经返回项目归属校验后的可读标签：
 * - `env_preset_version_label`：环境预设版本的可读名称（形如 `PyTorch CUDA Runtime v1`）
 * - `dataset_version_labels`：数据集版本的可读名称数组（形如 `ImageNet Mini v2026.08`）
 *
 * 这些标签不含内部 UUID，可安全展示。本模块以零信任方式解析：字段缺失或类型不符时
 * 一律降级为空（由调用方回退到「已配置 / N 个数据集版本」占位），绝不把未知结构当标签渲染。
 */

export function repositoryDisplayName(value: string): string {
  const name = (path: string) => path.replace(/\/+$/, '').split('/').pop()?.replace(/\.git$/i, '') || ''
  try {
    const url = new URL(value.trim())
    if (!['https:', 'http:', 'ssh:', 'git:', 'file:'].includes(url.protocol)) return ''
    return name(url.pathname) || url.hostname
  } catch {
    if (value.includes('://')) return ''
    const path = value.trim().split(/[?#]/, 1)[0]
    return name(path).split('@').pop()?.split(':').pop() || ''
  }
}

export interface JobResourceLabels {
  /** 环境预设版本的可读标签；空字符串表示后端未提供可展示标签。 */
  envLabel: string
  /** 数据集版本的可读标签（已剔除空白项）。 */
  datasetLabels: string[]
  /** 是否声明了环境预设版本引用（用于回退占位与「是否已配置」判断）。 */
  hasEnvPresetVersion: boolean
  /** 数据集版本引用数量（用于回退占位）。 */
  datasetVersionCount: number
}

const EMPTY_LABELS: JobResourceLabels = {
  envLabel: '',
  datasetLabels: [],
  hasEnvPresetVersion: false,
  datasetVersionCount: 0,
}

/**
 * 判断值是否为可索引的普通对象（排除 null 与数组）。
 *
 * @param value 待判断的值
 * @returns 是否为普通对象
 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/**
 * 读取并清洗一个可读标签：仅接受非空字符串，其余（含 null、数字、对象）一律视为未提供。
 *
 * @param value 原始字段值
 * @returns 去空白后的标签，或空字符串
 */
function readLabel(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

/**
 * 解析任务行返回的资源标签；输入为不可信数据，任何异常结构都降级为空结果。
 *
 * @param record 后端返回的单个任务行（未知结构）
 * @returns 解析后的资源标签
 */
export function parseJobResourceLabels(record: unknown): JobResourceLabels {
  if (!isRecord(record)) return { ...EMPTY_LABELS }

  const envLabel = readLabel(record.env_preset_version_label)
  const envId = readLabel(record.env_preset_version_id)

  const rawLabels = record.dataset_version_labels
  const datasetLabels = Array.isArray(rawLabels)
    ? rawLabels.map(readLabel).filter(label => label.length > 0)
    : []

  const rawIds = record.dataset_version_ids
  const datasetVersionCount = Array.isArray(rawIds)
    ? rawIds.filter(id => readLabel(id).length > 0).length
    : 0

  return {
    envLabel,
    datasetLabels,
    hasEnvPresetVersion: envLabel.length > 0 || envId.length > 0,
    datasetVersionCount: datasetLabels.length > 0 ? Math.max(datasetVersionCount, datasetLabels.length) : datasetVersionCount,
  }
}

/**
 * 把多个数据集版本标签合并为单行展示文案（表格单元格内使用）。
 *
 * @param labels 已解析的数据集版本标签
 * @returns 以 `, ` 连接的展示文案；无标签时返回空字符串
 */
export function joinDatasetLabels(labels: readonly string[]): string {
  return labels.join(', ')
}
