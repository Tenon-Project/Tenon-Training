import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import TrainingUserPools from '@plugin/TrainingUserPools.vue'
import zhCN from '@plugin/i18n/zh-CN.json'

function translate(key: string, params?: Record<string, string | number>): string {
  const parts = key.split('.')
  let current: unknown = zhCN
  for (const part of parts) {
    if (typeof current !== 'object' || current === null || !(part in current)) return key
    current = (current as Record<string, unknown>)[part]
  }
  if (typeof current !== 'string') return key
  if (!params) return current
  return current.replace(/\{([A-Za-z0-9_]+)\}/g, (match, name) => (
    Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match
  ))
}

const projectOne = '11111111-1111-4111-8111-111111111111'
const projectTwo = '22222222-2222-4222-8222-222222222222'
const projectThree = '33333333-3333-4333-8333-333333333333'

const catalog = {
  items: [
    { key: `7:${projectOne}`, user_id: 7, user_label: 'Alice', project_id: projectOne, project_name: 'Vision', project_slug: 'vision' },
    { key: `7:${projectTwo}`, user_id: 7, user_label: 'Alice', project_id: projectTwo, project_name: 'NLP', project_slug: 'nlp' },
    { key: `8:${projectThree}`, user_id: 8, user_label: 'Bob', project_id: projectThree, project_name: 'Audio', project_slug: 'audio' },
  ],
  truncated: false,
}

function overview(userId: number, projectId: string, projectName: string) {
  return {
    selected: {
      user: { id: userId, label: userId === 7 ? 'Alice' : 'Bob' },
      project: { id: projectId, name: projectName, slug: projectName.toLowerCase() },
    },
    summary: {
      gpu_cards: { quota: 2, used: 1, remaining: 1 },
      runtime_instances: { quota: 2, used: 1, remaining: 1 },
      training_concurrency: { quota: 1, used: 0, remaining: 1 },
      workspace_concurrency: { quota: 1, used: 0, remaining: 1 },
      persistent_storage: { quota_bytes: 1024, used_bytes: 512, remaining_bytes: 512 },
    },
    gpu_quotas: [], runtime_instance_quotas: [], storage_quotas: [],
    sources: { jobs: { state: 'fresh' }, scheduler: { state: 'fresh' }, workspace: { state: 'fresh' } },
    notes: { gpu_model_is_inventory_only: true },
  }
}

function userPoolDetail(userId: number, used = '12.5') {
  return {
    user_id: userId,
    username: userId === 7 ? 'Alice' : 'Bob',
    total_gpu_hours_per_month: '100',
    used_this_cycle: used,
    reserved_this_cycle: '5',
    remaining_this_cycle: '82.5',
    unlimited: false,
    over_quota: false,
    near_exhausted: false,
    last_reset_at: null,
    cpu_cores_limit: 16,
    cpu_model: '',
    memory_gb_limit: '64',
    storage_gb_limit: null,
    runner_kind_limit: 'docker',
    gpu_cards_limit: 2,
    runtime_instances_limit: 2,
    training_concurrency_limit: 1,
    workspace_concurrency_limit: 1,
    gpu_quotas: [],
    runtime_instance_quotas: [],
    storage_quotas: [],
  }
}

const passThrough = { template: '<div><slot /></div>' }

const checkboxStub = defineComponent({
  props: {
    modelValue: { type: [Boolean, Array], default: false },
    value: { type: [String, Number, Boolean], default: undefined },
    label: { type: String, default: '' },
    disabled: { type: Boolean, default: false },
  },
  emits: ['update:modelValue'],
  template: `
    <label>
      <input
        type="checkbox"
        :aria-label="label || $attrs['aria-label']"
        :disabled="disabled"
        :checked="Array.isArray(modelValue) ? modelValue.includes(value) : Boolean(modelValue)"
        @change="onChange"
      />
      {{ label }}
    </label>
  `,
  methods: {
    onChange(event: Event) {
      const checked = (event.target as HTMLInputElement).checked
      if (Array.isArray(this.modelValue)) {
        const next = checked
          ? [...this.modelValue, this.value]
          : this.modelValue.filter(item => item !== this.value)
        this.$emit('update:modelValue', next)
      } else {
        this.$emit('update:modelValue', checked)
      }
    },
  },
})

const stubs = {
  VAlert: { template: '<aside><slot /></aside>' },
  VBtn: {
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VCheckbox: checkboxStub,
  VCheckboxBtn: checkboxStub,
  VChip: { template: '<span><slot /></span>' },
  VContainer: { template: '<main><slot /></main>' },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue" role="dialog"><slot /></div>',
  },
  VIcon: { template: '<i><slot /></i>' },
  VProgressCircular: { template: '<i />' },
  VProgressLinear: passThrough,
  VSkeletonLoader: { template: '<div />' },
  VSelect: defineComponent({
    inheritAttrs: false,
    props: {
      modelValue: { type: [String, Number], default: '' },
      items: { type: Array, default: () => [] },
      itemTitle: { type: String, default: 'label' },
      itemValue: { type: String, default: 'value' },
      label: { type: String, default: '' },
    },
    emits: ['update:modelValue'],
    template: `
      <select v-bind="$attrs" :aria-label="label || $attrs['aria-label']" :value="modelValue" @change="onSelectChange">
        <option v-for="item in items" :key="String(item[itemValue])" :value="item[itemValue]">
          {{ item[itemTitle] }}
        </option>
      </select>
    `,
    methods: {
      onSelectChange(event: Event) {
        const raw = (event.target as HTMLSelectElement).value
        const matched = (this.items as Array<Record<string, unknown>>).find(
          item => String(item[this.itemValue]) === raw,
        )
        this.$emit('update:modelValue', matched ? matched[this.itemValue] : raw)
      },
    },
  }),
  VSpacer: { template: '<span />' },
  VSwitch: {
    props: ['modelValue', 'label'],
    emits: ['update:modelValue'],
    template: '<label><input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />{{ label }}</label>',
  },
  VTextField: {
    props: ['modelValue', 'label', 'placeholder'],
    emits: ['update:modelValue'],
    template: '<input :aria-label="label || placeholder" :placeholder="placeholder" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
}

async function mountPage(options: {
  routePath?: string
  get?: ReturnType<typeof vi.fn>
  post?: ReturnType<typeof vi.fn>
  confirm?: ReturnType<typeof vi.fn>
  notify?: ReturnType<typeof vi.fn>
} = {}) {
  const get = options.get || vi.fn(async (url: string) => {
    if (url.includes('quota-catalog')) return { status: 1, data: catalog }
    if (url.includes('quota-overview')) {
      const parsed = new URL(`http://test.local${url}`)
      const uid = Number(parsed.searchParams.get('userId'))
      const pid = parsed.searchParams.get('projectId') || projectOne
      const match = catalog.items.find(item => item.user_id === uid && item.project_id === pid) || catalog.items[0]
      return { status: 1, data: overview(match.user_id, match.project_id, match.project_name) }
    }
    if (url.includes('/pools/users?')) {
      return { status: 1, data: { list: [userPoolDetail(7)] } }
    }
    if (url.includes('/pools/users/7')) return { status: 1, data: userPoolDetail(7) }
    if (url.includes('/pools/users/8')) return { status: 1, data: userPoolDetail(8, '0') }
    return { status: 1, data: {} }
  })
  const post = options.post || vi.fn(async (url: string, body: Record<string, unknown>) => {
    const match = url.match(/\/pools\/users\/(\d+)\/update/)
    if (match) {
      const uid = Number(match[1])
      return {
        status: 1,
        data: {
          ...userPoolDetail(uid),
          total_gpu_hours_per_month: body.total_gpu_hours_per_month !== undefined ? body.total_gpu_hours_per_month : '100',
          unlimited: body.total_gpu_hours_per_month === null,
          gpu_cards_limit: body.gpu_cards_limit !== undefined ? body.gpu_cards_limit : 2,
          cpu_cores_limit: body.cpu_cores_limit !== undefined ? body.cpu_cores_limit : 16,
        },
      }
    }
    if (url.includes('/pools/users/') && url.includes('/reset')) {
      const uid = Number(url.match(/\/pools\/users\/(\d+)\/reset/)?.[1] || 7)
      return { status: 1, data: userPoolDetail(uid, '0') }
    }
    return { status: 1, data: {} }
  })
  const confirm = options.confirm || vi.fn(async () => true)
  const notify = options.notify || vi.fn()
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', component: defineComponent({ template: '<div />' }) }],
  })
  await router.push(options.routePath || '/')
  await router.isReady()
  const wrapper = mount(TrainingUserPools, {
    global: {
      plugins: [router],
      provide: {
        httpClient: { get, post },
        pluginFrontendHost: { notify, confirm },
        pluginSDK: { i18n: translate },
      },
      stubs,
    },
  })
  await flushPromises()
  return { wrapper, get, post, confirm, notify }
}

describe('TrainingUserPools', () => {
  it('opens on the all-users directory tab by default and jumps to a selected user overview', async () => {
    const { wrapper, get } = await mountPage()

    expect(get.mock.calls.some(([url]) => String(url).includes('/pools/users?'))).toBe(true)
    expect(wrapper.find('.training-user-quota__dir-kpis').exists()).toBe(true)
    expect(wrapper.text()).toContain('Alice')
    expect(wrapper.text()).toContain('Bob')
    expect(wrapper.text()).toContain('未配置')

    const inspectBtn = wrapper.findAll('button').filter(btn => btn.text().trim() === '查看明细')[1]
    await inspectBtn.trigger('click')
    await flushPromises()

    expect(get.mock.calls.some(([url]) => String(url).includes('userId=8'))).toBe(true)
  })

  it('uses independent user and project selectors when opened with a scoped userId query', async () => {
    const { wrapper, get } = await mountPage({ routePath: `/?userId=7&projectId=${projectOne}` })

    const selectors = wrapper.findAll('.training-user-quota__selector-controls select')
    expect(selectors).toHaveLength(2)
    expect(selectors[0].text()).toContain('Alice')
    expect(selectors[0].text()).toContain('Bob')
    expect(selectors[1].text()).toContain('Vision')
    expect(selectors[1].text()).toContain('NLP')

    await selectors[0].setValue('8')
    await flushPromises()

    expect(selectors[1].text()).toContain('Audio')
    expect(selectors[1].text()).not.toContain('Vision')
    expect(get.mock.calls.some(([url]) => String(url).includes('userId=8') && String(url).includes(`projectId=${projectThree}`))).toBe(true)
  })

  it('displays monthly GPU-hour pool status and lets administrators edit user quotas', async () => {
    const { wrapper, post } = await mountPage({ routePath: `/?userId=7&projectId=${projectOne}` })

    expect(wrapper.text()).toContain('100 GPU·h')
    expect(wrapper.text()).toContain('CPU ≤ 16 核')

    const editBtn = wrapper.findAll('button').find(btn => btn.text().trim() === '调整额度')!
    await editBtn.trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('input[aria-label="存储上限 (GB)"]').attributes('placeholder')).toBe('未配置（无法创建工作区）')
    const monthlyInput = dialog.get('input[aria-label="月度 GPU 小时额度"]')
    await monthlyInput.setValue('250')
    const saveBtn = dialog.findAll('button').find(btn => btn.text().trim() === '保存')!
    await saveBtn.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledWith(
      '/api/plugins/training-core/pools/users/7/update',
      expect.objectContaining({ total_gpu_hours_per_month: '250', gpu_cards_limit: 2 }),
      expect.objectContaining({ suppressErrorToast: true }),
    )
  })

  it('rejects lowering monthly GPU quota below used plus reserved before calling the API', async () => {
    const { wrapper, post } = await mountPage({ routePath: `/?userId=7&projectId=${projectOne}` })

    const editBtn = wrapper.findAll('button').find(btn => btn.text().trim() === '调整额度')!
    await editBtn.trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[role="dialog"]')
    await dialog.get('input[aria-label="月度 GPU 小时额度"]').setValue('10')
    const saveBtn = dialog.findAll('button').find(btn => btn.text().trim() === '保存')!
    await saveBtn.trigger('click')
    await flushPromises()

    expect(post).not.toHaveBeenCalled()
    expect(dialog.text()).toContain('17.5 GPU·h')
  })

  it('confirms and resets monthly usage cycle', async () => {
    const { wrapper, post, confirm } = await mountPage({ routePath: `/?userId=7&projectId=${projectOne}` })

    const resetBtn = wrapper.findAll('button').find(btn => btn.text().trim() === '重置月度用量')!
    await resetBtn.trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith('/api/plugins/training-core/pools/users/7/reset', {}, expect.objectContaining({ suppressErrorToast: true }))
  })

  it('batch configures only selected sections for selected unconfigured users', async () => {
    const { wrapper, post } = await mountPage()

    const quickSelectBtn = wrapper.findAll('button').find(btn => btn.text().includes('选中未配置'))
    expect(quickSelectBtn).toBeDefined()
    await quickSelectBtn!.trigger('click')
    await flushPromises()

    expect(wrapper.find('.training-user-quota__batch-bar').text()).toContain('已选 1 位用户')

    const batchBtn = wrapper.find('.training-user-quota__batch-bar').findAll('button').find(btn => btn.text().includes('批量配置额度'))!
    await batchBtn.trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[role="dialog"]')
    await dialog.get('input[type="checkbox"][aria-label="覆盖月度 GPU·h 预算"]').setValue(false)
    await dialog.get('input[type="checkbox"][aria-label="覆盖计算规格与运行环境限制"]').setValue(true)
    await flushPromises()

    expect(dialog.get('input[aria-label="存储上限 (GB)"]').attributes('placeholder')).toBe('未配置（无法创建工作区）')
    await dialog.get('input[aria-label="CPU 核数上限"]').setValue('32')
    const applyBtn = dialog.findAll('button').find(btn => btn.text().includes('应用到 1 位用户'))!
    await applyBtn.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledWith(
      '/api/plugins/training-core/pools/users/8/update',
      expect.objectContaining({ cpu_cores_limit: 32 }),
      expect.objectContaining({ suppressErrorToast: true }),
    )
    const sentPayload = post.mock.calls[0][1] as Record<string, unknown>
    expect(sentPayload).not.toHaveProperty('total_gpu_hours_per_month')
  })

  it('applies presets across multi-selected users and resets only configured accounts in batch', async () => {
    const { wrapper, post, confirm } = await mountPage()

    const selectAllCheckbox = wrapper.get('thead input[type="checkbox"]')
    await selectAllCheckbox.setValue(true)
    await flushPromises()
    expect(wrapper.find('.training-user-quota__batch-bar').text()).toContain('已选 2 位用户')

    const batchConfigBtn = wrapper.find('.training-user-quota__batch-bar').findAll('button').find(btn => btn.text().includes('批量配置额度'))!
    await batchConfigBtn.trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('select[aria-label="从已配置用户载入策略（可选）"]').text()).toContain('Alice (#7)')
    const researchPreset = dialog.findAll('button').find(btn => btn.text().includes('主力研究员'))!
    await researchPreset.trigger('click')
    await flushPromises()

    const applyBtn = dialog.findAll('button').find(btn => btn.text().includes('应用到 2 位用户'))!
    await applyBtn.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledWith('/api/plugins/training-core/pools/users/7/update', expect.objectContaining({ total_gpu_hours_per_month: '500', gpu_cards_limit: 8 }), expect.objectContaining({ suppressErrorToast: true }))
    expect(post).toHaveBeenCalledWith('/api/plugins/training-core/pools/users/8/update', expect.objectContaining({ total_gpu_hours_per_month: '500', gpu_cards_limit: 8 }), expect.objectContaining({ suppressErrorToast: true }))

    await selectAllCheckbox.setValue(true)
    await flushPromises()
    const batchResetBtn = wrapper.find('.training-user-quota__batch-bar').findAll('button').find(btn => btn.text().includes('批量重置月度用量'))!
    await batchResetBtn.trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith('/api/plugins/training-core/pools/users/7/reset', {}, expect.objectContaining({ suppressErrorToast: true }))
    expect(post).not.toHaveBeenCalledWith('/api/plugins/training-core/pools/users/8/reset', {})
  })
})
