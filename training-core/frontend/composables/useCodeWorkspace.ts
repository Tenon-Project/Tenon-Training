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
    () => commits.value.find(item => item.sha === selectedCommit.value) || null,
  )
  const isLatestCommit = computed(
    () => Boolean(commits.value.length && selectedCommit.value === commits.value[0]?.sha),
  )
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
    selectedBranch.value = ''
    selectedCommit.value = ''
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
        client => client.get(trainingEndpoints.code.repositories(project), { signal: controller.signal }),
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
    if (!project || destroyed) return
    const request = ++branchSerial
    const controller = new AbortController()
    branchAbort = controller
    const current = () => !destroyed && request === branchSerial
      && project === options.projectId.value && selectedRepositoryId.value === target.id
    branchesLoading.value = true
    branchesError.value = ''
    try {
      const response = await apiCall<unknown>(
        client => client.get(
          trainingEndpoints.code.branches(target.id, project, { limit: 50 }),
          { signal: controller.signal },
        ),
        { silent: true },
      )
      if (!current()) return
      const parsed = parseCodeBranchList(response)
      branches.value = parsed.list
      branchesHasMore.value=parsed.has_more
      const preferred = parsed.list.find(item => item.name === preferredBranch)
        || parsed.list.find(item => item.name === target.default_branch)
        || parsed.list.find(item => item.name === parsed.default_branch)
        || parsed.list[0]
      if (preferredBranch) {
        await loadCommits(target, preferredBranch)
        if (current() && selectedCommit.value && !branches.value.some(item=>item.name===preferredBranch)) {
          branches.value = [...branches.value,{name:preferredBranch}]
        }
      } else if (preferred) await loadCommits(target, preferred.name)
    } catch {
      if (current()) branchesError.value = t('training_core.codeWorkspace.errors.branchesFailed')
    } finally {
      if (current()) branchesLoading.value = false
    }
  }

  async function loadCommits(target: CodeRepository, branch: string): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed) return
    commitAbort?.abort()
    treeSerial += 1
    fileSerial += 1
    treeAbort?.abort()
    fileAbort?.abort()
    resetReadme()
    const request = ++commitSerial
    const controller = new AbortController()
    commitAbort = controller
    const current = () => !destroyed && request === commitSerial
      && project === options.projectId.value
      && selectedRepositoryId.value === target.id
    resetSidebar()
    selectedBranch.value = branch
    selectedCommit.value = ''
    entries.value = []
    file.value = null
    currentPath.value = ''
    commitAbort = controller
    commitsLoading.value = true
    commitsError.value = ''
    try {
      const response = await apiCall<unknown>(
        client => client.get(
          trainingEndpoints.code.commits(target.id, project, { ref: branch, limit: 30 }),
          { signal: controller.signal },
        ),
        { silent: true },
      )
      if (!current()) return
      const parsed = parseCodeCommitList(response)
      commits.value = parsed.list
      const head = parsed.list[0]
      if (head) await loadTree(target, head.sha, '')
    } catch {
      if (current()) commitsError.value = t('training_core.codeWorkspace.errors.commitsFailed')
    } finally {
      if (current()) commitsLoading.value = false
    }
  }

  async function loadReadme(target: CodeRepository, commit: string, path: string): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed || !path) return
    readmeAbort?.abort()
    const request = ++readmeSerial
    const controller = new AbortController()
    readmeAbort = controller
    const current = () => !destroyed && request === readmeSerial
      && project === options.projectId.value
      && selectedRepositoryId.value === target.id
      && selectedCommit.value === commit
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
      if (!current()) return
      const parsed = parseCodeFileContent(response)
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
    if (!project || destroyed) return
    fileAbort?.abort()
    resetReadme()
    const request = ++treeSerial
    const controller = new AbortController()
    treeAbort = controller
    const current = () => !destroyed && request === treeSerial
      && project === options.projectId.value
      && selectedRepositoryId.value === target.id
    treeLoading.value = true
    treeError.value = ''
    try {
      const response = await apiCall<unknown>(
        client => client.get(
          trainingEndpoints.code.tree(target.id, project, { commit, path }),
          { signal: controller.signal },
        ),
        { silent: true },
      )
      if (!current()) return
      const parsed = parseCodeTreeList(response)
      if (parsed.commit !== commit || parsed.path !== path) throw new Error('Tree scope invalid')
      cacheTree(commit, path, parsed.entries)
      entries.value = parsed.entries
      selectedCommit.value = commit
      currentPath.value = path
      file.value = null
      const readme = findCodeReadmeEntry(parsed.entries)
      if (readme && readme.size_bytes <= 512 * 1024) {
        void loadReadme(target, commit, readme.path)
      }
    } catch {
      if (current()) treeError.value = t('training_core.codeWorkspace.errors.treeFailed')
    } finally {
      if (current()) treeLoading.value = false
    }
  }

  async function loadFile(target: CodeRepository, commit: string, path: string): Promise<void> {
    const project = options.projectId.value
    if (!project || destroyed || !path) return
    const request = ++fileSerial
    const controller = new AbortController()
    fileAbort = controller
    const current = () => !destroyed && request === fileSerial
      && project === options.projectId.value
      && selectedRepositoryId.value === target.id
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
      if (!current()) return
      const parsed = parseCodeFileContent(response)
      if (parsed.commit !== commit || parsed.path !== path) throw new Error('File scope invalid')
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
    if (!target || !sha || !commits.value.some(item => item.sha === sha)) return
    currentPath.value = ''
    await loadTree(target, sha, '')
  }

  async function resetToLatestCommit(): Promise<void> {
    const head = commits.value[0]
    if (head) await selectCommit(head.sha)
  }

  function hasTreeEntry(path: string, kind: 'directory' | 'file'): boolean {
    return Object.values(treeByPath.value).some(rows => rows.some(row => row.path === path && row.kind === kind))
  }

  async function loadSidebarDirectory(path: string): Promise<void> {
    const target = repository.value
    const commit = selectedCommit.value
    const project = options.projectId.value
    if (!target || !commit || !project || destroyed || !options.active.value || treeCacheCommit !== commit
      || (path && !hasTreeEntry(path, 'directory')) || Object.hasOwn(treeByPath.value, path) || sidebarRequests.has(path)) return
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
      if (!current()) return
      const parsed = parseCodeTreeList(response)
      if (parsed.commit !== commit || parsed.path !== path) throw new Error('Tree scope invalid')
      cacheTree(commit, path, parsed.entries)
    } catch {
      if (current()) sidebarErrors.value = [...sidebarErrors.value, path]
    } finally {
      if (sidebarRequests.get(path) === controller) sidebarRequests.delete(path)
      if (current()) sidebarLoading.value = sidebarLoading.value.filter(item => item !== path)
    }
  }

  async function searchTree(query: string, page: number, signal: AbortSignal) {
    const target = repository.value, commit = selectedCommit.value, project = options.projectId.value
    if (!target || !commit || !project || destroyed || !options.active.value) throw new Error('Search scope unavailable')
    const result = parseCodeTreeSearch(await apiCall<unknown>(client => client.get(
      trainingEndpoints.code.tree(target.id, project, { commit, q: query, page }), { signal }
    ), { silent:true }))
    if (signal.aborted || destroyed || project !== options.projectId.value || target.id !== selectedRepositoryId.value || commit !== selectedCommit.value || result.commit !== commit || result.query !== query || result.page !== page) throw new Error('Search scope changed')
    return result
  }

  async function openSearchEntry(entry: CodeTreeEntry): Promise<boolean> {
    const target = repository.value, commit = selectedCommit.value, project = options.projectId.value
    if (!target || !commit || !project) return false
    const current = () => !destroyed && options.active.value && project === options.projectId.value && target.id === selectedRepositoryId.value && commit === selectedCommit.value
    const parts = entry.path.split('/')
    for (let index = 1; index < parts.length; index++) {
      const directory = parts.slice(0,index).join('/')
      if (!current() || !hasTreeEntry(directory,'directory')) return false
      await loadSidebarDirectory(directory)
      if (!current() || !Object.hasOwn(treeByPath.value,directory)) return false
    }
    if (!current() || !hasTreeEntry(entry.path,entry.kind)) return false
    if (entry.kind === 'directory') { await openDirectory(entry.path); return current() && currentPath.value === entry.path }
    await openFile(entry.path)
    return current() && file.value?.path === entry.path
  }

  async function openDirectory(path: string): Promise<void> {
    const target = repository.value
    if (!target || !selectedCommit.value) return
    if (path && !hasTreeEntry(path, 'directory')) {
      const parent = currentPath.value.split('/').slice(0, -1).join('/')
      if (path !== parent) return
    }
    await loadTree(target, selectedCommit.value, path)
  }

  async function openFile(path: string): Promise<void> {
    const target = repository.value
    const commit = selectedCommit.value
    if (!target || !commit || !hasTreeEntry(path, 'file')) return
    const parent = path.split('/').slice(0, -1).join('/')
    if (parent !== currentPath.value) await loadTree(target, commit, parent)
    if (selectedCommit.value !== commit || target.id !== selectedRepositoryId.value || currentPath.value !== parent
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
    openDirectory,
    openFile,
    closeFile,
    refreshCommittedFile,
    refreshAddedFiles,
    dispose,
  }
}
