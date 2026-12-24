import type { TrainingI18n } from './useTrainingI18n.ts'

const MARKER = '[TENON_PREP_V1] '
const LEGACY_PREFIX = '[环境准备 / Preparation] '
const S = {
  code: ['下载并校验代码快照 / Downloading verified code', 'Downloading verified code'],
  datasets: ['下载并校验数据集 / Downloading verified datasets', 'Downloading verified datasets'],
  inputs: ['下载并校验输入制品 / Downloading verified inputs', 'Downloading verified inputs'],
  cache_hit: ['复用已校验的 Python 环境缓存 / Reusing verified environment cache', 'Reusing verified Python environment cache'],
  cache_miss: ['未命中环境缓存，正在构建 / Building a fresh environment', 'Building a fresh environment'],
  archive_download: ['下载环境归档并校验摘要 / Downloading and verifying environment archive', 'Downloading and verifying environment archive'],
  archive_extract: ['解包环境归档 / Extracting environment archive', 'Extracting environment archive'],
  venv_create: ['创建 Python 虚拟环境 / Creating Python virtual environment', 'Creating Python virtual environment'],
  venv_verify: ['验证 Python 版本 / Verifying Python version', 'Verifying Python version'],
  requirements: ['下载并校验 requirements / Downloading verified requirements', 'Downloading verified requirements'],
  wheelhouse_download: ['下载并校验离线 wheelhouse / Downloading and verifying offline wheelhouse', 'Downloading and verifying offline wheelhouse'],
  wheelhouse_extract: ['解包离线 wheelhouse / Extracting offline wheelhouse', 'Extracting offline wheelhouse'],
  pip_install: ['开始离线安装 Python 依赖 / Starting offline Python dependency installation', 'Starting offline Python dependency installation'],
  pip_complete: ['Python 依赖安装成功 / Python dependency installation succeeded', 'Python dependency installation succeeded'],
  launch_isolation: ['节点正在准备进程隔离 / Preparing process isolation', 'Preparing process isolation'],
  node_allocated: ['节点已分配，开始准备运行环境', 'Node assigned; preparing runtime environment'],
  prepare_failed: ['环境准备失败，请查看此前安装阶段', 'Environment preparation failed; review earlier installation logs'],
  prepare_complete: ['环境准备完成', 'Environment preparation complete'],
  launch_start: ['正在启动隔离训练进程', 'Starting isolated training process'],
} as const
const FAILURE = {
  isolation: ['节点原生进程隔离启动失败 / Native process isolation failed', 'Native process isolation failed'],
  quota: ['节点资源配额初始化失败 / Resource quota initialization failed', 'Resource quota initialization failed'],
  entrypoint: ['训练入口不存在或无效 / Training entrypoint missing or invalid', 'Training entrypoint missing or invalid'],
  dependency: ['启动依赖缺失 / Startup dependency missing', 'Startup dependency missing'],
  account: ['节点隔离账户不可用 / Isolation account unavailable', 'Isolation account unavailable'],
  generic: ['隔离训练进程启动失败 / Isolated process startup failed', 'Isolated process startup failed'],
} as const
const P = [
  ['处理已校验依赖 / Processing verified dependency', 'Processing verified dependency'],
  ['安装依赖 / Installing collected packages', 'Installing collected packages'],
  ['已安装 / Successfully installed', 'Successfully installed'],
  ['找不到兼容版本 / No compatible version', 'No compatible version'],
  ['找不到匹配发行包 / No matching distribution', 'No matching distribution'],
  ['安装系统错误 / Installation OS error', 'Installation OS error'],
  ['依赖解析失败 / Dependency resolution failed', 'Dependency resolution failed'],
  ['pip 报错 / pip reported an error', 'pip reported an error'],
  ['已安装 / Successfully installed', 'Successfully installed'],
] as const
const PROCESS = new Set(['venv_create', 'venv_verify', 'pip_install'])
const TOKEN = /^[A-Za-z0-9][A-Za-z0-9_.+-]{0,112}$/
const MAX_COUNTER = 2 ** 40
const KEY = 'training_core.log.preparation.'
type T = TrainingI18n['t']
type RecordValue = Record<string, unknown>
function record(value: unknown): value is RecordValue { return typeof value === 'object' && value !== null && !Array.isArray(value) }
function own(value: object, key: string): boolean { return Object.hasOwn(value, key) }
function exact(value: RecordValue, keys: readonly string[]): boolean { return Object.keys(value).length === keys.length && keys.every(key => own(value, key)) }
function number(value: unknown, min: number, max: number): value is number { return typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max }
function tokens(value: unknown): value is string[] { return Array.isArray(value) && value.length <= 12 && value.every(x => typeof x === 'string' && TOKEN.test(x)) }
function stageText(stage: keyof typeof S, t: T): string { return t(KEY + 'stages.' + stage, S[stage][1]) }
function prefix(t: T): string { return t(KEY + 'prefix', 'Preparation') }
function invalid(t: T): string { return `[${prefix(t)}] ${t(KEY + 'invalid', 'Unrecognized preparation message')}` }
function render(value: unknown, t: T): string {
  if (!record(value) || typeof value.stage !== 'string') return invalid(t)
  const stage = value.stage
  if (stage === 'startup_failed' && exact(value, ['stage', 'reason']) && typeof value.reason === 'string' && own(FAILURE, value.reason)) {
    const reason = value.reason as keyof typeof FAILURE
    return `[${prefix(t)}] ${t(KEY + 'failures.' + reason, FAILURE[reason][1])}`
  }
  if (!own(S, stage)) return invalid(t)
  if (exact(value, ['stage'])) return `[${prefix(t)}] ${stageText(stage as keyof typeof S, t)}`
  if (stage === 'pip_install' && value.state === 'projection' && exact(value, ['stage', 'state', 'kind', 'tokens']) && number(value.kind, 0, 8) && tokens(value.tokens)) {
    const label = t(KEY + 'projection.' + value.kind, P[value.kind]![1])
    return `[${value.kind === 8 ? 'uv' : 'pip'}] ${label}${value.tokens.length ? ': ' + value.tokens.join(', ') : ''}`
  }
  if (PROCESS.has(stage) && exact(value, ['stage', 'state', 'elapsed', 'stdout', 'stderr', 'skipped', 'exit', 'timeout']) &&
    number(value.elapsed, 0, 3600) && number(value.stdout, 0, MAX_COUNTER) && number(value.stderr, 0, MAX_COUNTER) && number(value.skipped, 0, MAX_COUNTER) && typeof value.timeout === 'boolean') {
    const isActive = value.state === 'active' && value.exit === null && !value.timeout
    const isFinished = value.state === 'finished' && number(value.exit, -255, 2 ** 32)
    if (isActive || isFinished) {
      const params = { stage: stageText(stage as keyof typeof S, t), elapsed: value.elapsed, stdout: value.stdout, stderr: value.stderr, skipped: value.skipped, exit: String(value.exit ?? '') }
      return `[${prefix(t)}] ${t(KEY + (isFinished ? (value.timeout ? 'timeoutSummary' : 'finishedSummary') : 'activeSummary'),
        isFinished ? '{stage} — completed ({exit}), {elapsed}s, stdout {stdout} B, stderr {stderr} B, hidden lines {skipped}' : '{stage} — active, {elapsed}s, stdout {stdout} B, stderr {stderr} B, hidden lines {skipped}', params)}`
    }
  }
  return invalid(t)
}

/** Only call for trusted preparation-stage source metadata, never raw installer/training output. */
export function formatPreparationLog(text: string, t: T): string {
  if (text.startsWith(MARKER)) {
    if (text.length > 2048) return invalid(t)
    try { return render(JSON.parse(text.slice(MARKER.length)), t) } catch { return invalid(t) }
  }
  if (text.startsWith(LEGACY_PREFIX)) {
    const rest = text.slice(LEGACY_PREFIX.length)
    for (const [stage, [legacy]] of Object.entries(S)) {
      if (rest === legacy + '。') return render({ stage }, t)
      if (!PROCESS.has(stage) || !rest.startsWith(legacy + '。')) continue
      const tail = rest.slice(legacy.length + 1)
      const active = /^ 正在执行 \/ Process active: (\d+)s, stdout (\d+) B, stderr (\d+) B; 未展示 \/ skipped (\d+) lines\.$/.exec(tail)
      if (active) return render({ stage, state: 'active', elapsed: Number(active[1]), stdout: Number(active[2]), stderr: Number(active[3]), skipped: Number(active[4]), exit: null, timeout: false }, t)
      const finished = /^ exit=(-?\d+)( timeout)? 进程输出汇总 \/ Final process output: (\d+)s, stdout (\d+) B, stderr (\d+) B; 未展示 \/ skipped (\d+) lines\.$/.exec(tail)
      if (finished) return render({ stage, state: 'finished', elapsed: Number(finished[3]), stdout: Number(finished[4]), stderr: Number(finished[5]), skipped: Number(finished[6]), exit: Number(finished[1]), timeout: Boolean(finished[2]) }, t)
    }
    for (const [reason, [legacy]] of Object.entries(FAILURE)) if (rest === legacy + '。') return render({ stage: 'startup_failed', reason }, t)
    return text
  }
  for (let kind = 0; kind < P.length; kind++) {
    const legacy = `[${kind === 8 ? 'uv' : 'pip'}] ${P[kind]![0]}`
    if (text === legacy + '。') return render({ stage: 'pip_install', state: 'projection', kind, tokens: [] }, t)
    if (text.startsWith(legacy + ': ')) {
      const values = text.slice(legacy.length + 2).split(', ')
      if (tokens(values)) return render({ stage: 'pip_install', state: 'projection', kind, tokens: values }, t)
    }
  }
  return text
}
