import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import TrainingEnvPresetList from '@plugin/TrainingEnvPresetList.vue'

const EnvPresetVersionsStub = defineComponent({
  props: {
    preset: { type: Object, default: null },
    canWrite: Boolean,
    canDelete: Boolean,
    refreshKey: Number,
    referencedJobCount: { type: Number, default: 0 },
  },
  emits: ['newVersion', 'changed'],
  setup(props, { emit }) {
    return () => h('aside', {
      'data-test': 'env-preset-detail',
      'data-refresh-key': String(props.refreshKey),
      'data-referenced-count': String(props.referencedJobCount),
    }, [
      h('strong', props.preset?.name || '未选择'),
      props.canWrite
        ? h('button', { type: 'button', onClick: () => props.preset && emit('newVersion', props.preset) }, '新版本')
        : null,
      props.canDelete ? h('span', { 'data-test': 'can-delete' }, '可删除') : null,
    ])
  },
})

const stubs = {
  EnvPresetEditDialog: defineComponent({
    props: ['modelValue', 'mode', 'preset', 'initialSpec', 'projectId'],
    emits: ['saved'],
    setup(props, { emit }) {
      return () => h('div', {
        'data-test': 'env-preset-dialog',
        'data-mode': String(props.mode ?? ''),
        'data-initial-spec': JSON.stringify(props.initialSpec ?? null),
        'data-preset-kind': String(props.preset?.kind ?? ''),
      }, [
        h('button', {
          type: 'button',
          'data-test': 'env-preset-dialog-saved',
          onClick: () => emit('saved', { id: 'version-2' }),
        }, 'saved'),
      ])
    },
  }),
  EnvPresetVersions: EnvPresetVersionsStub,
  VAlert: { template: '<aside><slot /></aside>' },
  VBtn: {
    inheritAttrs: false,
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button type="button" v-bind="$attrs" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VBtnToggle: { props: ['modelValue'], emits: ['update:modelValue'], template: '<div><slot /></div>' },
  VCheckboxBtn: { props: ['modelValue', 'indeterminate', 'disabled'], emits: ['update:modelValue'], template: '<input type="checkbox" :checked="modelValue" :disabled="disabled" @change="$emit(\'update:modelValue\', $event.target.checked)" />' },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<div><slot /></div>' },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VChip: { template: '<span><slot /></span>' },
  VCol: { template: '<div><slot /></div>' },
  VContainer: { template: '<main><slot /></main>' },
  VIcon: { template: '<i><slot /></i>' },
  VList: { template: '<ul><slot /></ul>' },
  VListItem: {
    props: ['disabled', 'title'],
    emits: ['click'],
    template: '<li><button type="button" :disabled="disabled" @click="$emit(\'click\')">{{ title }}</button></li>',
  },
  VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
  VNavigationDrawer: {
    props: ['modelValue', 'scrim'],
    emits: ['update:modelValue'],
    template: '<aside v-if="modelValue" :data-scrim="String(scrim)"><slot /></aside>',
  },
  VBottomSheet: {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<aside v-if="modelValue" data-test="detail-sheet"><slot /></aside>',
  },
  VPagination: {
    props: ['modelValue', 'length', 'disabled'],
    emits: ['update:modelValue'],
    template: '<button type="button" :disabled="disabled" @click="$emit(\'update:modelValue\', Number(modelValue) + 1)">next</button>',
  },
  VProgressLinear: { template: '<div />' },
  VRow: { template: '<div><slot /></div>' },
  VSelect: {
    inheritAttrs: false,
    props: ['modelValue', 'items', 'itemTitle', 'itemValue', 'disabled'],
    emits: ['update:modelValue'],
    template: '<select v-bind="$attrs" :value="modelValue" :disabled="disabled" @change="$emit(\'update:modelValue\', $event.target.value)"><option v-for="item in items" :key="item[itemValue]" :value="item[itemValue]">{{ item[itemTitle] }}</option></select>',
  },
  VSpacer: { template: '<span />' },
  VTable: { template: '<table><slot /></table>' },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled'],
    emits: ['update:modelValue', 'keyup', 'click:clear'],
    template: '<input v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" @keyup="$emit(\'keyup\', $event)" />',
  },
}

interface RequestResult {
  url: string
}

function responseFor(url: string, framework = 'PyTorch') {
  const response: RequestResult = { url }
  if (url.endsWith('/projects/project-1')) {
    return Promise.resolve({
      status: 1,
      data: { name: '视觉验收项目', response },
    })
  }
  return Promise.resolve({
    status: 1,
    data: {
      list: [
        {
          id: 'preset-1', project_id: 'project-1', name: 'PyTorch CUDA', archived: false,
          status: 'building',
          created_at: '2026-08-17T00:00:00Z', kind: 'docker', latest_version: 3,
          latest_version_at: '2026-08-15T09:32:00Z', job_count: 5,
          latest_framework: framework, latest_image_source_type: 'docker_build',
          latest_cuda_version: '12.4', latest_docker_image: 'pytorch:2.4-cuda12.4',
        },
        {
          id: 'preset-2', project_id: 'project-1', name: 'CPU 工具', archived: true,
          status: 'archived',
          created_at: '2026-08-16T00:00:00Z', kind: 'venv', latest_version: 1,
          latest_version_at: '2026-08-12T11:20:00Z', job_count: 0,
          latest_python_version: '3.11', latest_cuda_version: null,
        },
      ],
      currentPage: 1,
      maxPage: 2,
      response,
    },
  })
}

async function mountPage(permissions: readonly string[], framework = 'PyTorch', mode = 'table') {
  window.localStorage.setItem('tenon:training:view-mode:env-presets', mode)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/plugins/training-core/projects/:projectId/env-presets', component: TrainingEnvPresetList }],
  })
  await router.push('/plugins/training-core/projects/project-1/env-presets')
  await router.isReady()
  const get = vi.fn((url: string) => responseFor(url, framework))
  const notify = vi.fn()
  const wrapper = mount(TrainingEnvPresetList, {
    global: {
      plugins: [router],
      provide: {
        httpClient: { get },
        pluginSDK: { i18n: (key: string) => key },
        pluginFrontendHost: {
          hasPermission: (permission: string) => permissions.includes(permission),
          notify,
          confirm: vi.fn().mockResolvedValue(false),
        },
      },
      stubs,
    },
  })
  await flushPromises()
  return { get, wrapper, router, notify }
}

function buttonWithText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((candidate) => candidate.text().includes(text))
  if (!button) throw new Error(`未找到按钮：${text}`)
  return button
}

describe('TrainingEnvPresetList', () => {
  it.each([['other', '其他'], ['constructor', 'constructor']])('shows framework %s while filtering by its original value', async (framework, label) => {
    const { wrapper, get } = await mountPage([], framework)
    expect(wrapper.find('.training-envpresets__row').text()).toContain(label)
    expect(wrapper.find('.training-envpresets__mobile-item').text()).toContain(label)
    await wrapper.find('[data-test="env-preset-framework"]').setValue(framework)
    await flushPromises()
    expect(get.mock.calls.at(-1)![0]).toContain(`framework=${framework}`)
    wrapper.unmount()
  })

  it('手机列表不会自动弹出详情，点击后只挂载一个详情并可关闭', async () => {
    const original = Object.getOwnPropertyDescriptor(window, 'matchMedia')
    Object.defineProperty(window, 'matchMedia', { configurable: true, value: (query: string) => ({ matches: true, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn() }) })
    try {
      const { wrapper } = await mountPage([])
      expect(wrapper.find('[data-test="detail-sheet"]').exists()).toBe(false)
      await wrapper.get('.training-envpresets__mobile-item').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-test="detail-sheet"]').exists()).toBe(true)
      expect(wrapper.findAll('[data-test="env-preset-detail"]')).toHaveLength(1)
      expect(wrapper.find('.training-envpresets__mobile-detail').exists()).toBe(false)
      await wrapper.get('[data-test="env-preset-detail-close"]').trigger('click')
      expect(wrapper.find('[data-test="detail-sheet"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      if (original) Object.defineProperty(window, 'matchMedia', original)
      else Reflect.deleteProperty(window, 'matchMedia')
    }
  })
  it('服务失败显示重试，不能冒充无环境预设', async () => {
    const { get, wrapper } = await mountPage([])
    get.mockRejectedValueOnce(new Error('Service unavailable'))
    await wrapper.find('[aria-label="刷新"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('环境预设加载失败，请稍后重试。')
    expect(wrapper.text()).toContain('重试')
    expect(wrapper.text()).not.toContain('还没有环境预设')
    wrapper.unmount()
  })
  it('切换项目前清除旧筛选，当前请求与界面筛选一致', async () => {
    const { get, wrapper, router } = await mountPage([])
    await wrapper.find('[data-test="env-preset-framework"]').setValue('PyTorch')
    await flushPromises()
    await router.push('/plugins/training-core/projects/project-2/env-presets')
    await flushPromises()
    const current = get.mock.calls.filter(([url]) => url.includes('/project-2/env-presets'))
    expect(current).toHaveLength(1)
    expect(current[0][0]).not.toContain('framework=')
    expect(current[0][0]).not.toContain('status=')
    expect(wrapper.find('[data-test="env-preset-framework"]').element).toHaveProperty('value', '')
    wrapper.unmount()
  })
  it('keeps a read-only member in the real list/detail flow without write controls', async () => {
    const { wrapper } = await mountPage([])

    expect(wrapper.text()).toContain('环境预设')
    expect(wrapper.text()).toContain('视觉验收项目')
    expect(wrapper.text()).toContain('PyTorch CUDA')
    expect(wrapper.find('[data-test="env-preset-detail-drawer"]').exists()).toBe(false)
    expect(wrapper.find('.training-envpresets__row--selected').exists()).toBe(false)
    await wrapper.find('.training-envpresets__name-button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="env-preset-detail-drawer"]').attributes('data-scrim')).toBe('false')
    expect(wrapper.find('[data-test="env-preset-detail"]').text()).toContain('PyTorch CUDA')
    expect(wrapper.find('[data-test="env-preset-create"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('可删除')
  })

  it('切走环境Tab注销抽屉，返回保留列表且不重新读取', async () => {
    const { wrapper, get } = await mountPage([])
    await wrapper.get('.training-envpresets__name-button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail-drawer"]').exists()).toBe(true)
    const requests = get.mock.calls.length
    await wrapper.setProps({ active: false })
    expect(wrapper.find('[data-test="env-preset-detail-drawer"]').exists()).toBe(false)
    await wrapper.setProps({ active: true }); await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail-drawer"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('PyTorch CUDA')
    expect(get).toHaveBeenCalledTimes(requests)
    wrapper.unmount()
  })

  it('closes the desktop detail drawer and reopens it from a real list selection', async () => {
    const { wrapper } = await mountPage([])

    await wrapper.find('.training-envpresets__name-button').trigger('click')
    await flushPromises()
    await wrapper.find('[data-test="env-preset-detail-close"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail-drawer"]').exists()).toBe(false)

    await wrapper.find('.training-envpresets__name-button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail-drawer"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="env-preset-detail"]').text()).toContain('PyTorch CUDA')
  })

  it.each([['pending_approval', 'info'], ['pending_approval_unavailable', 'warning']])('reports %s without refreshing versions', async (state, level) => {
    const { wrapper, get, notify } = await mountPage(['plugin.training-core.env.write'])
    get.mockClear()
    wrapper.getComponent(stubs.EnvPresetEditDialog).vm.$emit('saved', { state })
    await flushPromises()
    expect(notify).toHaveBeenCalledWith(expect.any(String), level)
    expect(get).not.toHaveBeenCalled()
  })

  it('refreshes the selected version drawer after the version editor saves', async () => {
    const { wrapper } = await mountPage(['plugin.training-core.env.write'])

    await wrapper.find('.training-envpresets__name-button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail"]').attributes('data-refresh-key')).toBe('0')
    await wrapper.find('[data-test="env-preset-dialog-saved"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail"]').attributes('data-refresh-key')).toBe('1')
  })

  it('exposes creation and new-version controls to env writers but not deletion controls', async () => {
    const { wrapper } = await mountPage(['plugin.training-core.env.write'])

    expect(wrapper.find('[data-test="env-preset-create"]').exists()).toBe(true)
    expect(buttonWithText(wrapper, '新版本').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('可删除')
  })

  it('renders CUDA / Python / referenced-job columns from the typed list contract', async () => {
    const { wrapper } = await mountPage([])

    // 表头
    expect(wrapper.text()).toContain('引用任务')
    const headerCells = wrapper.findAll('.training-envpresets__table thead th')
    expect(headerCells.map((cell) => cell.text())).toEqual(
      expect.arrayContaining(['CUDA', 'Python', '引用任务']),
    )

    const rows = wrapper.findAll('.training-envpresets__row')
    expect(rows.length).toBe(2)
    // 列顺序：名称 / 框架 / CUDA / Python / 镜像来源 / 最新版本 / 引用任务 / 状态 / 更新时间 / 操作
    const cellTexts = (row: { findAll: (selector: string) => { text: () => string }[] }) =>
      row.findAll('td').map((cell) => cell.text())
    expect(cellTexts(rows[0])).toEqual([
      expect.stringContaining('PyTorch CUDA'), 'PyTorch', '12.4', '-', 'docker_build', 'v3', '5',
      expect.any(String), expect.any(String), expect.any(String),
    ])
    expect(cellTexts(rows[1])).toEqual([
      expect.stringContaining('CPU 工具'), '-', '-', '3.11', '-', 'v1', '0',
      expect.any(String), expect.any(String), expect.any(String),
    ])
  })

  it('shows the preset name in the desktop drawer top bar and passes the referenced count', async () => {
    const { wrapper } = await mountPage([])

    await wrapper.find('.training-envpresets__name-button').trigger('click')
    await flushPromises()
    const title = wrapper.find('[data-test="env-preset-detail-title"]')
    expect(title.exists()).toBe(true)
    expect(title.text()).toBe('PyTorch CUDA')
    expect(wrapper.get('[data-test="env-preset-status-chip"]').text()).toBe('构建中')
    expect(wrapper.find('[data-test="env-preset-detail"]').attributes('data-referenced-count')).toBe('5')

    // 切换到第二个预设（无引用）后抽屉标题与引用数同步更新
    const nameButtons = wrapper.findAll('.training-envpresets__name-button')
    await nameButtons[1].trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail-title"]').text()).toBe('CPU 工具')
    expect(wrapper.get('[data-test="env-preset-status-chip"]').text()).toBe('已归档')
    expect(wrapper.find('[data-test="env-preset-detail"]').attributes('data-referenced-count')).toBe('0')
  })

  it('cards keep title navigation and distinguish older builds from latest availability', async () => {
    const { wrapper, get } = await mountPage([], 'PyTorch', 'cards')
    const card = wrapper.get('.training-envpresets__card')
    expect(card.find('[aria-label="展开详情"]').exists()).toBe(false)
    expect(card.find('[aria-label="删除"]').exists()).toBe(false)
    await card.get('.training-envpresets__card-title').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="env-preset-detail"]').exists()).toBe(true)
    get.mockImplementation(async (url: string) => {
      const response = await responseFor(url)
      if (response.data.list) {
        Object.assign(response.data.list[0], { status: 'available', other_version_status_counts: { building: 1 } })
      }
      return response
    })
    await (wrapper.vm as unknown as { refresh(): Promise<void> }).refresh()
    await flushPromises()
    expect(card.get('[data-status="available"]').text()).toBe('可用')
    expect(card.get('[data-other-status="building"]').text()).toContain('构建中')
    expect(wrapper.get('[data-test="env-preset-detail"]').attributes('data-refresh-key')).toBe('1')
    wrapper.unmount()
  })

  it('renders real runtime statuses and supports runtime status filtering', async () => {
    const { wrapper, get } = await mountPage([])

    const statusChips = wrapper.findAll('.training-envpresets__row [data-status]')
    expect(statusChips.map(chip => chip.attributes('data-status'))).toEqual(['building', 'archived'])
    expect(statusChips[0].text()).toBe('构建中')

    await wrapper.find('[data-test="env-preset-status"]').setValue('failed')
    await flushPromises()
    expect(get).toHaveBeenLastCalledWith(expect.stringContaining('status=failed'), expect.objectContaining({ signal: expect.any(AbortSignal) }))
  })

  it('prefills the new-version dialog with the latest version spec and kind', async () => {
    const { wrapper, get } = await mountPage(['plugin.training-core.env.write'])
    get.mockImplementation((url: string) => {
      if (url.endsWith('/env-presets/preset-1/versions')) {
        return Promise.resolve({
          status: 1,
          data: {
            list: [{
              id: 'version-3', version: 3, kind: 'docker',
              spec_json: { docker_image: 'registry.example/latest:3', framework: 'pytorch' },
            }],
            currentPage: 1,
            maxPage: 1,
          },
        })
      }
      return responseFor(url)
    })

    await wrapper.find('.training-envpresets__name-button').trigger('click')
    await flushPromises()
    await buttonWithText(wrapper, '新版本').trigger('click')
    await flushPromises()

    const dialog = wrapper.getComponent(stubs.EnvPresetEditDialog)
    expect(dialog.get('[data-test="env-preset-dialog"]').attributes('data-mode')).toBe('new-version')
    expect(dialog.get('[data-test="env-preset-dialog"]').attributes('data-preset-kind')).toBe('docker')
    expect(JSON.parse(dialog.get('[data-test="env-preset-dialog"]').attributes('data-initial-spec') || 'null'))
      .toEqual({ docker_image: 'registry.example/latest:3', framework: 'pytorch' })
    expect(get).toHaveBeenCalledWith(
      '/api/plugins/training-core/projects/project-1/env-presets/preset-1/versions',
      expect.objectContaining({ params: { page: 1, pageSize: 1 }, suppressErrorToast: true }),
    )
  })

  it('submits server-side search and status filters through the typed endpoint contract', async () => {
    const { get, wrapper } = await mountPage([])
    await wrapper.find('[data-test="env-preset-search"]').setValue('CUDA')
    await wrapper.find('[data-test="env-preset-search"]').trigger('keyup', { key: 'Enter' })
    await flushPromises()

    expect(get).toHaveBeenLastCalledWith(expect.stringContaining('page=1&pageSize=20&search=CUDA'), expect.objectContaining({ signal: expect.any(AbortSignal) }))

    await wrapper.find('[data-test="env-preset-status"]').setValue('archived')
    await flushPromises()

    expect(get).toHaveBeenLastCalledWith(expect.stringContaining('status=archived'), expect.objectContaining({ signal: expect.any(AbortSignal) }))
  })

  it('submits the real latest-version framework filter through the typed endpoint contract', async () => {
    const { get, wrapper } = await mountPage([])

    await wrapper.find('[data-test="env-preset-framework"]').setValue('PyTorch')
    await flushPromises()

    expect(get).toHaveBeenLastCalledWith(expect.stringContaining('framework=PyTorch'), expect.objectContaining({ signal: expect.any(AbortSignal) }))
  })
})
