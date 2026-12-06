import { watch } from 'vue'
import { type RouteLocationRaw, type Router, useRoute, useRouter } from 'vue-router'

export type BackExcludeMatcher =
  | string
  | RegExp
  | ((backPathname: string, backFullPath: string) => boolean)

export interface UseTrainingPageBackOptions {
  fallback: () => RouteLocationRaw
  excludeBackPatterns?: () => BackExcludeMatcher[]
  sameEntityExclude?: boolean
}

export interface GoBackOptions {
  forceFallback?: boolean
  replace?: boolean
}

interface RouterHistoryStateSnapshot {
  back?: unknown
  current?: unknown
  position?: unknown
}

/** 从 Vue Router 历史状态或浏览器 window.history.state 读取当前快照。 */
export function readRouterHistoryState(router: Router | null | undefined): RouterHistoryStateSnapshot | null {
  const optionsWithHistory = (router as { options?: { history?: { state?: unknown } } } | null | undefined)?.options
  const routerHistoryState = optionsWithHistory?.history?.state
  if (routerHistoryState && typeof routerHistoryState === 'object') {
    const candidate = routerHistoryState as RouterHistoryStateSnapshot
    if ('back' in candidate || 'position' in candidate || 'current' in candidate) {
      return candidate
    }
  }
  if (typeof window !== 'undefined' && window.history?.state && typeof window.history.state === 'object') {
    return window.history.state as RouterHistoryStateSnapshot
  }
  return null
}

/** 规范化 history.state.back 字符串，统一为以 "/" 开头的站内路径。 */
export function normalizeBackFullPath(rawBack: unknown): string | null {
  if (typeof rawBack !== 'string') return null
  const trimmed = rawBack.trim()
  if (!trimmed) return null
  const normalized = trimmed.startsWith('#/') ? trimmed.slice(1) : trimmed
  return normalized.startsWith('/') ? normalized : null
}

/** 提取路由完整路径中的 pathname（剥离 query、hash 与尾部斜杠）。 */
export function extractRoutePathname(fullPath: string | null | undefined): string {
  if (typeof fullPath !== 'string' || !fullPath) return '/'
  const withoutHash = fullPath.split('#', 1)[0] ?? ''
  const withoutQuery = withoutHash.split('?', 1)[0] ?? ''
  if (withoutQuery.length > 1 && withoutQuery.endsWith('/')) {
    return withoutQuery.slice(0, -1)
  }
  return withoutQuery || '/'
}

function matchesExcludePattern(
  matcher: BackExcludeMatcher,
  backPathname: string,
  backFullPath: string,
): boolean {
  if (typeof matcher === 'string') {
    const clean = matcher.trim()
    if (!clean) return false
    if (clean.endsWith('/')) {
      return backPathname === clean.slice(0, -1) || backPathname.startsWith(clean)
    }
    const normalizedPattern = extractRoutePathname(clean)
    return backPathname === normalizedPattern || backPathname.startsWith(`${normalizedPattern}/`)
  }
  if (matcher instanceof RegExp) {
    return matcher.test(backFullPath) || matcher.test(backPathname)
  }
  return matcher(backPathname, backFullPath)
}

/** 判断入口前驱路由是否适合作为当前页面的"返回上一步"目标。 */
export function isValidBackTarget(
  entryBack: string | null,
  currentPath: string,
  excludePatterns: BackExcludeMatcher[],
): entryBack is string {
  if (!entryBack) return false
  const backPathname = extractRoutePathname(entryBack)
  const currentPathname = extractRoutePathname(currentPath)
  if (backPathname === currentPathname) return false
  if (backPathname === '/login' || backPathname.startsWith('/login/')) return false
  if (backPathname === '/install' || backPathname.startsWith('/install/')) return false
  return !excludePatterns.some(matcher => matchesExcludePattern(matcher, backPathname, entryBack))
}

/**
 * 统一处理训练管理详情页与子页面的"返回上一步"导航：
 * 1. 记录进入当前页面路径时的 history.state.position 与前置页面路径；
 * 2. 页内切换 Tab、分页、筛选或抽屉选中态仅推进同一路由的 query/hash 时，
 *    点击返回直接跨越全部页内操作历史（router.go(-delta)）回到进入本页前的上一步；
 * 3. 若当前页通过深链接直达、浏览器后退重入同页查询历史、或前置来源属于排除路径
 *    （如提交页、子级详情页、登录页），则兜底跳转到明确的父级路由。
 */
export function useTrainingPageBack(options: UseTrainingPageBackOptions) {
  const route = useRoute()
  const router = useRouter()

  let capturedPath = ''
  let entryPosition: number | null = null
  let entryBack: string | null = null

  function currentRoutePath(): string {
    return typeof route?.path === 'string' ? route.path : ''
  }

  function captureEntryState(): void {
    capturedPath = extractRoutePathname(currentRoutePath())
    const snap = readRouterHistoryState(router)
    entryPosition = typeof snap?.position === 'number' ? snap.position : null
    entryBack = normalizeBackFullPath(snap?.back)
  }

  captureEntryState()

  watch(
    () => currentRoutePath(),
    (nextPath) => {
      if (extractRoutePathname(nextPath) !== capturedPath) {
        captureEntryState()
      }
    },
    { flush: 'sync' },
  )

  function resolveExcludePatterns(): BackExcludeMatcher[] {
    return options.excludeBackPatterns ? options.excludeBackPatterns() : []
  }

  function hasValidEntryBack(): boolean {
    return isValidBackTarget(entryBack, currentRoutePath(), resolveExcludePatterns())
  }

  function getEntryBackPathname(): string | null {
    return entryBack ? extractRoutePathname(entryBack) : null
  }

  function resolveHistoryBackDelta(): number | null {
    if (entryPosition === null || entryPosition < 1) return null
    if (!hasValidEntryBack()) return null
    const snap = readRouterHistoryState(router)
    const currentPos = typeof snap?.position === 'number' ? snap.position : null
    if (currentPos === null || currentPos < entryPosition) return null
    const delta = currentPos - entryPosition + 1
    if (delta < 1 || delta > currentPos) return null
    return delta
  }

  function goBack(actionOptions?: GoBackOptions): Promise<unknown> | void {
    if (!actionOptions?.forceFallback) {
      const delta = resolveHistoryBackDelta()
      if (delta !== null && typeof router?.go === 'function') {
        router.go(-delta)
        return
      }
    }
    const target = options.fallback()
    if (actionOptions?.replace && typeof router?.replace === 'function') {
      return router.replace(target)
    }
    if (typeof router?.push === 'function') {
      return router.push(target)
    }
  }

  return {
    goBack,
    hasValidEntryBack,
    getEntryBackPathname,
  }
}
