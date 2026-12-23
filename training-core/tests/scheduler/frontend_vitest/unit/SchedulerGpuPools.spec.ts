import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import SchedulerGpuPools from '@plugin/SchedulerGpuPools.vue'

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  VAlert: passThrough,
  VBtn: {
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: passThrough,
  VCardActions: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VCheckboxBtn: {
    props: ['modelValue', 'value'],
    emits: ['update:modelValue', 'click'],
    template: `
      <input
        type="checkbox"
        :checked="Array.isArray(modelValue) ? modelValue.includes(value) : Boolean(modelValue)"
        @click="$emit('click', $event)"
        @change="$emit('update:modelValue', Array.isArray(modelValue) ? ($event.target.checked ? [...modelValue, value] : modelValue.filter(v => v !== value)) : $event.target.checked)"
      />
    `,
  },
  VChip: passThrough,
  VDivider: passThrough,
  VIcon: passThrough,
  VList: passThrough,
  VListItem: {
    props: ['title'],
    emits: ['click'],
    template: '<button type="button" @click="$emit(\'click\')">{{ title }}<slot /></button>',
  },
  VMenu: {
    template: '<div><slot name="activator" :props="{}" /><slot /></div>',
  },
  VCombobox: passThrough,
  VContainer: { template: '<main><slot /></main>' },
  VDataTable: {
    props: ['items', 'modelValue'],
    emits: ['update:modelValue'],
    template: '<section><article v-for="item in items" :key="item.node_id || item.slug"><slot name="item.node" :item="item" /><slot name="item.active_allocations" :item="item" /><slot name="item.members" :item="item" /></article><slot name="no-data" /></section>',
  },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VNavigationDrawer: {
    props: ['modelValue'],
    template: '<aside v-if="modelValue"><slot /></aside>',
  },
  VProgressLinear: passThrough,
  VProgressCircular: passThrough,
  VSelect: {
    props: ['disabled', 'items', 'itemTitle', 'itemValue', 'label', 'modelValue'],
    emits: ['update:modelValue'],
    template: '<select :aria-label="label || $attrs[\'aria-label\']" :disabled="disabled" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option value=""></option><option v-for="item in items || []" :key="item.value || item.key" :value="item.value || item.accelerator_id">{{ item.title }}</option></select>',
  },
  VSpacer: { template: '<span />' },
  VSwitch: {
    props: ['modelValue', 'label', 'disabled'],
    emits: ['update:modelValue'],
    template: '<label><input type="checkbox" :aria-label="label || $attrs[\'aria-label\']" :checked="Boolean(modelValue)" :disabled="disabled" @change="$emit(\'update:modelValue\', $event.target.checked)" />{{ label }}</label>',
  },
  VTextField: { name: 'VTextField', props: ['label', 'placeholder', 'modelValue'], emits: ['update:modelValue'], template: '<input :aria-label="label || placeholder" @input="$emit(\'update:modelValue\', $event.target.value)" :value="modelValue" />' },
  VTextarea: passThrough,
}

function mountPage(canManage: boolean, options: {
  confirm?: ReturnType<typeof vi.fn>
  post?: ReturnType<typeof vi.fn>
} = {}) {
  const get = vi.fn(async (url: string) => {
    if (url.includes('/gpu-inventory')) {
      return {
        status: 1,
        data: {
          nodes: [
            {
              node_id: 'node-a', name: 'gpu-node-a', status: 'online', devices: [{
                vendor: 'NVIDIA', model: 'A100', memory_gb: 80, total_count: 1, idle_count: 1,
              }], total_gpus: 1, idle_gpus: 1, schedulable: true, scheduling_reason: 'schedulable', resource_pools: ['NVIDIA 主池'], last_heartbeat: null,
            },
            {
              node_id: 'node-b', name: 'cpu-node-b', status: 'offline', devices: [], total_gpus: 0, idle_gpus: 0, schedulable: false, scheduling_reason: 'node_offline', resource_pools: [], last_heartbeat: null,
            },
          ],
          summary: { node_count: 2, gpu_total: 1, gpu_idle: 1, schedulable_node_count: 1 },
          last_sync_at: '2026-09-08T00:00:00+00:00',
        },
      }
    }
    if (url.includes('/gpu-catalog')) {
      return {
        status: 1,
        data: {
          nodes: [
            { node_id: 'node-a', name: 'gpu-node-a', status: 'online' },
            { node_id: 'node-b', name: 'cpu-node-b', status: 'offline' },
          ],
          devices: [
            { node_id: 'node-a', accelerator_id: 'gpu-0', vendor: 'NVIDIA', model: 'A100', total_memory_bytes: 80 * 1024 ** 3, state: 'online' },
            { node_id: 'node-a', accelerator_id: 'gpu-1', vendor: 'NVIDIA', model: 'V100', total_memory_bytes: 16 * 1024 ** 3, state: 'online' },
          ],
        },
      }
    }
    if (url.includes('/capacity')) {
      return { status: 1, data: { list: [{ slug: 'nvidia-main', name: 'NVIDIA 主池', total_capacity: 8, idle_capacity: 5, active_allocations: 3 }] } }
    }
    return {
      status: 1,
      data: {
        list: [{
          pool_id: 'pool-nvidia-main', slug: 'nvidia-main', name: 'NVIDIA 主池', description: '', enabled: true,
          accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Ada', generation: 'Ada',
          sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
          compute_capabilities: [], max_gpus_per_node: 8, node_uuids: ['node-a'], devices: [],
        }],
      },
    }
  })
  const wrapper = mount(SchedulerGpuPools, {
    global: {
      provide: {
        httpClient: { get, post: options.post || vi.fn() },
        pluginFrontendHost: {
          hasPermission: (permission: string) => canManage && permission === 'plugin.training-core.training.scheduler.admin',
          notify: vi.fn(),
          confirm: options.confirm || vi.fn(async () => true),
        },
      },
      stubs: { ...stubs, VAutocomplete: stubs.VSelect },
    },
  })
  return { wrapper, get }
}

describe('SchedulerGpuPools', () => {
  it('keeps one set of filters when expanding, collapsing and clearing conditions', async () => {
    const post = vi.fn()
    const { wrapper, get } = mountPage(false, { post })
    await flushPromises()
    const fields = ['节点状态', '厂商', 'GPU 型号', '调度状态', 'GPU 资源池']
    for (const label of fields) expect(wrapper.findAll(`select[aria-label="${label}"]`)).toHaveLength(1)
    const reads = get.mock.calls.length
    const toggle = wrapper.get('.scheduler-gpu-pools__mobile-filter-toggle')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    await wrapper.get('select[aria-label="节点状态"]').setValue('unknown')
    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).toContain('没有匹配的节点')
    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect((wrapper.get('select[aria-label="节点状态"]').element as HTMLSelectElement).value).toBe('unknown')
    await wrapper.get('.scheduler-gpu-pools__filter-reset').trigger('click')
    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).toContain('gpu-node-a')
    expect(get).toHaveBeenCalledTimes(reads)
    expect(post).not.toHaveBeenCalled()
  })

  it('shows loading rather than fabricated zero summary counts before the first response', async () => {
    const { wrapper } = mountPage(false)
    expect(wrapper.findAll('.scheduler-gpu-pools__summary-copy .text-h5')).toHaveLength(0)
    await flushPromises()
    expect(wrapper.findAll('.scheduler-gpu-pools__summary-copy .text-h5').map(item => item.text())).toEqual(['2', '1', '1', '1'])
  })

  it('restores the inventory after the clearable search emits null', async () => {
    const { wrapper } = mountPage(false)
    await flushPromises()
    const search = wrapper.findAllComponents({ name: 'VTextField' }).find(item => item.props('placeholder') === '搜索节点、型号或 GPU 资源池')!
    search.vm.$emit('update:modelValue', 'missing-node')
    await flushPromises()
    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).toContain('没有匹配的节点')
    search.vm.$emit('update:modelValue', null)
    await flushPromises()
    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).toContain('gpu-node-a')
    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).not.toContain('没有匹配的节点')
  })

  it('renders resource pools directly on the main page and reads scheduler endpoints', async () => {
    const { wrapper, get } = mountPage(false)
    await flushPromises()

    expect(wrapper.text()).toContain('GPU 资源池')
    expect(wrapper.text()).toContain('NVIDIA 主池')
    expect(wrapper.text()).toContain('GPU 节点库存')
    expect(get.mock.calls.map(([url]) => url)).toEqual(expect.arrayContaining([
      '/api/plugins/training-core/gpu-inventory',
      '/api/plugins/training-core/gpu-pools?include_disabled=1',
      '/api/plugins/training-core/gpu-pools/capacity',
      '/api/plugins/training-core/gpu-catalog',
    ]))
    expect(wrapper.text()).not.toContain('新建资源池')
    expect(wrapper.text()).not.toContain('设备维护')
  })

  it('filters node inventory with quick segments and pool filter buttons', async () => {
    const { wrapper } = mountPage(false)
    await flushPromises()

    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).toContain('cpu-node-b')
    const withGpuBtn = wrapper.findAll('button').find(button => button.text().trim() === '仅含 GPU')!
    await withGpuBtn.trigger('click')
    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).toContain('gpu-node-a')
    expect(wrapper.find('.scheduler-gpu-pools__mobile-list').text()).not.toContain('cpu-node-b')
  })

  it('shows pool creation and device maintenance controls only to scheduler administrators', async () => {
    const { wrapper } = mountPage(true)
    await flushPromises()

    expect(wrapper.text()).toContain('新建资源池')
    expect(wrapper.text()).toContain('设备维护')
    const createBtn = wrapper.findAll('button').find(button => button.text().trim() === '新建资源池')
    expect(createBtn).toBeDefined()
    await createBtn!.trigger('click')
    await flushPromises()
    const members = wrapper.get('select[aria-label="整机成员"]')
    expect(members.text()).toContain('gpu-node-a')
    expect(members.text()).toContain('cpu-node-b')
    expect(members.get('option[value="node-b"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('select[aria-label="指定 GPU 成员"]').text()).not.toContain('cpu-node-b')
  })

  it('suggests a slug, blocks duplicate identifiers and adds only matching GPUs', async () => {
    const post = vi.fn(async () => ({ status: 1, data: {} }))
    const { wrapper } = mountPage(true, { post })
    await flushPromises()
    const button = (label: string) => wrapper.findAll('button').find(btn => btn.text().includes(label))!
    await button('新建资源池').trigger('click')
    await wrapper.get('input[aria-label="名称"]').setValue('训练池')
    const slug = wrapper.get('input[aria-label="资源池标识"]')
    expect((slug.element as HTMLInputElement).value).toBe('gpu-pool')
    expect(button('保存').attributes('disabled')).toBeDefined()
    await wrapper.get('.scheduler-gpu-pools__quick-chips button').trigger('click')
    await slug.setValue('nvidia-main')
    expect(button('保存').attributes('disabled')).toBeDefined()
    await slug.setValue('custom')
    await wrapper.get('input[aria-label="名称"]').setValue('训练池 A')
    await button('保存').trigger('click')
    await flushPromises()
    expect(post).toHaveBeenCalledWith('/api/plugins/training-core/gpu-pools/upsert', expect.objectContaining({
      slug: 'custom', node_uuids: [], devices: [{ node_uuid: 'node-a', accelerator_id: 'gpu-0' }],
    }))
  })

  it('removes individual GPUs when selecting the entire node', async () => {
    const post = vi.fn(async () => ({ status: 1, data: {} }))
    const { wrapper } = mountPage(true, { post })
    await flushPromises()
    const click = (label: string) => wrapper.findAll('button').find(btn => btn.text().includes(label))!.trigger('click')
    await click('新建资源池')
    await wrapper.get('input[aria-label="名称"]').setValue('Node A')
    await wrapper.get('.scheduler-gpu-pools__quick-chips button').trigger('click')
    await click('全选在线 GPU 节点')
    expect(wrapper.find('.scheduler-gpu-pools__quick-chips').exists()).toBe(false)
    await click('保存')
    await flushPromises()
    expect(post).toHaveBeenCalledWith('/api/plugins/training-core/gpu-pools/upsert', expect.objectContaining({
      slug: 'node-a', node_uuids: ['node-a'], devices: [],
    }))
  })

  it('confirms a destructive device-state change and suppresses duplicate clicks while confirmation is pending', async () => {
    let resolveConfirm: ((approved: boolean) => void) | null = null
    const confirm = vi.fn(() => new Promise<boolean>(resolve => { resolveConfirm = resolve }))
    const post = vi.fn()
    const { wrapper } = mountPage(true, { confirm, post })
    await flushPromises()

    const maintainBtn = wrapper.findAll('button').find(button => button.text().trim() === '设备维护')
    expect(maintainBtn).toBeDefined()
    await maintainBtn!.trigger('click')
    await flushPromises()

    await wrapper.get('select[aria-label="节点"]').setValue('node-a')
    await wrapper.get('select[aria-label="状态"]').setValue('offline')
    const apply = wrapper.findAll('button').find(button => button.text().trim() === '应用状态')
    expect(apply).toBeDefined()
    await apply!.trigger('click')
    await apply!.trigger('click')

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(post).not.toHaveBeenCalled()
    resolveConfirm?.(false)
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
  })

  it('supports one-click pool enable toggle and cloning an existing pool', async () => {
    const post = vi.fn(async () => ({ status: 1, data: {} }))
    const { wrapper } = mountPage(true, { post })
    await flushPromises()

    const poolToggle = wrapper.get('input[type="checkbox"][aria-label="启用调度"]')
    await poolToggle.setValue(false)
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/api/plugins/training-core/gpu-pools/upsert',
      expect.objectContaining({ slug: 'nvidia-main', enabled: false, node_uuids: ['node-a'] }),
    )

    const cloneBtn = wrapper.findAll('button').find(btn => btn.attributes('aria-label') === '克隆')
    expect(cloneBtn).toBeDefined()
    await cloneBtn!.trigger('click')
    await flushPromises()

    const slugInput = wrapper.get('input[aria-label="资源池标识"]').element as HTMLInputElement
    const nameInput = wrapper.get('input[aria-label="名称"]').element as HTMLInputElement
    expect(slugInput.value).toBe('nvidia-main-copy')
    expect(nameInput.value).toContain('NVIDIA 主池')
  })

  it('provides batch node selection to update device maintenance state and create or update pools', async () => {
    const post = vi.fn(async (url: string) => {
      if (url.includes('/device-state')) return { status: 1, data: { affected: 2 } }
      return { status: 1, data: {} }
    })
    const confirm = vi.fn(async () => true)
    const { wrapper } = mountPage(true, { confirm, post })
    await flushPromises()

    const mobileCheckboxes = wrapper.findAll('.scheduler-gpu-pools__mobile-card input[type="checkbox"]')
    expect(mobileCheckboxes.length).toBeGreaterThanOrEqual(1)
    await mobileCheckboxes[0].setValue(true)
    await flushPromises()

    expect(wrapper.find('.scheduler-gpu-pools__batch-bar').text()).toContain('已选 1 台节点')

    const drainBtn = wrapper.find('.scheduler-gpu-pools__batch-bar').findAll('button').find(btn => btn.text().includes('暂停调度'))
    expect(drainBtn).toBeDefined()
    await drainBtn!.trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith(
      '/api/plugins/training-core/gpu-devices/state',
      { node_uuid: 'node-a', state: 'drain' },
    )
  })
})
