import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import TrainingJobSubmit from '../../../frontend/TrainingJobSubmit.vue'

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

async function setup(post: ReturnType<typeof vi.fn>) {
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
    else if (url.endsWith('/env-presets')) data = { list: [{ id: 'preset-1', name: 'PyTorch' }] }
    else if (url.endsWith('/env-presets/preset-1/versions')) data = { list: [{ id: 'version-1', version: 1 }] }
    else if (url.includes('/code-snapshots')) data = { list: [{ id: 'abcdef01-0000-4000-8000-000000000001', source_kind: 'upload', status: 'ready' }] }
    else if (url.includes('cluster-capacity')) data = {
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
      VForm: { template: '<form><slot /></form>' },
      VBtn: { template: '<button type="button"><slot /></button>' },
      // 禁用按钮的阻塞原因用 v-tooltip 呈现；测试环境没有 Vuetify 实例，
      // 用透传 slot 的 stub 保持模板可渲染。
      VTooltip: slot,
      VTextField: Field, VTextarea: Field, PluginCodeEditor: Field, VSelect: Select, VAutocomplete: Select,
      JobResourceSelector: true, JobSubmitSummary: true, KeyValueEditor: true,
      // 「按分支与提交选择」是独立对话框，本 spec 只覆盖提交意图与表单，
      // 内部依赖真实 Vuetify 对话框不在此渲染。
      CodeCommitPickerDialog: true,
    },
  } })
  await flushPromises()
  await wrapper.get('select[aria-label="环境预设"]').setValue('preset-1')
  await flushPromises()
  return wrapper
}

afterEach(() => { vi.useRealTimers() })

describe('TrainingJobSubmit submission intent', () => {
  it('reuses the accepted intent before navigation instead of creating another job', async () => {
    vi.useFakeTimers()
    const post = vi.fn().mockResolvedValue({ status: 1, data: { job_id: 'job-1' } })
    const wrapper = await setup(post)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledTimes(2)
    const first = post.mock.calls[0][1]
    expect(first.idempotency_key).toMatch(/^ui-job-[0-9a-f-]{36}$/)
    expect(post.mock.calls[1][1].idempotency_key).toBe(first.idempotency_key)
    expect(first.code_snapshot_id).toBe('abcdef01-0000-4000-8000-000000000001')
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
    await wrapper.get('input[aria-label="入口命令"]').setValue('other.py')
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
})
