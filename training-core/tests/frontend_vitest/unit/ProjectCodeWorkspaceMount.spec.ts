import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'


interface ApiErrorShape { code: string }

function isApiError(value: unknown): value is ApiErrorShape {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
    && typeof (value as ApiErrorShape).code === 'string'
    && Object.keys(value as object).length === 1
}

function apiError(code: string): Error {
  // 与真实 useTrainingApi 的提取路径一致：code 位于 response.data.code。
  const error = new Error(code)
  Object.defineProperty(error, 'response', { value: { data: { code } }, enumerable: true })
  return error
}

const apiCalls: string[] = []
const shownErrors: string[] = []
const apiResults = new Map<string, unknown>()

function matchResult(url: string): unknown {
  for (const [suffix, value] of apiResults) {
    if (url.includes(suffix)) return value
  }
  return null
}

vi.mock('@plugin/composables/useTrainingApi.ts', () => {
  const apiCall = async (
    run: (client: { get: (url: string, options?: unknown) => Promise<unknown> }) => Promise<unknown>,
  ) => {
    const client = {
      get: async (url: string) => {
        apiCalls.push(url)
        const value = await matchResult(url)
        if (value instanceof Error) throw value
        if (isApiError(value)) throw apiError(value.code)
        return value
      },
      post: async (url: string) => {
        apiCalls.push(url)
        const value = await matchResult(url)
        if (value instanceof Error) throw value
        if (isApiError(value)) throw apiError(value.code)
        return value
      },
    }
    return run(client)
  }
  const trainingApiErrorCode = (err: unknown): string | null => {
    const response = (err as { response?: { data?: { code?: unknown } } } | null)?.response
    const code = response?.data?.code
    return typeof code === 'string' ? code : null
  }
  return {
    trainingApiErrorCode,
    useTrainingApi: () => ({
      apiCall,
      httpClient: null,
      showSuccess: () => undefined,
      showError: (message: string) => { shownErrors.push(message) },
      hasPermission: () => true,
    }),
  }
})

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({ t: (key: string, fallback?: string) => fallback ?? key }),
}))

vi.mock('@plugin/composables/useTrainingPermissions.ts', () => ({
  useTrainingPermissions: () => ({ hasPermission: () => true }),
}))

vi.mock('@plugin/composables/useTrainingPluginNavigation.ts', () => ({
  useTrainingPluginNavigation: () => ({
    navigateToPluginPage: async () => true,
    resolvePluginPage: async () => ({ name: 'gitea' }),
  }),
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: async () => undefined }) }))

const Repository = {
  id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
  project_id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
  url: 'https://gitea.test/project/demo.git',
  default_branch: 'main',
  status: 'active',
  credential_ref: '',
  created_at: null,
  updated_at: null,
}

function seedCatalog(): void {
  apiResults.set('/capabilities', { available: true })
  apiResults.set('/code-repositories?', { list: [Repository] })
  apiResults.set('/branches', {
    list: [{ name: 'main' }], page: 1, limit: 50, has_more: false, default_branch: 'main',
  })
  apiResults.set('/commits', {
    list: [{
      sha: 'abcdef1234567890abcdef1234567890abcdef12',
      short_sha: 'abcdef1',
      subject: '初始训练脚本',
      message: '初始训练脚本',
      author_name: 'Alice',
      committed_at: '2026-08-16T09:00:00Z',
    }],
    ref: 'main',
    page: 1,
    limit: 30,
    has_more: false,
  })
  apiResults.set('/tree', {
    commit: 'abcdef1234567890abcdef1234567890abcdef12',
    path: '',
    entries: [
      { name: 'src', path: 'src', kind: 'directory', size_bytes: 0 },
      { name: 'train.py', path: 'train.py', kind: 'file', size_bytes: 128 },
    ],
  })
}

const stubs = {
  VAlert: { template: '<div class="alert"><slot /><slot name="append" /></div>' },
  VBtn: { template: '<button type="button" @click="$emit(\'click\')"><slot /></button>' },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<div><slot /></div>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VChip: { template: '<span class="chip"><slot /></span>' },
  VDialog: { template: '<div v-if="modelValue"><slot /></div>', props: ['modelValue'] },
  VIcon: { template: '<i aria-hidden="true" />' },
  VProgressLinear: { template: '<div class="progress" />' },
  VSelect: {
    props: ['modelValue', 'items'],
    emits: ['update:modelValue'],
    template: '<select class="select"><option v-for="item in (items || [])" :key="item.value ?? item" :value="item.value ?? item">{{ item.title ?? item }}</option></select>',
  },
  VAutocomplete: {
    props: ['modelValue', 'items'],
    emits: ['update:modelValue'],
    template: '<input class="autocomplete" />',
  },
  VTextField: { template: '<input />' },
  VTextarea: { template: '<textarea />' },
  VSpacer: { template: '<span />' },
  VTable: { template: '<table><slot /></table>' },
  VProgressCircular: { template: '<span />' },
  VSkeletonLoader: { template: '<div />' },
}

async function mountWorkspace() {
  const ProjectCodeWorkspace = (await import('@plugin/components/ProjectCodeWorkspace.vue')).default
  return mount(ProjectCodeWorkspace, {
    props: { projectId: Repository.project_id, active: true },
    global: { stubs },
  })
}

describe('项目代码页真实挂载', () => {
  beforeEach(() => {
    apiCalls.length = 0
    shownErrors.length = 0
    apiResults.clear()
  })

  it('首次挂载即加载仓库、分支、提交与文件树', async () => {
    seedCatalog()
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    expect(apiCalls.some(url => url.includes('/code-repositories?'))).toBe(true)
    expect(apiCalls.some(url => url.includes('/branches'))).toBe(true)
    expect(apiCalls.some(url => url.includes('/commits'))).toBe(true)
    expect(apiCalls.some(url => url.includes('/tree'))).toBe(true)
    expect(wrapper.find('.project-code-workspace__path').exists()).toBe(false)
    expect(wrapper.text()).toContain('abcdef1')
    expect(wrapper.text()).toContain('train.py')
    wrapper.unmount()
  }, 60000)

  it('展示已验证的宿主显示名，但未知 Git 作者仍保留原名', async () => {
    seedCatalog()
    const page = apiResults.get('/commits') as { list: Array<Record<string, unknown>> }
    Object.assign(page.list[0], { author_name: 'Admin', author_kind: 'user', author_avatar: '' })
    const linked = await mountWorkspace()
    await flushPromises()
    expect(linked.get('.project-code-workspace__commit-author').text()).toBe('Admin')
    expect(linked.find('.project-code-workspace__commit-avatar').exists()).toBe(false)
    linked.unmount()

    seedCatalog()
    const unknownPage = apiResults.get('/commits') as { list: Array<Record<string, unknown>> }
    unknownPage.list[0].author_name = 'sm-u-2'
    const unknown = await mountWorkspace()
    await flushPromises()
    expect(unknown.get('.project-code-workspace__commit-author').text()).toBe('sm-u-2')
    expect(unknown.find('.project-code-workspace__commit-avatar').exists()).toBe(true)
    unknown.unmount()
  })

  it('切分支时等待真实提交和目录，绝不显示旧历史标签或空目录', async () => {
    seedCatalog()
    const wrapper = await mountWorkspace()
    await flushPromises()
    const old = 'abcdef1234567890abcdef1234567890abcdef12'
    const next = '1'.repeat(40)
    const later = '2'.repeat(40)
    let resolveCommits!: (v: unknown) => void
    let resolveOldTree!: (v: unknown) => void
    apiResults.set('/commits', new Promise(resolve => { resolveCommits = resolve }))
    apiResults.set('/tree', new Promise(resolve => { resolveOldTree = resolve }))
    const header = wrapper.getComponent({ name: 'CodeRepositoryHeader' })
    header.vm.$emit('selectBranch', 'dev')
    await flushPromises()
    expect(wrapper.text()).toContain('training_core.codeWorkspace.state.loading')
    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.state.emptyDirectory')
    expect(wrapper.text()).not.toContain('历史提交')
    expect(wrapper.text()).not.toContain(old.slice(0, 7))
    const commit = (sha: string) => ({ sha, short_sha: sha.slice(0, 7), subject: 'Fixture', message: 'Fixture', author_name: 'Fixture', committed_at: '' })
    resolveCommits({ list: [commit(next), commit(old)], ref: 'dev', page: 1, limit: 30, has_more: false })
    await flushPromises()
    expect(wrapper.text()).toContain('1111111')
    expect(wrapper.text()).not.toContain('历史提交')
    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.state.emptyDirectory')
    apiResults.set('/commits', { list: [commit(later)], ref: 'main', page: 1, limit: 30, has_more: false })
    apiResults.set('/tree', { commit: later, path: '', entries: [{ name: 'new.py', path: 'new.py', kind: 'file', size_bytes: 1 }] })
    header.vm.$emit('selectBranch', 'main')
    await flushPromises()
    expect(wrapper.text()).toContain('new.py')
    resolveOldTree({ commit: next, path: '', entries: [{ name: 'foreign.py', path: 'foreign.py', kind: 'file', size_bytes: 1 }] })
    await flushPromises()
    expect(wrapper.text()).toContain('new.py')
    expect(wrapper.text()).not.toContain('foreign.py')
    expect(wrapper.text()).not.toContain('历史提交')
    wrapper.unmount()
  })

  it('同分支快速前进刷新最新HEAD，同时保留主动历史浏览直到回到最新', async () => {
    seedCatalog()
    const wrapper = await mountWorkspace()
    await flushPromises()
    const old = 'abcdef1234567890abcdef1234567890abcdef12'
    const head = '3'.repeat(40), newer = '4'.repeat(40)
    const commit = (sha: string) => ({ sha, short_sha: sha.slice(0, 7), subject: sha.slice(0, 7), message: 'Fixture', author_name: 'Fixture', committed_at: '' })
    const page = (shas: string[]) => ({ list: shas.map(commit), ref: 'main', page: 1, limit: 30, has_more: false })
    const tree = (sha: string, name: string) => ({ commit: sha, path: '', entries: [{ name, path: name, kind: 'file', size_bytes: 1 }] })
    apiResults.set('/commits', page([head, old]))
    apiResults.set('/tree', tree(head, 'new.py'))
    await (wrapper.vm as unknown as { refresh: () => Promise<void> }).refresh()
    await flushPromises()
    expect(wrapper.text()).toContain('3333333')
    expect(wrapper.text()).toContain('new.py')
    expect(wrapper.text()).not.toContain('历史提交')

    await wrapper.get('.project-code-workspace__history-btn').trigger('click')
    await flushPromises()
    apiResults.set('/tree', tree(old, 'historical.py'))
    const row = wrapper.findAll('.code-commit-list__select').find(x => x.text().includes(old.slice(0, 7)))
    expect(row).toBeTruthy()
    await row!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('历史提交')
    expect(wrapper.text()).toContain('historical.py')

    apiResults.set('/commits', page([newer, head, old]))
    apiResults.set('/tree', tree(newer, 'latest.py'))
    await (wrapper.vm as unknown as { refresh: () => Promise<void> }).refresh()
    await flushPromises()
    expect(wrapper.text()).toContain('historical.py')
    expect(wrapper.text()).toContain('历史提交')
    await wrapper.get('.project-code-workspace__latest-btn').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('latest.py')
    expect(wrapper.text()).not.toContain('历史提交')
    wrapper.unmount()
  })

  it('无实体304或错误响应显示重试而非空目录，真实空数组才显示空目录', async () => {
    seedCatalog()
    apiResults.set('/tree', new Error('304 without entity'))
    const wrapper = await mountWorkspace()
    await flushPromises()
    expect(wrapper.text()).toContain('training_core.codeWorkspace.errors.treeFailed')
    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.state.emptyDirectory')
    apiResults.set('/tree', { commit: 'abcdef1234567890abcdef1234567890abcdef12', path: '', entries: [] })
    const retry = wrapper.findAll('button').find(x => x.text().includes('training_core.codeWorkspace.actions.retry'))
    expect(retry).toBeTruthy()
    await retry!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('training_core.codeWorkspace.state.emptyDirectory')
    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.errors.treeFailed')
    wrapper.unmount()
  })

  it('切分支时旧文件响应不能写入新目录，即使HTTP客户端忽略abort', async () => {
    seedCatalog()
    const wrapper = await mountWorkspace()
    await flushPromises()
    const old = 'abcdef1234567890abcdef1234567890abcdef12'
    const next = '5'.repeat(40)
    let resolveFile!: (v: unknown) => void
    apiResults.set('/file', new Promise(resolve => { resolveFile = resolve }))
    await wrapper.findAll('.code-file-panel__entry-button').find(x => x.text().includes('train.py'))!.trigger('click')
    await flushPromises()
    expect(apiCalls.some(url => url.includes('/file'))).toBe(true)
    apiResults.set('/commits', { list: [{ sha: next, short_sha: next.slice(0, 7), subject: 'New', message: 'New', author_name: 'Fixture', committed_at: '' }], ref: 'dev', page: 1, limit: 30, has_more: false })
    apiResults.set('/tree', { commit: next, path: '', entries: [{ name: 'new.py', path: 'new.py', kind: 'file', size_bytes: 1 }] })
    wrapper.getComponent({name:'CodeRepositoryHeader'}).vm.$emit('selectBranch', 'dev')
    await flushPromises()
    resolveFile({ commit:old, path:'train.py', content:'cHJpbnQoMSk=', encoding:'base64', size_bytes:8 })
    await flushPromises()
    expect(wrapper.text()).toContain('new.py')
    expect(wrapper.find('.code-file-panel__code').exists()).toBe(false)
    wrapper.unmount()
  })

  it('真实无分支仓库显示尚无提交，随后首次外部push刷新出文件', async () => {
    seedCatalog()
    apiResults.set('/branches', { list: [], page: 1, limit: 50, has_more: false, default_branch: 'main' })
    const wrapper = await mountWorkspace()
    await flushPromises()
    expect(wrapper.text()).toContain('该分支尚无可用提交')
    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.state.emptyDirectory')
    seedCatalog()
    await (wrapper.vm as unknown as { refresh: () => Promise<void> }).refresh()
    await flushPromises()
    expect(wrapper.text()).toContain('train.py')
    wrapper.unmount()
  })

  it('渲染仓库头部不会因名称遮蔽而抛错', async () => {
    seedCatalog()
    const errors: unknown[] = []
    const wrapper = await mountWorkspace()
    wrapper.vm.$.appContext.config.errorHandler = error => { errors.push(error) }
    await flushPromises()
    await flushPromises()

    expect(errors).toEqual([])
    expect(wrapper.find('.code-repository-header__repo-name').exists()).toBe(false)
    expect(wrapper.find('.project-code-workspace__path').exists()).toBe(false)
    wrapper.unmount()
  }, 60000)

  it('没有仓库时显示自动开通空态而不是空白', async () => {
    apiResults.set('/capabilities', { available: false })
    apiResults.set('/code-repositories?', { list: [] })
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('training_core.codeWorkspace.empty.autoProvisionTitle')
    // 仓库由系统自动开通，页面不得再出现手动建仓入口
    expect(wrapper.findAll('button').map(button => button.text()))
      .not.toContain('training_core.codeWorkspace.actions.createRepository')
    wrapper.unmount()
  })

  it('仓库接口失败时显示可重试错误态', async () => {
    apiResults.set('/capabilities', { available: true })
    apiResults.set('/code-repositories?', new Error('boom'))
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    expect(wrapper.text()).toContain('training_core.codeWorkspace.errors.loadFailed')
    wrapper.unmount()
  })

  it('切走再切回 Tab 后重新加载浏览数据', async () => {
    seedCatalog()
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()
    const before = apiCalls.filter(url => url.includes('/branches')).length
    expect(before).toBeGreaterThan(0)

    await wrapper.setProps({ active: false })
    await flushPromises()
    await wrapper.setProps({ active: true })
    await flushPromises()
    await flushPromises()

    expect(apiCalls.filter(url => url.includes('/branches')).length).toBeGreaterThan(before)
    wrapper.unmount()
  })


  it('代码页不提供手动发布或代码包上传', async () => {
    seedCatalog()
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.actions.publishVersion')
    expect(wrapper.find('input[type="file"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('仓库创建中时显示创建中而不是空态', async () => {
    apiResults.set('/capabilities', { available: true })
    apiResults.set('/code-repositories?', { list: [{ ...Repository, status: 'provisioning' }] })
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('training_core.codeWorkspace.status.provisioning')
    expect(text).not.toContain('training_core.codeWorkspace.empty.autoProvisionTitle')
    wrapper.unmount()
  })

  it('管理员可在失败页直接重试唯一的开通记录', async () => {
    const operation = {
      id: 'dddddddd-dddd-dddd-dddd-dddddddddddd', project_id: Repository.project_id,
      repository_id: Repository.id, name: 'example', state: 'failed', error_code: 'provisioning_failed',
      version: 3, attempts: 1, updated_at: '2026-12-12T00:00:00Z',
    }
    apiResults.set('/code-repositories?', { list: [], provisioning_failed: true })
    apiResults.set('/retry', { ...operation, state: 'queued', error_code: '', version: 4 })
    apiResults.set('/code-repository-operations', {
      project_id: Repository.project_id, page: 1, page_size: 20, total: 1, list: [operation],
    })
    const wrapper = await mountWorkspace()
    await flushPromises()
    const retry = wrapper.findAll('button').find(button => button.text() === 'training_core.common.actions.retry')
    expect(retry).toBeDefined()
    await retry!.trigger('click')
    await flushPromises()
    expect(apiCalls.filter(url => url.endsWith('/' + operation.id + '/retry'))).toHaveLength(1)
    expect(wrapper.emitted('changed')).toEqual([[Repository.project_id]])
    wrapper.unmount()
  })

  it('自动开通缺少实时事件时，窗口重新聚焦也会从等待态加载文件', async () => {
    apiResults.set('/capabilities', { available: true })
    apiResults.set('/code-repositories?', { list: [] })
    const wrapper = await mountWorkspace()
    await flushPromises()
    expect(wrapper.text()).toContain('training_core.codeWorkspace.empty.autoProvisionTitle')
    seedCatalog()
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.empty.autoProvisionTitle')
    expect(wrapper.text()).toContain('train.py')
    wrapper.unmount()
  })

  it('没有仓库记录时仍显示开通失败状态', async () => {
    apiResults.set('/capabilities', { available: true })
    apiResults.set('/code-repositories?', { list: [], provisioning_failed: true })
    const wrapper = await mountWorkspace()
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain('training_core.codeWorkspace.operations.errors.provisioning_failed')
    expect(wrapper.text()).not.toContain('training_core.codeWorkspace.empty.autoProvisionTitle')
    wrapper.unmount()
  })

  it('空态下管理员始终能看到创建记录入口（覆盖 provision 之前失败）', async () => {
    apiResults.set('/capabilities', { available: true })
    apiResults.set('/code-repositories?', { list: [] })
    // 模拟存在失败创建记录（没有 CodeRepository 行）
    apiResults.set('/code-repository-operations', {
      project_id: Repository.project_id,
      page: 1,
      page_size: 20,
      total: 1,
      list: [{
        id: 'dddddddd-dddd-dddd-dddd-dddddddddddd',
        project_id: Repository.project_id,
        repository_id: 'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee',
        name: 'failed-repo',
        state: 'failed',
        error_code: 'provider_unavailable',
        version: 1,
      }],
    })
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    const buttons = wrapper.findAll('button').map(button => button.text())
    expect(buttons.some(label => label.includes('training_core.codeWorkspace.actions.viewOperations'))).toBe(true)
    wrapper.unmount()
  })

  it('建仓是系统行为，前端不提供手动创建入口', async () => {
    apiResults.set('/capabilities', { available: true })
    apiResults.set('/code-repositories?', { list: [] })
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    const setupState = (wrapper.vm as unknown as {
      $?: { setupState: Record<string, unknown> }
    }).$?.setupState ?? {}
    const actions = setupState.actions as Record<string, unknown>
    expect(actions.createRepository).toBeUndefined()

    // 页面任何按钮都不应触发 /managed-code-repositories POST
    for (const button of wrapper.findAll('button')) await button.trigger('click')
    await flushPromises()
    expect(apiCalls.some(url => url.endsWith('/managed-code-repositories'))).toBe(false)
    wrapper.unmount()
  })


  it('创建记录重试复位按操作 id 判定，不受列表刷新序列号影响', async () => {
    const { readFileSync } = await import('node:fs')
    const { resolve } = await import('node:path')
    const { cwd } = await import('node:process')
    const source = readFileSync(
      resolve(cwd(), '../src/plugins/training/training-core/frontend/components/code/CodeRepositoryOperationsDialog.vue'),
      'utf8',
    )
    // 这是第五轮审查抓到的 P1：retry 的复位若依赖 serial，会被 load() 内部推进导致永不复位。
    expect(source).toContain("if (retrying.value === operation.id) retrying.value = ''")
    expect(source).not.toMatch(/if \(current\(\)\) retrying\.value = ''/)
  })

  it('自动开通进行中显示创建中而不是空态或原仓库态', async () => {
    apiResults.set('/capabilities', { available: true })
    // 系统自动开通：项目创建后由后台写入 provisioning 行，前端只读
    apiResults.set('/code-repositories?', { list: [{ ...Repository, status: 'provisioning' }] })
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('training_core.codeWorkspace.status.provisioning')
    expect(text).not.toContain('training_core.codeWorkspace.empty.autoProvisionTitle')
    expect(apiCalls.some(url => url.includes('/branches'))).toBe(false)
    wrapper.unmount()
  })

  it('进入子目录会请求对应路径的树', async () => {
    seedCatalog()
    const wrapper = await mountWorkspace()
    await flushPromises()
    await flushPromises()

    apiResults.set('/tree', {
      commit: 'abcdef1234567890abcdef1234567890abcdef12',
      path: 'src',
      entries: [{ name: 'main.py', path: 'src/main.py', kind: 'file', size_bytes: 64 }],
    })
    const directoryButton = wrapper.findAll('button').find(button => button.text().includes('src'))
    expect(directoryButton).toBeTruthy()
    await directoryButton!.trigger('click')
    await flushPromises()

    expect(apiCalls.some(url => url.includes('/tree') && url.includes('path=src'))).toBe(true)
    wrapper.unmount()
  })
})
