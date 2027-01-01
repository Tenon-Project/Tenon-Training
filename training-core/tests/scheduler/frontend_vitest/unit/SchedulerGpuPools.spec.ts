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
    template: '<section><article v-for="item in items" :key="item.node_id || item.slug"><slot name="item.node" :item="item" /><slot name="item.cpu" :item="item" /><slot name="item.memory" :item="item" /><slot name="item.storage" :item="item" /><slot name="item.active_allocations" :item="item" /><slot name="item.members" :item="item" /></article><slot name="no-data" /></section>',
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
    props: ['disabled', 'items', 'itemProps', 'itemTitle', 'itemValue', 'label', 'modelValue'],
    emits: ['update:modelValue'],
    template: '<select :aria-label="label || $attrs[\'aria-label\']" :disabled="disabled" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option value=""></option><option v-for="item in items || []" :key="item.value || item.key" :value="item.value || item.accelerator_id" :disabled="(typeof itemProps === \'function\' ? itemProps(item)?.disabled : item.disabled) || undefined">{{ item.title }}</option></select>',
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
  notify?: ReturnType<typeof vi.fn>
  pools?: Array<Record<string, unknown>>
  failManagement?: boolean
} = {}) {
  const notify = options.notify || vi.fn()
  const defaultPools = [{
    pool_id: 'pool-nvidia-main', slug: 'nvidia-main', name: 'NVIDIA 主池', description: '', enabled: true,
    accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Ada', generation: 'Ada',
    sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
    compute_capabilities: [], max_gpus_per_node: 8, node_uuids: ['node-a'], devices: [],
  }]
  const get = vi.fn(async (url: string) => {
    if (url.includes('/gpu-inventory')) {
      return {
        status: 1,
        data: {
          nodes: [
            {
              node_id: 'node-a', name: 'gpu-node-a', cpu_model: 'Xeon Gold', cpu_count: 8, storage_total_bytes: 32 * 2 ** 30, free_storage_bytes: 21 * 2 ** 30, status: 'online', devices: [{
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
    if (options.failManagement) {
      throw new Error('management unavailable')
    }
    if (url.includes('/gpu-catalog')) {
      return {
        status: 1,
        data: {
          nodes: [
            { node_id: 'node-a', name: 'gpu-node-a', status: 'online', architecture: 'amd64' },
            { node_id: 'node-b', name: 'cpu-node-b', status: 'offline', architecture: 'arm64' },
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
        list: options.pools ?? defaultPools,
      },
    }
  })
  const wrapper = mount(SchedulerGpuPools, {
    global: {
      provide: {
        httpClient: { get, post: options.post || vi.fn() },
        pluginFrontendHost: {
          hasPermission: (permission: string) => canManage && permission === 'plugin.training-core.training.scheduler.admin',
          notify,
          confirm: options.confirm || vi.fn(async () => true),
        },
      },
      stubs: { ...stubs, VAutocomplete: stubs.VSelect },
    },
  })
  return { wrapper, get, notify }
}

describe('SchedulerGpuPools', () => {
  it('keeps CPU-only pools separate and locks the selected CPU architecture', async () => {
    const { wrapper } = mountPage(true, { pools: [{
      pool_id: 'cpu-id', slug: 'cpu', name: 'ARM', description: '', enabled: true,
      accelerator_backend: '', vendor: '', architecture: '', generation: '', sdk_family: '',
      min_sdk_version: '', min_compute_capability: '', sdk_versions: [], compute_capabilities: [],
      max_gpus_per_node: 0, node_uuids: [], devices: [], cpu_node_uuids: ['node-b'],
      has_gpu_members: false, cpu_architecture: 'arm64', total_cpu_count: 8, free_cpu_count: 4,
    }] })
    await flushPromises()
    expect(wrapper.text()).toContain('纯 CPU')
    expect(wrapper.text()).toContain('4 / 8 vCPU')
    expect(wrapper.find('.scheduler-gpu-pools__pool-capacity-num').exists()).toBe(false)
    await wrapper.get('button[aria-label="编辑"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('select[aria-label="仅 CPU 算力"] option[value="node-b"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('select[aria-label="整机成员"] option[value="node-a"]').text()).toContain('架构不兼容')
    expect(wrapper.get('select[aria-label="指定 GPU 成员"] option[value="gpu-0"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('keeps one set of filters when expanding, collapsing and clearing conditions', async () => {
    const post = vi.fn()
    const { wrapper, get } = mountPage(false, { post })
    await flushPromises()
    const fields = ['节点状态', '厂商', 'GPU 型号', '调度状态', '资源池']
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
    const search = wrapper.findAllComponents({ name: 'VTextField' }).find(item => item.props('placeholder') === '搜索节点、型号或资源池')!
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

    expect(wrapper.text()).toContain('资源池')
    expect(wrapper.text()).toContain('NVIDIA 主池')
    expect(wrapper.text()).toContain('节点库存')
    expect(wrapper.text()).toContain('Xeon Gold')
    expect(wrapper.text()).toContain('21 / 32 GiB')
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
    expect(members.get('option[value="node-b"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('select[aria-label="仅 CPU 算力"] option[value="node-b"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('select[aria-label="指定 GPU 成员"]').text()).not.toContain('cpu-node-b')
  })

  it('suggests a slug, blocks duplicate identifiers and adds only matching GPUs', async () => {
    const post = vi.fn(async () => ({ status: 1, data: {} }))
    const { wrapper } = mountPage(true, {
      post,
      pools: [{
        pool_id: 'pool-nvidia-main', slug: 'nvidia-main', name: 'NVIDIA 主池', description: '', enabled: true,
        accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Ada', generation: 'Ada',
        sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
        compute_capabilities: [], max_gpus_per_node: 8, node_uuids: [], devices: [],
      }],
    })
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
    const { wrapper } = mountPage(true, { post, pools: [] })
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

  it('disables nodes and GPUs already assigned to other pools while keeping current pool members editable', async () => {
    const { wrapper } = mountPage(true, {
      pools: [
        {
          pool_id: 'pool-a100', slug: 'pool-a100', name: 'A100 池', description: '', enabled: true,
          accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Ampere', generation: 'Ampere',
          sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
          compute_capabilities: [], max_gpus_per_node: 1, node_uuids: [],
          devices: [{ node_uuid: 'node-a', accelerator_id: 'gpu-0' }],
        },
        {
          pool_id: 'pool-v100', slug: 'pool-v100', name: 'V100 池', description: '', enabled: false,
          accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Volta', generation: 'Volta',
          sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
          compute_capabilities: [], max_gpus_per_node: 1, node_uuids: [],
          devices: [{ node_uuid: 'node-a', accelerator_id: 'gpu-1' }],
        },
      ],
    })
    await flushPromises()

    const createBtn = wrapper.findAll('button').find(button => button.text().trim() === '新建资源池')!
    await createBtn.trigger('click')
    await flushPromises()

    const nodeSelect = wrapper.get('select[aria-label="整机成员"]')
    const nodeOptionA = nodeSelect.get('option[value="node-a"]')
    expect(nodeOptionA.attributes('disabled')).toBeDefined()
    expect(nodeOptionA.text()).toContain('已分配至 A100 池、V100 池')

    const deviceSelect = wrapper.get('select[aria-label="指定 GPU 成员"]')
    const gpu0Option = deviceSelect.get('option[value="gpu-0"]')
    const gpu1Option = deviceSelect.get('option[value="gpu-1"]')
    expect(gpu0Option.attributes('disabled')).toBeDefined()
    expect(gpu0Option.text()).toContain('已分配至 A100 池')
    expect(gpu1Option.attributes('disabled')).toBeDefined()
    expect(gpu1Option.text()).toContain('已分配至 V100 池')

    const selectAllOnlineBtn = wrapper.findAll('button').find(btn => btn.text().includes('全选在线 GPU 节点'))!
    expect(selectAllOnlineBtn.attributes('disabled')).toBeDefined()
    expect(wrapper.find('.scheduler-gpu-pools__quick-chips').exists()).toBe(false)

    // 关闭新建，打开编辑 A100 池：自身 gpu-0 可编辑，V100 池的 gpu-1 仍禁用，整机 node-a 仍禁用
    await wrapper.findAll('button').find(btn => btn.text().trim() === '取消')!.trigger('click')
    await flushPromises()
    const editButtons = wrapper.findAll('button[aria-label="编辑"]')
    await editButtons[0].trigger('click')
    await flushPromises()

    const editNodeOptionA = wrapper.get('select[aria-label="整机成员"]').get('option[value="node-a"]')
    expect(editNodeOptionA.attributes('disabled')).toBeDefined()
    expect(editNodeOptionA.text()).toContain('已分配至 V100 池')

    const editDeviceSelect = wrapper.get('select[aria-label="指定 GPU 成员"]')
    expect(editDeviceSelect.get('option[value="gpu-0"]').attributes('disabled')).toBeUndefined()
    expect(editDeviceSelect.get('option[value="gpu-1"]').attributes('disabled')).toBeDefined()
    expect(editDeviceSelect.get('option[value="gpu-1"]').text()).toContain('已分配至 V100 池')
  })

  it('disables all individual GPUs on a node claimed by a whole-node pool, clears members on clone, and keeps selected unavailable members removable in edit mode', async () => {
    const { wrapper } = mountPage(true, {
      pools: [
        {
          pool_id: 'pool-whole', slug: 'pool-whole', name: '整机池', description: '', enabled: true,
          accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Ampere', generation: 'Ampere',
          sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
          compute_capabilities: [], max_gpus_per_node: 2, node_uuids: ['NODE-A', 'node-gone'],
          devices: [{ node_uuid: 'node-gone', accelerator_id: 'gpu-gone' }],
        },
      ],
    })
    await flushPromises()

    // 新建时整机池占用的 node-a 及其全部单卡（大小写/连字符归一化）均禁用
    await wrapper.findAll('button').find(btn => btn.text().trim() === '新建资源池')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('select[aria-label="整机成员"]').get('option[value="node-a"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('select[aria-label="指定 GPU 成员"]').get('option[value="gpu-0"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('select[aria-label="指定 GPU 成员"]').get('option[value="gpu-1"]').attributes('disabled')).toBeDefined()
    await wrapper.findAll('button').find(btn => btn.text().trim() === '取消')!.trigger('click')
    await flushPromises()

    // 克隆时清空成员（保存按钮应禁用，需重新选择未占用成员）
    await wrapper.get('button[aria-label="克隆"]').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('button').find(btn => btn.text().trim() === '保存')!.attributes('disabled')).toBeDefined()
    await wrapper.findAll('button').find(btn => btn.text().trim() === '取消')!.trigger('click')
    await flushPromises()

    // 编辑态下：NODE-A 归一回目录项 node-a（不产生幽灵“不可用节点”），且已选不可用节点 node-gone 在 item-props 中不禁用，确保可移除
    await wrapper.get('button[aria-label="编辑"]').trigger('click')
    await flushPromises()
    const editNodeSelect = wrapper.get('select[aria-label="整机成员"]')
    expect(editNodeSelect.find('option[value="NODE-A"]').exists()).toBe(false)
    expect(editNodeSelect.get('option[value="node-a"]').attributes('disabled')).toBeUndefined()
    expect(editNodeSelect.get('option[value="node-gone"]').attributes('disabled')).toBeUndefined()
  })

  it('warns on batch add/create when selected nodes are already assigned and blocks pool creation when management data failed to load', async () => {
    const notify = vi.fn()
    const post = vi.fn()
    const { wrapper } = mountPage(true, {
      notify,
      post,
      pools: [
        {
          pool_id: 'pool-a', slug: 'pool-a', name: 'Pool A', description: '', enabled: true,
          accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Ampere', generation: 'Ampere',
          sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
          compute_capabilities: [], max_gpus_per_node: 2, node_uuids: ['node-a'], devices: [],
        },
        {
          pool_id: 'pool-b', slug: 'pool-b', name: 'Pool B', description: '', enabled: true,
          accelerator_backend: 'cuda', vendor: 'NVIDIA', architecture: 'Ampere', generation: 'Ampere',
          sdk_family: 'cuda', min_sdk_version: '', min_compute_capability: '', sdk_versions: [],
          compute_capabilities: [], max_gpus_per_node: 0, node_uuids: [], devices: [],
        },
      ],
    })
    await flushPromises()

    const mobileCheckboxes = wrapper.findAll('.scheduler-gpu-pools__mobile-card input[type="checkbox"]')
    await mobileCheckboxes[0].setValue(true)
    await flushPromises()

    // 批量栏点击「新建资源池」：node-a 已被 Pool A 占用，应提示警告且不打开空编辑器
    const batchCreateBtn = wrapper.find('.scheduler-gpu-pools__batch-bar').findAll('button').find(btn => btn.text().includes('新建资源池'))!
    await batchCreateBtn.trigger('click')
    await flushPromises()
    expect(notify).toHaveBeenCalledWith(expect.stringContaining('分配至其他资源池'), 'warning')
    expect(wrapper.find('input[aria-label="资源池标识"]').exists()).toBe(false)

    // 批量加入 Pool B：node-a 已被 Pool A 占用，应提示警告且不发起 upsert 请求
    const batchAddBtn = wrapper.find('.scheduler-gpu-pools__batch-bar').findAll('button').find(btn => btn.text().includes('批量加入资源池'))!
    await batchAddBtn.trigger('click')
    await flushPromises()
    await wrapper.get('select[aria-label="选择目标资源池"]').setValue('pool-b')
    await wrapper.findAll('button').find(btn => btn.text().trim() === '保存')!.trigger('click')
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(notify).toHaveBeenCalledWith(expect.stringContaining('分配至其他资源池'), 'warning')

    // managementError 时禁用新建资源池按钮
    const failed = mountPage(true, { failManagement: true })
    await flushPromises()
    const headerCreateBtn = failed.wrapper.findAll('button').find(btn => btn.text().trim() === '新建资源池')!
    expect(headerCreateBtn.attributes('disabled')).toBeDefined()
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
