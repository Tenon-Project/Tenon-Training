/**
 * 项目代码仓库浏览数据层。
 */
import { computed, ref, watch, type Ref } from 'vue'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { sameUuid, canonicalUuid } from '../utils/uuid.ts'
import { decodeBase64Bytes, decodeUtf8Text, findCodeReadmeEntry } from '../utils/codeSyntaxHighlight.ts'
import { useTrainingApi } from './useTrainingApi.ts'
import { useTrainingI18n } from './useTrainingI18n.ts'
import {
  parseCodeBranchList,
  parseCodeCommitList,
  parseCodeFileContent,
  parseCodeRepositoryList,
  parseRepositoryProvisioningFailure,
  parseCodePlatformUnavailable,
  parseCodeTreeList,
  parseCodeTreeSearch,
  type CodeBranch,
  type CodeCommit,
  type CodeFileContent,
  type CodeRepository,
  type CodeTreeEntry,
} from './codeDeliveryParsers.ts'

interface CodeWorkspaceOptions {
  projectId: Readonly<Ref<string>>
  active: Readonly<Ref<boolean>>
}

export function useCodeWorkspace(options: CodeWorkspaceOptions) {
  const { apiCall } = useTrainingApi()
  const { t } = useTrainingI18n()

  const repositories = ref<CodeRepository[]>([])
  const branches = ref<CodeBranch[]>([])
  const branchesHasMore=ref(false)
  const commits = ref<CodeCommit[]>([])
  const entries = ref<CodeTreeEntry[]>([])
  const treeByPath = ref<Record<string, CodeTreeEntry[]>>(Object.create(null))
  const sidebarLoading = ref<string[]>([])
  const sidebarErrors = ref<string[]>([])
  let treeCacheCommit = ''
  let sidebarGeneration = 0
  const sidebarRequests = new Map<string, AbortController>()
  const file = ref<CodeFileContent | null>(null)
  const requestedFilePath = ref('')
  const readmeContent = ref<string | null>(null)
  const readmeLoading = ref(false)

  const loading = ref(false)
  const provisioningFailed = ref(false)
  const codePlatformUnavailable = ref(false)
  const ready = ref(false)
  const errorMessage = ref('')
  const branchesLoading = ref(false)
  const commitsLoading = ref(false)
  const treeLoading = ref(false)
  const treeReady = ref(false)
  const branchesReady = ref(false)
  const commitsReady = ref(false)
  const historicalSelection = ref(false)
  const selectedCommitRecord = ref<CodeCommit | null>(null)
  const fileLoading = ref(false)
  const branchesError = ref('')
  const commitsError = ref('')
  const treeError = ref('')
  const fileError = ref('')

  const selectedRepositoryId = ref('')
  const selectedBranch = ref('')
  const selectedCommit = ref('')
  const currentPath = ref('')

  const repository = computed(
    () => repositories.value.find(item => item.id === selectedRepositoryId.value) || null,
  )
  /**
   * 仓库正在创建中。
   *
   * 仓库由系统在项目创建时自动开通，前端不会产生建仓请求，因此这里只认
   * 已落库的 `provisioning` 行；若目录里一直没有行，就展示「系统自动开通中」。
   */
  const provisioningRepository = computed(
    () => repositories.value.find(item => item.status === 'provisioning') || null,
  )
  const selectedCommitRow = computed(
    () => commits.value.find(item => item.sha === selectedCommit.value)
      || (selectedCommitRecord.value?.sha === selectedCommit.value ? selectedCommitRecord.value : null),
  )
  const isLatestCommit = computed(
    () => Boolean(commitsReady.value && !historicalSelection.value && selectedCommit.value
      && selectedCommit.value === commits.value[0]?.sha),
  )
  const browsingLoading = computed(() => loading.value || branchesLoading.value || commitsLoading.value || treeLoading.value)
  const emptyRepository = computed(() => branchesReady.value && !branchesLoading.value && !branchesError.value
    && branches.value.length === 0 && !branchesHasMore.value && !selectedBranch.value)
  const emptyBranch = computed(() => commitsReady.value && !commitsLoading.value && !commitsError.value
    && Boolean(selectedBranch.value) && commits.value.length === 0 && !selectedCommit.value)
  const readmeEntry = computed(() => findCodeReadmeEntry(entries.value))
  const breadcrumbs = computed(() =>
    currentPath.value
      .split('/')
      .filter(Boolean)
      .map((name, index, parts) => ({ name, path: parts.slice(0, index + 1).join('/') })),
  )

  let destroyed = false
  let needsReload = false
  let catalogSerial = 0
  let branchSerial = 0
  let commitSerial = 0
  let treeSerial = 0
  let fileSerial = 0
  let readmeSerial = 0
  let catalogAbort: AbortController | null = null
  let branchAbort: AbortController | null = null
  let commitAbort: AbortController | null = null
  let treeAbort: AbortController | null = null
  let fileAbort: AbortController | null = null
  let readmeAbort: AbortController | null = null

  // 按不可变 commit SHA 缓存目录与文件内容（有界 LRU，仅限当前 project，跨分支复用、切换项目或销毁清空）。
  const MAX_IMMUTABLE_TREE_CACHE = 128
  const MAX_IMMUTABLE_FILE_CACHE = 64
  const immutableTreeCache = new Map<string, CodeTreeEntry[]>()
  const immutableFileCache = new Map<string, CodeFileContent>()

  function cacheScopeKey(project: string, repoId: string, commit: string, path: string): string {
    return `${project}:${repoId}:${commit}:${path}`
  }

  function lruGet<T>(map: Map<string, T>, key: string): T | undefined {
    if (!map.has(key)) return undefined
    const val = map.get(key)!
    map.delete(key)
    map.set(key, val)
    return val
  }

  function lruSet<T>(map: Map<string, T>, key: string, value: T, maxSize: number): void {
    if (map.has(key)) map.delete(key)
    map.set(key, value)
    while (map.size > maxSize) {
      const oldest = map.keys().next().value
      if (oldest === undefined) break
      map.delete(oldest)
    }
  }

  function clearImmutableCaches(): void {
    immutableTreeCache.clear()
    immutableFileCache.clear()
  }

  function resetReadme(): void {
    readmeSerial += 1
    readmeAbort?.abort()
    readmeAbort = null
    readmeContent.value = null
    readmeLoading.value = false
  }

  function resetSidebar(): void {
    sidebarGeneration++
    for (const controller of sidebarRequests.values()) controller.abort()
    sidebarRequests.clear()
    treeByPath.value = Object.create(null)
    sidebarLoading.value = []
    sidebarErrors.value = []
    treeCacheCommit = ''
  }

  function cacheTree(commit: string, path: string, rows: CodeTreeEntry[]): void {
    if (treeCacheCommit !== commit) { resetSidebar(); treeCacheCommit = commit }
    treeByPath.value = Object.assign(Object.create(null), treeByPath.value, { [path]: rows })
  }

  function resetBrowsing(): void {
    resetSidebar()
    branchSerial += 1
    commitSerial += 1
    treeSerial += 1
    fileSerial += 1
    branchAbort?.abort()
    commitAbort?.abort()
    treeAbort?.abort()
    fileAbort?.abort()
    resetReadme()
    branches.value = []
    branchesHasMore.value=false
    commits.value = []
    entries.value = []
    file.value = null
    requestedFilePath.value = ''
    selectedBranch.value = ''
    selectedCommit.value = ''
    selectedCommitRecord.value = null
    historicalSelection.value = false
    branchesReady.value = false
    commitsReady.value = false
    treeReady.value = false
    currentPath.value = ''
    branchesLoading.value = false
    commitsLoading.value = false
    treeLoading.value = false
    fileLoading.value = false
    branchesError.value = ''
    commitsError.value = ''
    treeError.value = ''
    fileError.value = ''
  }

  function reset(): void {
    catalogSerial += 1
    catalogAbort?.abort()
    clearImmutableCaches()
    repositories.value = []
    provisioningFailed.value = false
    codePlatformUnavailable.value = false
    selectedRepositoryId.value = ''
    loading.value = false
    ready.value = false
    errorMessage.value = ''
    resetBrowsing()
  }

  async function load(): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed || !options.active.value) return
    catalogAbort?.abort()
    resetBrowsing()
    const request = ++catalogSerial
    const controller = new AbortController()
    catalogAbort = controller
    const current = () => !destroyed && request === catalogSerial
      && project === options.projectId.value && options.active.value
    loading.value = true
    ready.value = false
    errorMessage.value = ''
    try {
      const response = await apiCall<unknown>(
        client => client.get(trainingEndpoints.code.repositories(project), { signal: controller.signal, headers: { 'Cache-Control': 'no-cache' } }),
        { silent: true },
      )
      if (!current()) return
      const parsed = parseCodeRepositoryList(response)
      if (parsed.some(item => !sameUuid(item.project_id, project))) {
        throw new Error('Code repository scope invalid')
      }
      if (new Set(parsed.map(item => canonicalUuid(item.id))).size !== parsed.length) {
        throw new Error('Code repository duplicates')
      }
      repositories.value = parsed
      provisioningFailed.value = parseRepositoryProvisioningFailure(response)
      codePlatformUnavailable.value = parseCodePlatformUnavailable(response)
      const active = parsed.find(item => item.status === 'active') || null
      selectedRepositoryId.value = active ? active.id : ''
      ready.value = true
      if (active) await selectRepositoryInternal(active)
    } catch {
      if (!current()) return
      repositories.value = []
      provisioningFailed.value = false
      codePlatformUnavailable.value = false
      selectedRepositoryId.value = ''
      errorMessage.value = t('training_core.codeWorkspace.errors.loadFailed')
    } finally {
      if (current()) loading.value = false
    }
  }

  async function selectRepositoryInternal(target: CodeRepository): Promise<void> {
    resetBrowsing()
    selectedRepositoryId.value = target.id
    await loadBranches(target)
  }

  async function loadBranches(target: CodeRepository, preferredBranch?: string): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed || !options.active.value) return
    branchAbort?.abort()
    const request = ++branchSerial
    const controller = new AbortController()
    branchAbort = controller
    const current = () => !destroyed && request === branchSerial
      && project === options.projectId.value && selectedRepositoryId.value === target.id && options.active.value
    branchesReady.value = false
    branchesLoading.value = true
    branchesError.value = ''

    // 当已知初始分支（preferredBranch 或仓库 default_branch）时，与 branches 并发拉取 commits，
    // 消除“先等 branches 再发 commits”的串行瀑布；若 branches 返回实际默认分支不同则自动丢弃并切到目标分支。
    const speculativeBranch = preferredBranch || target.default_branch || ''
    let speculativeCommitPromise: Promise<unknown> | null = null
    if (speculativeBranch) {
      speculativeCommitPromise = apiCall<unknown>(
        client => client.get(
          trainingEndpoints.code.commits(target.id, project, { ref: speculativeBranch, limit: 30 }),
          { signal: controller.signal, headers: { 'Cache-Control': 'no-cache' } },
        ),
        { silent: true },
      ).catch(() => null)
    }

    try {
      const response = await apiCall<unknown>(
        client => client.get(
          trainingEndpoints.code.branches(target.id, project, { limit: 50 }),
          { signal: controller.signal, headers: { 'Cache-Control': 'no-cache' } },
        ),
        { silent: true },
      )
      if (!current()) return
      const parsed = parseCodeBranchList(response)
      branches.value = parsed.list
      branchesHasMore.value=parsed.has_more
      branchesReady.value = true
      const preferred = parsed.list.find(item => item.name === preferredBranch)
        || parsed.list.find(item => item.name === target.default_branch)
        || parsed.list.find(item => item.name === parsed.default_branch)
        || parsed.list[0]
      if (preferredBranch) {
        const preloaded = speculativeBranch === preferredBranch ? speculativeCommitPromise : null
        await loadCommits(target, preferredBranch, 'switch', preloaded)
        if (current() && selectedCommit.value && !branches.value.some(item=>item.name===preferredBranch)) {
          branches.value = [...branches.value,{name:preferredBranch}]
        }
      } else if (preferred) {
        const preloaded = speculativeBranch === preferred.name ? speculativeCommitPromise : null
        await loadCommits(target, preferred.name, 'switch', preloaded)
      }
    } catch {
      if (current()) branchesError.value = t('training_core.codeWorkspace.errors.branchesFailed')
    } finally {
      if (current()) branchesLoading.value = false
    }
  }

  function cancelTreeAndFile(): void {
    treeSerial += 1
    fileSerial += 1
    treeAbort?.abort()
    fileAbort?.abort()
    resetReadme()
    treeLoading.value = false
    treeReady.value = false
    fileLoading.value = false
    treeError.value = ''
    fileError.value = ''
    entries.value = []
    file.value = null
    requestedFilePath.value = ''
  }

  async function loadCommits(
    target: CodeRepository,
    branch: string,
    mode: 'switch' | 'refresh' | 'latest' = 'switch',
    preloadedResponse?: Promise<unknown> | null,
  ): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed || !options.active.value) return
    const sameBranch = selectedBranch.value === branch
    const preserve = sameBranch && mode !== 'switch'
    const preserveHistorical = preserve && mode === 'refresh' && historicalSelection.value
    const previousCommit = selectedCommit.value
    commitAbort?.abort()
    const request = ++commitSerial
    const controller = new AbortController()
    commitAbort = controller
    if (!preserve) {
      cancelTreeAndFile()
      resetSidebar()
      commits.value = []
      commitsReady.value = false
      selectedCommit.value = ''
      selectedCommitRecord.value = null
      historicalSelection.value = false
      currentPath.value = ''
    }
    selectedBranch.value = branch
    const current = () => !destroyed && request === commitSerial && !controller.signal.aborted
      && project === options.projectId.value && selectedRepositoryId.value === target.id
      && selectedBranch.value === branch && options.active.value
    commitsLoading.value = true
    commitsError.value = ''
    try {
      const preloaded = preloadedResponse ? await preloadedResponse : null
      if (!current()) return
      const response = preloaded !== null && preloaded !== undefined
        ? preloaded
        : await apiCall<unknown>(
            client => client.get(trainingEndpoints.code.commits(target.id, project, { ref: branch, limit: 30 }),
              { signal: controller.signal, headers: { 'Cache-Control': 'no-cache' } }),
            { silent: true },
          )
      if (!current()) return
      const parsed = parseCodeCommitList(response)
      if (parsed.ref !== branch) throw new Error('Commit branch scope invalid')
      commits.value = parsed.list
      commitsReady.value = true
      const head = parsed.list[0]
      if (preserveHistorical && historicalSelection.value && selectedCommit.value === previousCommit) return
      if (!head) {
        cancelTreeAndFile()
        resetSidebar()
        selectedCommit.value = ''
        selectedCommitRecord.value = null
        historicalSelection.value = false
        currentPath.value = ''
        return
      }
      historicalSelection.value = false
      if (selectedCommit.value === head.sha && treeReady.value && mode === 'refresh') return
      selectedCommitRecord.value = head
      await loadTree(target, head.sha, '')
    } catch {
      if (current()) commitsError.value = t('training_core.codeWorkspace.errors.commitsFailed')
    } finally {
      if (current()) commitsLoading.value = false
    }
  }

  async function loadReadme(target: CodeRepository, commit: string, path: string): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed || !path || !options.active.value) return
    readmeAbort?.abort()
    const branch = selectedBranch.value
    const directory = currentPath.value
    const request = ++readmeSerial
    const controller = new AbortController()
    readmeAbort = controller
    const current = () => !destroyed && request === readmeSerial
      && project === options.projectId.value
      && selectedRepositoryId.value === target.id
      && selectedCommit.value === commit && selectedBranch.value === branch && currentPath.value === directory
      && options.active.value && !controller.signal.aborted

    const fileCacheKey = cacheScopeKey(project, target.id, commit, path)
    const cachedFile = lruGet(immutableFileCache, fileCacheKey)
    if (cachedFile) {
      try {
        readmeContent.value = decodeUtf8Text(decodeBase64Bytes(cachedFile.content))
      } catch {
        readmeContent.value = null
      }
      readmeLoading.value = false
      return
    }

    readmeLoading.value = true
    readmeContent.value = null
    try {
      const response = await apiCall<unknown>(
        client => client.get(
          trainingEndpoints.code.file(target.id, project, { commit, path }),
          { signal: controller.signal },
        ),
        { silent: true },
      )
      const parsed = parseCodeFileContent(response)
      if (parsed.commit !== commit || parsed.path !== path) throw new Error('README scope invalid')
      // 不可变 commit 内容写入缓存前仅要求未销毁且项目/仓库匹配，不因分支切换污染视图态。
      if (!destroyed && project === options.projectId.value) {
        lruSet(immutableFileCache, fileCacheKey, parsed, MAX_IMMUTABLE_FILE_CACHE)
      }
      if (!current()) return
      const text = decodeUtf8Text(decodeBase64Bytes(parsed.content))
      readmeContent.value = text
    } catch {
      if (current()) readmeContent.value = null
    } finally {
      if (current()) readmeLoading.value = false
    }
  }

  async function loadTree(target: CodeRepository, commit: string, path: string): Promise<void> {
    const project = options.projectId.value
    if (!project || !commit || destroyed || !options.active.value) return
    const branch = selectedBranch.value
    cancelTreeAndFile()
    if (selectedCommit.value !== commit) resetSidebar()
    selectedCommit.value = commit
    currentPath.value = path

    const treeCacheKey = cacheScopeKey(project, target.id, commit, path)
    const cachedRows = lruGet(immutableTreeCache, treeCacheKey)
    if (cachedRows) {
      cacheTree(commit, path, cachedRows)
      entries.value = cachedRows
      treeReady.value = true
      treeLoading.value = false
      const readme = findCodeReadmeEntry(cachedRows)
      if (readme && readme.size_bytes <= 512 * 1024) void loadReadme(target, commit, readme.path)
      return
    }

    const request = ++treeSerial
    const controller = new AbortController()
    treeAbort = controller
    const current = () => !destroyed && request === treeSerial && !controller.signal.aborted
      && project === options.projectId.value && selectedRepositoryId.value === target.id
      && selectedBranch.value === branch && selectedCommit.value === commit
      && currentPath.value === path && options.active.value
    treeLoading.value = true
    try {
      const response = await apiCall<unknown>(
        client => client.get(trainingEndpoints.code.tree(target.id, project, { commit, path }), { signal: controller.signal }),
        { silent: true },
      )
      const parsed = parseCodeTreeList(response)
      if (parsed.commit !== commit || parsed.path !== path) throw new Error('Tree scope invalid')
      if (!destroyed && project === options.projectId.value) {
        lruSet(immutableTreeCache, treeCacheKey, parsed.entries, MAX_IMMUTABLE_TREE_CACHE)
      }
      if (!current()) return
      cacheTree(commit, path, parsed.entries)
      entries.value = parsed.entries
      treeReady.value = true
      const readme = findCodeReadmeEntry(parsed.entries)
      if (readme && readme.size_bytes <= 512 * 1024) void loadReadme(target, commit, readme.path)
    } catch {
      if (current()) treeError.value = t('training_core.codeWorkspace.errors.treeFailed')
    } finally {
      if (current()) treeLoading.value = false
    }
  }

  async function loadFile(target: CodeRepository, commit: string, path: string): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed || !path || !options.active.value) return
    const branch = selectedBranch.value, directory = currentPath.value
    fileAbort?.abort()
    file.value = null
    requestedFilePath.value = path

    const fileCacheKey = cacheScopeKey(project, target.id, commit, path)
    const cachedFile = lruGet(immutableFileCache, fileCacheKey)
    if (cachedFile) {
      file.value = cachedFile
      fileLoading.value = false
      fileError.value = ''
      return
    }

    const request = ++fileSerial
    const controller = new AbortController()
    fileAbort = controller
    const current = () => !destroyed && request === fileSerial
      && project === options.projectId.value
      && selectedRepositoryId.value === target.id && selectedBranch.value === branch
      && selectedCommit.value === commit && currentPath.value === directory && options.active.value && !controller.signal.aborted
    fileLoading.value = true
    fileError.value = ''
    try {
      const response = await apiCall<unknown>(
        client => client.get(
          trainingEndpoints.code.file(target.id, project, { commit, path }),
          { signal: controller.signal },
        ),
        { silent: true },
      )
      const parsed = parseCodeFileContent(response)
      if (parsed.commit !== commit || parsed.path !== path) throw new Error('File scope invalid')
      if (!destroyed && project === options.projectId.value) {
        lruSet(immutableFileCache, fileCacheKey, parsed, MAX_IMMUTABLE_FILE_CACHE)
      }
      if (!current()) return
      file.value = parsed
    } catch {
      if (current()) fileError.value = t('training_core.codeWorkspace.errors.fileFailed')
    } finally {
      if (current()) fileLoading.value = false
    }
  }

  async function selectRepository(id: string): Promise<void> {
    const target = repositories.value.find(item => item.id === id && item.status === 'active')
    if (target && target.id !== selectedRepositoryId.value) await selectRepositoryInternal(target)
  }

  async function selectBranch(name: string): Promise<void> {
    const target = repository.value
    if (!target || !name || name === selectedBranch.value) return
    await loadCommits(target, name)
  }

  async function selectCommit(sha: string): Promise<void> {
    const target = repository.value
    const row = commits.value.find(item => item.sha === sha)
    if (!target || !sha || !row) return
    if (commitsLoading.value) {
      commitSerial += 1
      commitAbort?.abort()
      commitsLoading.value = false
    }
    historicalSelection.value = sha !== commits.value[0]?.sha
    selectedCommitRecord.value = row
    await loadTree(target, sha, '')
  }

  async function resetToLatestCommit(): Promise<void> {
    const target = repository.value
    if (target && selectedBranch.value) await loadCommits(target, selectedBranch.value, 'latest')
  }

  async function refreshHead(): Promise<void> {
    const target = repository.value
    if (!target || loading.value || branchesLoading.value || commitsLoading.value || treeLoading.value || fileLoading.value) return
    clearImmutableCaches()
    if (selectedBranch.value) await loadCommits(target, selectedBranch.value, 'refresh')
    else if (emptyRepository.value) await loadBranches(target)
  }

  async function retryTree(): Promise<void> {
    if (commitsError.value) {
      const target = repository.value
      if (target && selectedBranch.value) await loadCommits(target, selectedBranch.value, 'refresh')
      return
    }
    if (fileError.value && requestedFilePath.value && treeReady.value) {
      await openFile(requestedFilePath.value)
      return
    }
    const target = repository.value
    if (target && selectedCommit.value) await loadTree(target, selectedCommit.value, currentPath.value)
  }

  function hasTreeEntry(path: string, kind: 'directory' | 'file'): boolean {
    return Object.values(treeByPath.value).some(rows => rows.some(row => row.path === path && row.kind === kind))
  }

  async function loadSidebarDirectory(path: string): Promise<void> {
    const target = repository.value
    const commit = selectedCommit.value
    const project = options.projectId.value
    if (!target || !commit || !project || destroyed || !options.active.value || !treeReady.value || treeCacheCommit !== commit
      || (path && !hasTreeEntry(path, 'directory')) || Object.hasOwn(treeByPath.value, path) || sidebarRequests.has(path)) return
    const treeCacheKey = cacheScopeKey(project, target.id, commit, path)
    const cachedRows = lruGet(immutableTreeCache, treeCacheKey)
    if (cachedRows) {
      cacheTree(commit, path, cachedRows)
      return
    }
    const generation = sidebarGeneration
    const controller = new AbortController()
    sidebarRequests.set(path, controller)
    sidebarLoading.value = [...sidebarLoading.value, path]
    sidebarErrors.value = sidebarErrors.value.filter(item => item !== path)
    const current = () => !destroyed && generation === sidebarGeneration && project === options.projectId.value
      && target.id === selectedRepositoryId.value && commit === selectedCommit.value && options.active.value
    try {
      const response = await apiCall<unknown>(client => client.get(
        trainingEndpoints.code.tree(target.id, project, { commit, path }), { signal: controller.signal },
      ), { silent: true })
      const parsed = parseCodeTreeList(response)
      if (parsed.commit !== commit || parsed.path !== path) throw new Error('Tree scope invalid')
      if (!destroyed && project === options.projectId.value) {
        lruSet(immutableTreeCache, treeCacheKey, parsed.entries, MAX_IMMUTABLE_TREE_CACHE)
      }
      if (!current()) return
      cacheTree(commit, path, parsed.entries)
    } catch {
      if (current()) sidebarErrors.value = [...sidebarErrors.value, path]
    } finally {
      if (sidebarRequests.get(path) === controller) sidebarRequests.delete(path)
      if (current()) sidebarLoading.value = sidebarLoading.value.filter(item => item !== path)
    }
  }

  async function searchTree(query: string, page: number, signal: AbortSignal) {
    const target = repository.value, commit = selectedCommit.value, project = options.projectId.value, branch = selectedBranch.value
    if (!target || !commit || !project || destroyed || !options.active.value || !treeReady.value) throw new Error('Search scope unavailable')
    const result = parseCodeTreeSearch(await apiCall<unknown>(client => client.get(
      trainingEndpoints.code.tree(target.id, project, { commit, q: query, page }), { signal }
    ), { silent:true }))
    if (signal.aborted || destroyed || project !== options.projectId.value || target.id !== selectedRepositoryId.value || commit !== selectedCommit.value || branch !== selectedBranch.value || !options.active.value || result.commit !== commit || result.query !== query || result.page !== page) throw new Error('Search scope changed')
    return result
  }

  async function openSearchEntry(entry: CodeTreeEntry): Promise<boolean> {
    const target = repository.value, commit = selectedCommit.value, project = options.projectId.value, branch = selectedBranch.value
    if (!target || !commit || !project || !treeReady.value) return false
    const current = () => !destroyed && options.active.value && project === options.projectId.value && target.id === selectedRepositoryId.value && commit === selectedCommit.value && branch === selectedBranch.value
    const parts = entry.path.split('/')
    for (let index = 1; index < parts.length; index++) {
      const directory = parts.slice(0,index).join('/')
      if (!current() || !hasTreeEntry(directory,'directory')) return false
      await loadSidebarDirectory(directory)
      if (!current() || !Object.hasOwn(treeByPath.value,directory)) return false
    }
    if (!current() || !hasTreeEntry(entry.path,entry.kind)) return false
    if (entry.kind === 'directory') { await openDirectory(entry.path); return current() && treeReady.value && currentPath.value === entry.path }
    await openFile(entry.path)
    return current() && file.value?.path === entry.path
  }

  async function openDirectory(path: string): Promise<void> {
    const target = repository.value
    if (!target || !selectedCommit.value || !treeReady.value) return
    if (path && !hasTreeEntry(path, 'directory')) {
      const parent = currentPath.value.split('/').slice(0, -1).join('/')
      if (path !== parent) return
    }
    await loadTree(target, selectedCommit.value, path)
  }

  async function openFile(path: string): Promise<void> {
    const target = repository.value
    const commit = selectedCommit.value, branch = selectedBranch.value, project = options.projectId.value
    if (!target || !commit || !treeReady.value || !hasTreeEntry(path, 'file')) return
    const parent = path.split('/').slice(0, -1).join('/')
    if (parent !== currentPath.value) {
      // 若父目录与目标文件均未命中 commit 缓存，并行预热文件内容，缩短目录+文件的串行等待。
      const fileCacheKey = cacheScopeKey(project, target.id, commit, path)
      const parentCacheKey = cacheScopeKey(project, target.id, commit, parent)
      const shouldPrefetchFile = !immutableFileCache.has(fileCacheKey) && !immutableTreeCache.has(parentCacheKey)
      const filePrefetch = shouldPrefetchFile
        ? apiCall<unknown>(
            client => client.get(trainingEndpoints.code.file(target.id, project, { commit, path })),
            { silent: true },
          )
            .then((res) => {
              const parsed = parseCodeFileContent(res)
              if (parsed.commit === commit && parsed.path === path && !destroyed && project === options.projectId.value) {
                lruSet(immutableFileCache, fileCacheKey, parsed, MAX_IMMUTABLE_FILE_CACHE)
              }
            })
            .catch(() => undefined)
        : Promise.resolve()
      await Promise.all([loadTree(target, commit, parent), filePrefetch])
    }
    if (!treeReady.value || !options.active.value || selectedBranch.value !== branch || options.projectId.value !== project
      || selectedCommit.value !== commit || target.id !== selectedRepositoryId.value || currentPath.value !== parent
      || !entries.value.some(item => item.path === path && item.kind === 'file')) return
    await loadFile(target, commit, path)
  }

  async function refreshCommittedFile(branch: string, path: string): Promise<void> {
    const target = repository.value
    if (!target || !branch || !path) return
    await loadCommits(target, branch)
    if (!selectedCommit.value || selectedBranch.value !== branch || commitsError.value) return
    const parent = path.split('/').slice(0, -1).join('/')
    if (parent) await loadTree(target, selectedCommit.value, parent)
    await openFile(path)
  }

  async function refreshAddedFiles(branch: string, paths: string[]): Promise<void> {
    const target=repository.value
    if(!target||!branch||!paths.length)return
    await loadBranches(target,branch)
    if(!selectedCommit.value||selectedBranch.value!==branch||commitsError.value)return
    const parent=paths[0].split('/').slice(0,-1).join('/')
    if(parent)await loadTree(target,selectedCommit.value,parent)
    if(paths.length===1)await openFile(paths[0])
  }

  function closeFile(): void {
    fileSerial += 1
    fileAbort?.abort()
    file.value = null
    requestedFilePath.value = ''
    fileError.value = ''
    fileLoading.value = false
  }

  watch([() => options.projectId.value, () => options.active.value], ([project, active], previous) => {
    const previousProject = previous?.[0]
    const previousActive = previous?.[1]
    if (!active) {
      catalogSerial += 1
      catalogAbort?.abort()
      resetBrowsing()
      // 保持 ready，但记录需要重新加载，避免回到 Tab 后停在空浏览区。
      needsReload = ready.value
      return
    }
    if (!previousActive) {
      // 重新激活：只有确实需要才重载，避免无谓请求。
      if (needsReload || !ready.value) {
        needsReload = false
        void load()
      }
      return
    }
    if (project !== previousProject || !ready.value) void load()
  }, { flush: 'sync', immediate: true })

  function dispose(): void {
    destroyed = true
    reset()
  }

  return {
    repositories,
    branches,
    branchesHasMore,
    commits,
    entries,
    treeByPath,
    sidebarLoading,
    sidebarErrors,
    loadSidebarDirectory,
    file,
    readmeEntry,
    readmeContent,
    readmeLoading,
    loading,
    ready,
    errorMessage,
    branchesLoading,
    commitsLoading,
    treeLoading,
    treeReady,
    browsingLoading,
    emptyRepository,
    emptyBranch,
    historicalSelection,
    fileLoading,
    branchesError,
    commitsError,
    treeError,
    fileError,
    selectedRepositoryId,
    selectedBranch,
    selectedCommit,
    currentPath,
    repository,
    provisioningRepository,
    provisioningFailed,
    codePlatformUnavailable,
    selectedCommitRow,
    isLatestCommit,
    breadcrumbs,
    load,
    searchTree,
    openSearchEntry,
    selectRepository,
    selectBranch,
    selectCommit,
    resetToLatestCommit,
    refreshHead,
    retryTree,
    openDirectory,
    openFile,
    closeFile,
    refreshCommittedFile,
    refreshAddedFiles,
    dispose,
  }
}
