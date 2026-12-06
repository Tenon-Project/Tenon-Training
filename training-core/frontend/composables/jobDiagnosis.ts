/**
 * 训练任务「未解决失败诊断」摘要解析。
 *
 * 后端 `jobs` 列表/详情项投影了三个只读字段（由既有 `TrainingFailureDiagnosis` 读取，
 * 不含诊断正文、内部 ID 或跨项目数据）：
 * - `diagnosis_available`：是否存在未解决诊断
 * - `diagnosis_count`：未解决诊断条数
 * - `diagnosis_severity`：其中最高严重级别（`error` / `warning` / `info`）
 *
 * 本模块以零信任方式解析：字段缺失或类型不符时降级为「无诊断」，绝不把未知值当级别渲染。
 */

/** 单个任务的诊断摘要。 */
export interface JobDiagnosisSummary {
  /** 是否存在未解决诊断。 */
  available: boolean
  /** 未解决诊断条数（不可信时归零）。 */
  count: number
  /** 最高严重级别；未知或缺失时为 null。 */
  severity: 'error' | 'warning' | 'info' | null
}

const NO_DIAGNOSIS: JobDiagnosisSummary = { available: false, count: 0, severity: null }
const SEVERITIES: ReadonlySet<string> = new Set(['error', 'warning', 'info'])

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
 * 解析任务返回的诊断摘要；输入为不可信数据，任何异常结构都降级为「无诊断」。
 *
 * 只有一个布尔字段为真且条数有效时才认为诊断可用：`available=true` 但条数为 0 视为
 * 后端契约不一致，按不可用处理，避免界面出现「诊断可用」却没有可看内容的入口。
 *
 * @param record 后端返回的单个任务行（未知结构）
 * @returns 解析后的诊断摘要
 */
export function parseJobDiagnosis(record: unknown): JobDiagnosisSummary {
  if (!isRecord(record)) return { ...NO_DIAGNOSIS }
  if (record.diagnosis_available !== true) return { ...NO_DIAGNOSIS }

  const rawCount = record.diagnosis_count
  if (typeof rawCount !== 'number' || !Number.isSafeInteger(rawCount) || rawCount < 1) {
    return { ...NO_DIAGNOSIS }
  }

  const rawSeverity = record.diagnosis_severity
  const severity = typeof rawSeverity === 'string' && SEVERITIES.has(rawSeverity)
    ? (rawSeverity as JobDiagnosisSummary['severity'])
    : null

  return { available: true, count: rawCount, severity }
}
