import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import TrainingJobSubmit from '@plugin/TrainingJobSubmit.vue'

const Select = defineComponent({
  props: ['modelValue', 'items', 'label'],
  emits: ['update:modelValue'],
  template: '<select :aria-label="label" @change="$emit(\'update:modelValue\', $event.target.value)"><option v-for="item in items" :key="item.id || item.value" :value="item.id || item.value">{{ item.label || item.name }}</option></select>',
})
const Field = defineComponent({
  props: ['modelValue', 'label', 'ariaLabel'], emits: ['update:modelValue'],
  template: '<input :aria-label="ariaLabel || label" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
})
const slot = { template: '<div><slot /><slot name="title" /><slot name="text" /></div>' }

async function setup(post: ReturnType<typeof vi.fn>, firstVersions?: Promise<unknown>, capacity?: unknown) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/plugins/training-core/projects', component: { template: '<div />' } },
    { path: '/plugins/training-core/projects/:projectId', component: { template: '<div />' } },
    { path: '/plugins/training-core/experiments/:experimentId', component: { template: '<div />' } },
    { path: '/experiments/:experimentId/submit', component: TrainingJobSubmit },
    { path: '/plugins/training-core/jobs/:jobId', component: { template: '<div />' } },
  ] })
  await router.push('/experiments/experiment-1/submit')
  const get = vi.fn(async (url: string) => {
    let data: unknown = { list: [] }
    if (url.endsWith('/experiments/experiment-1')) data = { id: 'experiment-1', project_id: 'project-1' }
    else if (url.endsWith('/projects/project-1')) data = { id: 'project-1', name: '训练项目' }
    else if (url.endsWith('/code-snapshots')) data = { list: [{ id: 'snapshot-1', source_kind: 'upload', content_hash: 'aa', status: 'ready' }] }
    else if (url.includes('/code-repositories') && url.includes('/branches')) data = { list: [{ name: 'main' }] }
    else if (url.includes('/code-repositories') && url.includes('/commits')) data = { list: [{ sha: 'a'.repeat(40), subject: 'Current commit' }] }
    else if (url.includes('/code-repositories')) data = { list: [{ id: 'repo-1', managed: true, can_browse_refs: true, default_branch: 'main', url: 'ssh://git@example.com/repo' }] }
    else if (url.endsWith('/env-presets')) data = { list: [{ id: 'preset-1', name: 'PyTorch' }, { id: 'preset-2', name: 'CPU' }] }
    else if (url.endsWith('/env-presets/preset-1/versions')) data = firstVersions ? await firstVersions : { list: [{ id: 'version-1', version: 1 }] }
    else if (url.endsWith('/env-presets/preset-2/versions')) data = { list: [{ id: 'version-2', version: 2 }] }
    else if (url.includes('cluster-capacity')) data = capacity ?? {
      total_gpus_by_vendor: { NVIDIA: 1 }, free_gpus_by_vendor: { NVIDIA: 1 }, total_gpus: 1, free_gpus_total: 1, by_node: [],
    }
    return { status: 1, data }
  })
  const wrapper = mount(TrainingJobSubmit, { global: {
    plugins: [router], provide: { httpClient: { get, post }, pluginFrontendHost: { notify: vi.fn() } },
    stubs: {
      VContainer: slot, VCard: slot, VCardText: slot, VCardTitle: slot, VRow: slot, VCol: slot,
      VAlert: slot, VExpansionPanels: slot, VExpansionPanel: slot, VExpansionPanelTitle: slot,
      VExpansionPanelText: slot, VBtnToggle: slot, VSwitch: true, VIcon: true, VChip: slot, VDivider: true,
      VSkeletonLoader: true,
      VForm: { template: '<form><slot /></form>' },
      VBtn: { props: ['disabled', 'type'], template: '<button :type="type || \'button\'" :disabled="disabled"><slot /></button>' },
      // 禁用按钮的阻塞原因用 v-tooltip 呈现；测试环境没有 Vuetify 实例，
      // 用透传 slot 的 stub 保持模板可渲染。
      VTooltip: { props: ['disabled'], template: '<div class="v-tooltip-stub" :data-disabled="String(Boolean(disabled))"><slot name="activator" :props="{}" /><slot /></div>' },
      VTextField: Field, VTextarea: Field, PluginCodeEditor: Field, VSelect: Select, VAutocomplete: Select,
      JobResourceSelector: true, JobSubmitSummary: true, KeyValueEditor: true,
      // 「按分支与提交选择」是独立对话框，本 spec 只覆盖提交意图与表单，
      // 内部依赖真实 Vuetify 对话框不在此渲染。
    },
  } })
  await flushPromises()
  await wrapper.get('select[aria-label="环境预设"]').setValue('preset-1')
  await flushPromises()
  return wrapper
}

afterEach(() => { vi.useRealTimers() })

describe('TrainingJobSubmit submission intent', () => {
  it('submits an eligible P4 job even when every matching card is busy', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'queued-job', state: 'queued' } })
    const wrapper = await setup(post, undefined, {
      total_gpus_by_vendor: { NVIDIA: 1 }, free_gpus_by_vendor: { NVIDIA: 0 }, total_gpus: 1, free_gpus_total: 0,
      by_node: [{ node_uuid: 'p4-node', devices: [{ vendor: 'NVIDIA', model: 'Tesla P4', memory_gb: 7.5, busy: true }] }],
    })
    expect(wrapper.get('button.training-job-submit__actions-submit').attributes('disabled')).toBeUndefined()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][1].gpu_request).toMatchObject({ count: 1, vendor: 'NVIDIA', kind: 'gpu' })
    wrapper.unmount()
  })

  it('allows a P4 GPU task with CPU model only and leaves the numeric compute limits automatic', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'model-job', state: 'queued' } })
    const wrapper = await setup(post, undefined, {
      total_gpus_by_vendor: { NVIDIA: 1 }, free_gpus_by_vendor: { NVIDIA: 1 }, total_gpus: 1, free_gpus_total: 1,
      by_node: [{ node_uuid: 'p4-node', cpu_model: 'x86_64', cpu_count: 16, memory_bytes: 64 * 1024 ** 3,
        free_cpu_count: 16, free_memory_bytes: 64 * 1024 ** 3,
        devices: [{ vendor: 'NVIDIA', model: 'Tesla P4', memory_gb: 7.5, busy: false }] }],
    })
    await wrapper.get('input[name="storage_gib"]').setValue('35')
    const selector = wrapper.findComponent({ name: 'JobResourceSelector' })
    selector.vm.$emit('update:modelValue', { kind: 'gpu', vendor: 'NVIDIA', gpuModel: 'Tesla P4', gpuCount: 1, minMemoryGb: 0, cpuModel: 'x86_64' })
    await flushPromises()
    const summary = wrapper.findComponent({ name: 'JobSubmitSummary' })
    expect(summary.props('resourceInvalid')).toBe(false)
    expect(summary.props('blockers')).not.toContain('无法读取集群资源，请稍后重试')
    expect(wrapper.get('button.training-job-submit__actions-submit').attributes('disabled')).toBeUndefined()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][1].node_constraint).toEqual({ storage_gib: 35, compute: { cpu_model: 'x86_64' } })
    wrapper.unmount()
  })

  it('submits architecture and real CPU model as separate constraints', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'arch-job', state: 'queued' } })
    const wrapper = await setup(post, undefined, {
      total_gpus_by_vendor: { NVIDIA: 1 }, free_gpus_by_vendor: { NVIDIA: 1 }, total_gpus: 1, free_gpus_total: 1,
      by_node: [{ node_uuid: 'p4-node', cpu_architecture: 'x86_64', cpu_model: 'Intel Xeon Gold 5218', cpu_count: 16,
        memory_bytes: 64 * 1024 ** 3, free_cpu_count: 16, free_memory_bytes: 64 * 1024 ** 3,
        devices: [{ vendor: 'NVIDIA', model: 'Tesla P4', memory_gb: 7.5, busy: false }] }],
    })
    wrapper.findComponent({ name: 'JobResourceSelector' }).vm.$emit('update:modelValue', {
      kind: 'gpu', vendor: 'NVIDIA', gpuModel: 'Tesla P4', gpuCount: 1, minMemoryGb: 0,
      cpuArchitecture: 'x86_64', cpuModel: 'Intel Xeon Gold 5218',
    })
    await flushPromises()
    expect(wrapper.get('button.training-job-submit__actions-submit').attributes('disabled')).toBeUndefined()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post.mock.calls[0][1].node_constraint).toEqual({ compute: { cpu_architecture: 'x86_64', cpu_model: 'Intel Xeon Gold 5218' } })
    wrapper.unmount()
  })

  it.each([
    { selection: { kind: 'cpu', vendor: 'cpu', gpuCount: 1, minMemoryGb: 0 }, expected: undefined },
    { selection: { kind: 'cpu', vendor: 'cpu', gpuCount: 1, minMemoryGb: 0, cpuArchitecture: 'x86_64' }, expected: { compute: { cpu_architecture: 'x86_64' } } },
    { selection: { kind: 'cpu', vendor: 'cpu', gpuCount: 1, minMemoryGb: 0, cpuCores: 4, memoryGib: 8, cpuModel: 'Intel Xeon', cpuArchitecture: 'x86_64' },
      expected: { compute: { cpu_cores: 4, memory_gib: 8, cpu_model: 'Intel Xeon', cpu_architecture: 'x86_64' } } },
    { selection: { kind: 'gpu', vendor: 'NVIDIA', gpuModel: 'Tesla P4', gpuCount: 1, minMemoryGb: 0, cpuCores: 4, memoryGib: 8 },
      expected: { compute: { cpu_cores: 4, memory_gib: 8 } } },
  ])('preserves the compute contract for $selection', async ({ selection, expected }) => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'compute-job', state: 'queued' } })
    const wrapper = await setup(post, undefined, {
      total_gpus_by_vendor: { NVIDIA: 1 }, free_gpus_by_vendor: { NVIDIA: 1 }, total_gpus: 1, free_gpus_total: 1, cpu_nodes: 1,
      by_node: [{ node_uuid: 'compute-node', cpu_architecture: 'x86_64', cpu_model: 'Intel Xeon', cpu_count: 16,
        memory_bytes: 64 * 1024 ** 3, free_cpu_count: 16, free_memory_bytes: 64 * 1024 ** 3,
        devices: [{ vendor: 'NVIDIA', model: 'Tesla P4', memory_gb: 7.5, busy: false }] }],
    })
    wrapper.findComponent({ name: 'JobResourceSelector' }).vm.$emit('update:modelValue', selection)
    await flushPromises()
    expect(wrapper.get('button.training-job-submit__actions-submit').attributes('disabled')).toBeUndefined()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][1].gpu_request).toMatchObject({ count: 1, kind: selection.kind, vendor: selection.vendor, min_memory_gb: 0 })
    expect(post.mock.calls[0][1].node_constraint).toEqual(expected)
    wrapper.unmount()
  })

  it('reports an incomplete explicit resource pair as validation rather than a capacity fetch failure', async () => {
    const post = vi.fn()
    const wrapper = await setup(post, undefined, {
      total_gpus_by_vendor: { NVIDIA: 1 }, free_gpus_by_vendor: { NVIDIA: 1 }, total_gpus: 1, free_gpus_total: 1,
      by_node: [{ node_uuid: 'p4-node', cpu_model: 'x86_64', cpu_count: 16, memory_bytes: 64 * 1024 ** 3,
        free_cpu_count: 16, free_memory_bytes: 64 * 1024 ** 3,
        devices: [{ vendor: 'NVIDIA', model: 'Tesla P4', memory_gb: 7.5, busy: false }] }],
    })
    wrapper.findComponent({ name: 'JobResourceSelector' }).vm.$emit('update:modelValue', {
      kind: 'gpu', vendor: 'NVIDIA', gpuModel: 'Tesla P4', gpuCount: 1, minMemoryGb: 0, cpuModel: 'x86_64', cpuCores: 4,
    })
    await flushPromises()
    expect(wrapper.find('.training-job-submit__actions-blockers').text()).toContain('vCPU')
    expect(wrapper.find('.training-job-submit__actions-blockers').text()).not.toContain('无法读取集群资源')
    expect(wrapper.get('button.training-job-submit__actions-submit').attributes('disabled')).toBeDefined()
    await wrapper.get('form').trigger('submit')
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('still rejects submission when the project has no matching GPU inventory', async () => {
    const post = vi.fn()
    const wrapper = await setup(post, undefined, {
      total_gpus_by_vendor: {}, free_gpus_by_vendor: {}, total_gpus: 0, free_gpus_total: 0, by_node: [],
    })
    expect(wrapper.get('button.training-job-submit__actions-submit').attributes('disabled')).toBeDefined()
    await wrapper.get('form').trigger('submit')
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('blocks a building venv even on form submission', async () => {
    const post = vi.fn()
    const wrapper = await setup(post, Promise.resolve({ list: [
      { id: 'version-1', version: 1, kind: 'venv', wheelhouse: { status: 'building' } },
    ] }))
    expect(wrapper.text()).toContain('正在构建环境依赖')
    await wrapper.get('form').trigger('submit')
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('ignores a late version list from the previous preset', async () => {
    let resolve!: (data: unknown) => void
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post, new Promise(done => { resolve = done }))
    await wrapper.get('select[aria-label="环境预设"]').setValue('preset-2')
    await flushPromises()
    resolve({ list: [{ id: 'version-1', version: 1 }] })
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    expect(post.mock.calls[0][1].env_preset_version_id).toBe('version-2')
    wrapper.unmount()
  })

  it('leaves the submit route immediately after acceptance and ignores repeat submission', async () => {
    vi.useFakeTimers()
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    const first = post.mock.calls[0][1]
    expect(first.entrypoint).toBe('python train.py')
    expect(first.idempotency_key).toMatch(/^ui-job-[0-9a-f-]{36}$/)
    expect(first).not.toHaveProperty('code_snapshot_id')
    wrapper.unmount()
  })

  it('never offers an uploaded snapshot as a selectable new-task code source', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post)
    expect(wrapper.get('select[name="code_version"]').findAll('option').map(option => option.element.value)).toEqual(['', 'git:repo-1'])
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post.mock.calls[0][1]).not.toHaveProperty('code_snapshot_id')
    wrapper.unmount()
  })

  it('pins a selected Git commit and retries internal preparation with the same intent', async () => {
    vi.useFakeTimers()
    const post = vi.fn()
      .mockRejectedValueOnce({ response: { status: 409, data: { code: 'training.code.preparing' } } })
      .mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post)
    await wrapper.get('select[name="code_version"]').setValue('git:repo-1')
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1500)
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    const first = post.mock.calls[0][1], second = post.mock.calls[1][1]
    expect(first.code_git_ref).toEqual({ repository_id: 'repo-1', commit_sha: 'a'.repeat(40) })
    expect(first).not.toHaveProperty('code_snapshot_id')
    expect(second).toEqual(first)
    wrapper.unmount()
  })

  it('retries a failed request with the same key and changes it only when the payload changes', async () => {
    const post = vi.fn().mockRejectedValue(new Error('连接中断'))
    const wrapper = await setup(post)
    for (let attempt = 0; attempt < 2; attempt++) {
      await wrapper.get('form').trigger('submit')
      await flushPromises()
    }
    expect(post).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('连接中断')
    expect(post.mock.calls[0][1].idempotency_key).toBe(post.mock.calls[1][1].idempotency_key)
    await wrapper.get('textarea[aria-label="入口命令"]').setValue('other.py')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post.mock.calls[2][1].idempotency_key).not.toBe(post.mock.calls[0][1].idempotency_key)
    wrapper.unmount()
  })

  it('does not send another request while the previous submission is pending', async () => {
    let resolve!: (value: unknown) => void
    const post = vi.fn(() => new Promise(done => { resolve = done }))
    const wrapper = await setup(post)
    await wrapper.get('form').trigger('submit')
    await wrapper.get('form').trigger('submit')
    expect(post).toHaveBeenCalledTimes(1)
    resolve({ status: 1, data: { job_id: 'job-1' } })
    await flushPromises()
    wrapper.unmount()
  })

  it('submits a fractional-hour runtime exactly and rejects invalid limits', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post)
    const runtime = wrapper.get('input[aria-label="最大运行时长"]')
    await runtime.setValue('0')
    await wrapper.get('form').trigger('submit')
    expect(post).not.toHaveBeenCalled()
    await runtime.setValue('0.25')
    await flushPromises()
    expect(wrapper.findComponent({ name: 'JobSubmitSummary' }).props('runtimeLabel')).toBe('0.25 小时')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post.mock.calls[0][1].max_runtime_seconds).toBe(900)
    wrapper.unmount()
  })

  it('provides clickable breadcrumbs and complete runtime unit toggle options', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post)
    const crumbs = wrapper.findAll('button.training-job-submit__crumb-link')
    expect(crumbs).toHaveLength(3)
    const runtimeButtons = wrapper.findAll('.training-job-submit__runtime-toggle button')
    expect(runtimeButtons.map(button => button.text().trim())).toEqual(['小时', '天', '不限'])
    await crumbs[1].trigger('click')
    await flushPromises()
    expect(wrapper.vm.$route.path).toBe('/plugins/training-core/projects/project-1')
    wrapper.unmount()
  })

  it('U-37: displays visible submit blockers when required fields are empty and passes them to JobSubmitSummary', async () => {
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post)
    // 清空入口命令，验证未满足条件时的可见阻塞说明与禁用按钮
    await wrapper.get('textarea[aria-label="入口命令"]').setValue('')
    await flushPromises()

    const submitBtn = wrapper.get('button.training-job-submit__actions-submit')
    expect(submitBtn.attributes('disabled')).toBeDefined()
    const inlineBlockers = wrapper.find('.training-job-submit__actions-blockers')
    expect(inlineBlockers.exists()).toBe(true)
    expect(inlineBlockers.text()).toContain('请填写入口命令')
    const tooltipBlockers = wrapper.find('.training-job-submit__blocker-list')
    expect(tooltipBlockers.text()).toContain('请填写入口命令')
    const summaryStub = wrapper.findComponent({ name: 'JobSubmitSummary' })
    expect(summaryStub.props('ready')).toBe(false)
    expect(summaryStub.props('blockers')).toContain('请填写入口命令')
    wrapper.unmount()
  })

  it('U-37: preserves user inputs when job submission fails', async () => {
    const post = vi.fn().mockRejectedValue(new Error('后端配额不足'))
    const wrapper = await setup(post)
    const nameInput = wrapper.get('input[aria-label="任务名称（可选）"]')
    const entryInput = wrapper.get('textarea[aria-label="入口命令"]')
    await nameInput.setValue('exp-run-preserve')
    await entryInput.setValue('train_custom.py --epochs 3')
    await flushPromises()

    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('后端配额不足')
    expect((nameInput.element as HTMLInputElement).value).toBe('exp-run-preserve')
    expect((entryInput.element as HTMLInputElement).value).toBe('train_custom.py --epochs 3')
    wrapper.unmount()
  })
})
