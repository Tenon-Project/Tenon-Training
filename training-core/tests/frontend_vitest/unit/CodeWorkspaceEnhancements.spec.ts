import { flushPromises, mount } from '@vue/test-utils'
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  decodeBase64Bytes,
  decodeUtf8Text,
  detectCodeLanguage,
  findCodeReadmeEntry,
  presentCodeEntry,
  tokenizeCodeLines,
} from '@plugin/utils/codeSyntaxHighlight.ts'

const apiCalls: string[] = []
const shownSuccess: string[] = []
const apiResults = new Map<string, unknown>()
let pendingReadmeResolve: ((value: unknown) => void) | null = null
let interceptReadme = false

function matchResult(url: string): unknown {
  for (const [suffix, value] of apiResults) {
    if (url.includes(suffix)) return value
  }
  return null
}

vi.mock('@plugin/composables/useTrainingApi.ts', () => ({
  trainingApiErrorCode: () => null,
  useTrainingApi: () => ({
    apiCall: async (
      run: (client: { get: (url: string, options?: unknown) => Promise<unknown> }) => Promise<unknown>,
    ) => run({
      get: async (url: string) => {
        apiCalls.push(url)
        if (interceptReadme && url.includes('path=README.md')) {
          return await new Promise(resolve => {
            pendingReadmeResolve = resolve
          })
        }
        const value = matchResult(url)
        if (value instanceof Error) throw value
        return value
      },
    }),
    httpClient: null,
    showSuccess: (msg: string) => { shownSuccess.push(msg) },
    showError: () => undefined,
    hasPermission: () => true,
  }),
}))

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
  url: 'https://gitea.test/project/yolo-e2e.git',
  default_branch: 'main',
  status: 'active',
  credential_ref: '',
  created_at: null,
  updated_at: null,
}

const HEAD_SHA = '1111111111111111111111111111111111111111'
const PREV_SHA = '2222222222222222222222222222222222222222'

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
  VProgressCircular: { template: '<span class="spinner" />' },
  VSelect: {
    props: ['modelValue', 'items'],
    emits: ['update:modelValue'],
    template: '<select class="select"><option v-for="item in (items || [])" :key="item.value ?? item" :value="item.value ?? item">{{ item.title ?? item }}</option></select>',
  },
  VTextField: {
    props: ['modelValue', 'placeholder'],
    emits: ['update:modelValue'],
    template: '<div class="v-text-field-stub"><input :value="modelValue" :placeholder="placeholder" @input="$emit(\'update:modelValue\', $event.target.value)" /></div>',
  },
}

function encodeUtf8Base64(text: string): string {
  const bytes = new TextEncoder().encode(text)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

function seedRepositoryWithReadme(): void {
  apiResults.set('/capabilities', { available: true })
  apiResults.set('/code-repositories?', { list: [Repository] })
  apiResults.set('/branches', {
    list: [{ name: 'main' }], page: 1, limit: 50, has_more: false, default_branch: 'main',
  })
  apiResults.set('/commits', {
    list: [
      {
        sha: HEAD_SHA,
        short_sha: '1111111',
        subject: '上传文件至「/」',
        message: '上传文件至「/」\n\n包含训练入口脚本与说明文档',
        author_name: 'e2e-admin',
        committed_at: '2026-11-22T11:28:00Z',
      },
      {
        sha: PREV_SHA,
        short_sha: '2222222',
        subject: '初始化仓库',
        message: '初始化仓库',
        author_name: 'e2e-admin',
        committed_at: '2026-11-22T08:00:00Z',
      },
    ],
    ref: 'main',
    page: 1,
    limit: 30,
    has_more: false,
  })
  apiResults.set('/tree', {
    commit: HEAD_SHA,
    path: '',
    entries: [
      { name: 'README.md', path: 'README.md', kind: 'file', size_bytes: 28 },
      { name: 'train.py', path: 'train.py', kind: 'file', size_bytes: 120 },
    ],
  })
  apiResults.set('path=README.md', {
    commit: HEAD_SHA,
    path: 'README.md',
    size_bytes: 28,
    encoding: 'base64',
    content: encodeUtf8Base64('# yolo-e2e\n\nYOLO CPU E2E 验收'),
  })
  apiResults.set('path=train.py', {
    commit: HEAD_SHA,
    path: 'train.py',
    size_bytes: 120,
    encoding: 'base64',
    content: encodeUtf8Base64('import torch\n\ndef main():\n    # train\n    return 0\n'),
  })
}

describe('codeSyntaxHighlight utilities', () => {
  it('picks README.md over lower priority readmes and ignores directories', () => {
    const picked = findCodeReadmeEntry([
      { name: 'README.md', path: 'README.md', kind: 'directory', size_bytes: 0 },
      { name: 'readme.txt', path: 'readme.txt', kind: 'file', size_bytes: 10 },
      { name: 'README.md', path: 'README.md', kind: 'file', size_bytes: 24 },
    ])
    expect(picked).toEqual({ name: 'README.md', path: 'README.md', kind: 'file', size_bytes: 24 })
  })

  it('presents semantic tones and format labels across common repository files', () => {
    expect(presentCodeEntry({ name: 'src', path: 'src', kind: 'directory', size_bytes: 0 })).toMatchObject({
      icon: 'mdi-folder',
      tone: 'dir',
      isFolder: true,
    })
    expect(presentCodeEntry({ name: 'train.py', path: 'train.py', kind: 'file', size_bytes: 128 })).toMatchObject({
      icon: 'mdi-language-python',
      tone: 'python',
      formatLabel: 'Python',
    })
    expect(presentCodeEntry({ name: 'Dockerfile', path: 'Dockerfile', kind: 'file', size_bytes: 64 })).toMatchObject({
      icon: 'mdi-docker',
      tone: 'docker',
      formatLabel: 'Docker',
    })
  })

  it('preserves exact line text across tokenized languages and safely guards oversized lines', () => {
    const samples: Array<[string, string[]]> = [
      ['train.py', ['@dataclass', 'def run(epochs: int = 10):', '    msg = "ok" # done']],
      ['config.yaml', ['model: yolo11n', 'epochs: 20', 'enabled: true # comment']],
      ['meta.json', ['{"lr": 0.001, "ok": true}']],
      ['run.sh', ['#!/usr/bin/env bash', 'if [ -f "train.py" ]; then python3 train.py; fi']],
      ['README.md', ['# Title', '> quote', '```python']],
    ]
    for (const [filename, lines] of samples) {
      const lang = detectCodeLanguage(filename)
      const tokenized = tokenizeCodeLines(lines, lang)
      expect(tokenized.map(row => row.map(tok => tok.text).join(''))).toEqual(lines)
      expect(tokenized.flat().some(tok => tok.kind !== 'plain')).toBe(true)
    }

    const hugeLine = 'x'.repeat(1500)
    expect(tokenizeCodeLines([hugeLine], 'python')).toEqual([[{ text: hugeLine, kind: 'plain' }]])
  })

  it('rejects binary NUL bytes in decodeUtf8Text', () => {
    const nulBytes = new Uint8Array([65, 0, 66])
    expect(decodeUtf8Text(nulBytes)).toBeNull()
    expect(decodeUtf8Text(decodeBase64Bytes(encodeUtf8Base64('hello')))).toBe('hello')
  })
})

describe('ProjectCodeWorkspace UI enhancements', () => {
  // 组件树较大，并行全量运行时会短暂抢不到 CPU；放宽超时只吸收负载抖动。
  beforeAll(() => vi.setConfig({ testTimeout: 15_000 }))

  beforeEach(() => {
    apiCalls.length = 0
    shownSuccess.length = 0
    apiResults.clear()
    pendingReadmeResolve = null
    interceptReadme = false
  })

  it('automatically loads and renders README.md below the directory table and lets users inspect raw/rendered files', async () => {
    seedRepositoryWithReadme()
    const ProjectCodeWorkspace = (await import('@plugin/components/ProjectCodeWorkspace.vue')).default
    const wrapper = mount(ProjectCodeWorkspace, {
      props: { projectId: Repository.project_id, active: true },
      global: { stubs },
    })
    await flushPromises()
    await flushPromises()

    expect(wrapper.find('.project-code-workspace__readme').exists()).toBe(true)
    expect(wrapper.text()).toContain('YOLO CPU E2E 验收')
    expect(wrapper.find('.code-file-panel__table-head').exists()).toBe(true)
    expect(wrapper.find('.project-code-workspace__layout--file').exists()).toBe(false)
    expect(wrapper.find('.repo-tree').exists()).toBe(false)
    expect(wrapper.text()).toContain('Python')
    expect(wrapper.text()).toContain('Markdown')

    const searchButton = wrapper.findAll('button').find(button => button.text() === '转到文件')
    expect(searchButton).toBeTruthy()
    await searchButton!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.repo-tree--search').exists()).toBe(true)
    expect(wrapper.findAll('.repo-tree__row')).toHaveLength(0)
    await wrapper.get('button[aria-label="关闭"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('.repo-tree').exists()).toBe(false)

    // 点击 Python 文件进入语法高亮预览并可切换到目录侧栏
    const trainBtn = wrapper.findAll('.code-file-panel__entry-button').find(btn => btn.text().includes('train.py'))
    expect(trainBtn).toBeTruthy()
    await trainBtn!.trigger('click')
    await flushPromises()

    expect(wrapper.find('.code-file-panel__code').exists()).toBe(true)
    expect(wrapper.find('.code-hl--keyword').text()).toBe('import')
    expect(wrapper.find('.code-file-panel__rail').exists()).toBe(false)
    expect(wrapper.find('.repo-tree').exists()).toBe(true)
    expect(wrapper.find('.project-code-workspace__layout--file').exists()).toBe(true)
    const active = wrapper.get('.repo-tree__row--active')
    expect(active.text()).toContain('train.py')
    expect(active.attributes('aria-current')).toBe('location')
    const railToggle = wrapper.get('.repo-tree__toggle')
    await railToggle.trigger('click')
    expect(railToggle.attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('.repo-tree__body--open').exists()).toBe(true)

    wrapper.unmount()
  }, 30000)

  it('shows historical commit banner controls when browsing an older commit and restores HEAD', async () => {
    seedRepositoryWithReadme()
    const ProjectCodeWorkspace = (await import('@plugin/components/ProjectCodeWorkspace.vue')).default
    const wrapper = mount(ProjectCodeWorkspace, {
      props: { projectId: Repository.project_id, active: true },
      global: { stubs },
    })
    await flushPromises()
    await flushPromises()

    // 展开提交详情 body
    const expandBtn = wrapper.find('.project-code-workspace__commit-more')
    expect(expandBtn.exists()).toBe(true)
    await expandBtn.trigger('click')
    expect(wrapper.find('.project-code-workspace__commit-body').text()).toContain('包含训练入口脚本与说明文档')

    // 打开提交历史并选择历史提交
    await wrapper.get('.project-code-workspace__history-btn').trigger('click')
    await flushPromises()
    const commitButtons = wrapper.findAll('.code-commit-list__select')
    expect(commitButtons).toHaveLength(2)
    apiResults.set('/tree', { commit: PREV_SHA, path: '', entries: [{ name: 'README.md', path: 'README.md', kind: 'file', size_bytes: 28 }] })
    await commitButtons[1]!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('历史提交')
    const backLatestBtn = wrapper.get('.project-code-workspace__latest-btn')
    apiResults.set('/tree', { commit: HEAD_SHA, path: '', entries: [{ name: 'README.md', path: 'README.md', kind: 'file', size_bytes: 28 }, { name: 'train.py', path: 'train.py', kind: 'file', size_bytes: 120 }] })
    await backLatestBtn.trigger('click')
    await flushPromises()

    expect(wrapper.text()).not.toContain('历史提交')
    expect(wrapper.get('.project-code-workspace__commit-sha').text()).toBe('1111111')
    wrapper.unmount()
  }, 30000)

  it('supports Markdown preview/raw toggle and directory filtering when 5+ entries exist', async () => {
    seedRepositoryWithReadme()
    apiResults.set('/tree', {
      commit: HEAD_SHA,
      path: '',
      entries: [
        { name: 'README.md', path: 'README.md', kind: 'file', size_bytes: 28 },
        { name: 'train.py', path: 'train.py', kind: 'file', size_bytes: 120 },
        { name: 'eval.py', path: 'eval.py', kind: 'file', size_bytes: 80 },
        { name: 'config.yaml', path: 'config.yaml', kind: 'file', size_bytes: 40 },
        { name: 'Dockerfile', path: 'Dockerfile', kind: 'file', size_bytes: 60 },
      ],
    })
    const ProjectCodeWorkspace = (await import('@plugin/components/ProjectCodeWorkspace.vue')).default
    const wrapper = mount(ProjectCodeWorkspace, {
      props: { projectId: Repository.project_id, active: true },
      global: { stubs },
    })
    await flushPromises()
    await flushPromises()

    // 目录过滤（>= 5 个条目时显示筛选框）
    const filterInput = wrapper.find('.code-file-panel__search input')
    expect(filterInput.exists()).toBe(true)
    await filterInput.setValue('config')
    expect(wrapper.findAll('.code-file-panel__entry-button')).toHaveLength(1)
    expect(wrapper.find('.code-file-panel__entry-button').text()).toContain('config.yaml')

    await filterInput.setValue('nonexistent-file')
    expect(wrapper.text()).toContain('当前目录没有匹配的文件')
    const clearFilterBtn = wrapper.findAll('button').find(btn => btn.text().includes('清除筛选'))
    await clearFilterBtn!.trigger('click')
    expect(wrapper.findAll('.code-file-panel__entry-button')).toHaveLength(5)

    // 通过 README 卡片「查看源文件」打开 Markdown 文件并切换 预览 / 源码
    const openReadmeBtn = wrapper.get('.project-code-workspace__readme-open')
    await openReadmeBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('.code-file-panel__markdown').exists()).toBe(true)
    const rawBtn = wrapper.findAll('.code-file-panel__mode-btn').find(btn => btn.text() === '源码')
    expect(rawBtn).toBeTruthy()
    await rawBtn!.trigger('click')
    expect(wrapper.find('.code-file-panel__code').exists()).toBe(true)

    wrapper.unmount()
  }, 30000)

  it('discards stale README response when switching directory before it resolves', async () => {
    seedRepositoryWithReadme()
    apiResults.set('/tree', {
      commit: HEAD_SHA,
      path: '',
      entries: [
        { name: 'src', path: 'src', kind: 'directory', size_bytes: 0 },
        { name: 'README.md', path: 'README.md', kind: 'file', size_bytes: 28 },
      ],
    })

    interceptReadme = true
    const ProjectCodeWorkspace = (await import('@plugin/components/ProjectCodeWorkspace.vue')).default
    const wrapper = mount(ProjectCodeWorkspace, {
      props: { projectId: Repository.project_id, active: true },
      global: { stubs },
    })
    await flushPromises()
    await flushPromises()
    expect(pendingReadmeResolve).toBeTruthy()

    // 切换到没有 README 的 src 子目录
    apiResults.set('/tree', {
      commit: HEAD_SHA,
      path: 'src',
      entries: [{ name: 'model.py', path: 'src/model.py', kind: 'file', size_bytes: 50 }],
    })
    const srcBtn = wrapper.findAll('.code-file-panel__entry-button').find(btn => btn.text().includes('src'))
    await srcBtn!.trigger('click')
    await flushPromises()

    // 此时迟到的根目录 README 返回不得渲染在 src 目录下
    pendingReadmeResolve?.({
      commit: HEAD_SHA,
      path: 'README.md',
      size_bytes: 28,
      encoding: 'base64',
      content: encodeUtf8Base64('# stale readme'),
    })
    await flushPromises()

    expect(wrapper.find('.project-code-workspace__readme').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('stale readme')
    wrapper.unmount()
  }, 30000)
})
