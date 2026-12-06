/**
 * 格式化原始时间线错误字段，消除重复前缀。
 */
export function formatTimelineError(
  errorCode: string | null | undefined,
  errorSummary: string | null | undefined,
  emptyText = '—',
): string {
  const code = String(errorCode || '').trim()
  const summary = String(errorSummary || '').trim()
  if (!code) return summary || emptyText
  if (!summary) return code
  const normalizedCode = code.toLocaleLowerCase()
  const normalizedSummary = summary.toLocaleLowerCase()
  if (normalizedSummary === normalizedCode || normalizedSummary.startsWith(`${normalizedCode}=`)) {
    return summary
  }
  return `${code}: ${summary}`
}

export type TimelineActorKind = 'none' | 'user' | 'runner' | 'scheduler' | 'agent' | 'system'

const SYSTEM_COMPONENT_SLUG_RE = /^(?:training|service|platform|compute|system|plugin|scheduler|runner|worker|ops-agent|agent-(?:service|runtime|worker|runner|core|bot))(?:-[a-z0-9]+)+$/i
const RAW_EVENT_IDENTIFIER_RE = /^[a-z][a-z0-9_]*(?:\.[a-z0-9_-]+)+$/i
const BENIGN_STATUS_CODES = new Set(['ok', 'ready', 'running', 'completed', 'dispatched', 'allocated', 'settled'])

/**
 * 判断文本是否为点分机器事件名（如 training.observed.scheduler.gpu.allocated）。
 */
export function isRawEventIdentifier(value: string | null | undefined): boolean {
  const raw = String(value || '').trim()
  return Boolean(raw) && RAW_EVENT_IDENTIFIER_RE.test(raw)
}

/**
 * 识别时间线条目中的触发来源类型，避免直接向用户展示内部组件标识。
 */
export function classifyTimelineActor(actor: string | null | undefined): TimelineActorKind {
  const raw = String(actor || '').trim()
  if (!raw) return 'none'
  if (!SYSTEM_COMPONENT_SLUG_RE.test(raw)) return 'user'
  const lower = raw.toLocaleLowerCase()
  if (lower.includes('scheduler')) return 'scheduler'
  if (lower.includes('runner')) return 'runner'
  if (lower.includes('agent')) return 'agent'
  return 'system'
}

export interface HumanizeTimelineErrorOptions {
  emptyText?: string
  formatExitCode?: (code: string) => string
}

/**
 * 将时间线条目的错误码与错误摘要转换为面向用户的可读说明，过滤对象存储路径与非异常状态。
 */
export function humanizeTimelineError(
  errorCode: string | null | undefined,
  errorSummary: string | null | undefined,
  options: HumanizeTimelineErrorOptions = {},
): string {
  const emptyText = options.emptyText ?? '—'
  const rawCode = String(errorCode || '').trim()
  const rawSummary = String(errorSummary || '').trim()

  // 过滤历史持久化条目中可能携带的对象存储元数据行
  if (/^object_key=/i.test(rawSummary)) {
    return emptyText
  }

  const exitMatch = rawSummary.match(/^exit_code=(-?\d+)$/i)
  if (exitMatch) {
    return options.formatExitCode ? options.formatExitCode(exitMatch[1]) : `退出码 ${exitMatch[1]}`
  }

  if (!rawSummary && BENIGN_STATUS_CODES.has(rawCode.toLocaleLowerCase())) {
    return emptyText
  }

  const normalizedCode = isRawEventIdentifier(rawCode) ? '' : rawCode
  return formatTimelineError(normalizedCode, rawSummary, emptyText)
}

/**
 * 适合在诊断卡片上直接提供「查看日志」快捷入口的诊断编码集合。
 */
export const DIAGNOSTIC_LOG_CODES: ReadonlySet<string> = new Set([
  'nonzero_exit',
  'cuda_oom',
  'pip_install_failed',
  'container_exit',
  'nccl_timeout',
  'dataset_missing',
  'dataset_not_attached',
  'code_not_attached',
  'permission_denied',
])
