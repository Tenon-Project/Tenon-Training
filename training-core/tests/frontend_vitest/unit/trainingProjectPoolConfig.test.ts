import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import TrainingProjectPoolConfig from '@plugin/TrainingProjectPoolConfig.vue'

const stubs = {
  VAlert: { template: '<aside><slot /></aside>' },
  VBtn: {
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button type="button" :disabled="disabled || loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<main><slot /></main>' },
  VCardTitle: { template: '<h3><slot /></h3>' },
  VCheckbox: {
    props: ['modelValue', 'disabled'],
    emits: ['update:modelValue'],
    template: '<label><input type="checkbox" :checked="modelValue" :disabled="disabled" @change="$emit(\'update:modelValue\', $event.target.checked)" /><slot name="label" /></label>',
  },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue"><slot /></div>',
  },
  VDivider: { template: '<hr />' },
  VSpacer: { template: '<span />' },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled', 'error', 'errorMessages'],
    emits: ['update:modelValue'],
    template: '<div><input v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" /><span v-if="error">{{ errorMessages }}</span></div>',
  },
}

function createProject(overrides: Record<string, unknown> = {}) {
  return {
    id: 101,
    pool_total_gpu_hours: '780',
    pool_used_gpu_hours: 620,
    pool_reserved_gpu_hours: 300,
    pool_remaining_gpu_hours: -140,
    over_committed: false,
    budget_source_username: 'training_admin',
    ...overrides,
  }
}

function findButtonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().trim() === text)
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

function mountConfig(options: {
  project?: Record<string, unknown>
  preview?: Record<string, unknown>
  updateReject?: unknown
} = {}) {
  const project = createProject(options.project)
  const notify = vi.fn()
  const post = vi.fn(async (url: string, body: Record<string, unknown>) => {
    if (url.endsWith('/pool/preview')) {
      return {
        status: 1,
        data: options.preview || {
          project_id: '101',
          previous_pool_total_gpu_hours: '780',
          new_pool_total_gpu_hours: String(body.pool_total_gpu_hours),
          pool_used_gpu_hours: 620,
          pool_reserved_gpu_hours: 300,
          pool_committed_gpu_hours: 920,
          pool_remaining_after_gpu_hours: Number(body.pool_total_gpu_hours) - 920,
          current_over_committed: false,
          will_be_over_committed: Number(body.pool_total_gpu_hours) < 920,
          budget_source_user_id: 1,
          user_pool_unlimited: true,
          user_pool_remaining_gpu_hours: null,
          inflight_reserved_gpu_hours: 300,
          would_affect_inflight_budget_consistency: Number(body.pool_total_gpu_hours) < 920,
          would_be_rejected: Number(body.pool_total_gpu_hours) < 920,
          minimum_safe_pool_total_gpu_hours: 920,
        },
      }
    }
    if (url.endsWith('/pool/update')) {
      if (options.updateReject) throw options.updateReject
      return { status: 1, data: { ...project, pool_total_gpu_hours: String(body.pool_total_gpu_hours) } }
    }
    return { status: 1, data: {} }
  })

  const wrapper = mount(TrainingProjectPoolConfig, {
    props: { project, canConfigureQuota: true },
    global: {
      provide: {
        httpClient: { post },
        pluginFrontendHost: { notify },
      },
      stubs,
    },
  })

  return { wrapper, post, notify }
}

async function runPreviewDebounce() {
  await vi.advanceTimersByTimeAsync(350)
  await flushPromises()
}

describe('TrainingProjectPoolConfig', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('输入有效配额后，忽略先前预览的晚到拒绝', async () => {
    const { wrapper, post } = mountConfig()
    let finishOld!: (result: Awaited<ReturnType<typeof post>>) => void
    post.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
    const input = wrapper.find('input[type="number"]')
    await input.setValue('500')
    await runPreviewDebounce()
    await input.setValue('1000')
    await runPreviewDebounce()

    const current = await post.mock.results[1].value
    finishOld({ status: 1, data: { ...current.data, would_be_rejected: true } })
    await flushPromises()
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('renders over-commit warning and validates required fields', async () => {
    const { wrapper } = mountConfig()

    expect(wrapper.text()).toContain('资源池配置')
    expect(wrapper.text()).toContain('新配额低于已使用 + 预留（920 GPU·h）')
    expect(wrapper.find('section.training-pool-config').exists()).toBe(true)
    expect(wrapper.find('.training-pool-config[variant]').exists()).toBe(false)

    await wrapper.find('input[type="number"]').setValue('')
    expect(wrapper.text()).toContain('配额必填')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()

    await wrapper.find('input[type="number"]').setValue('-1')
    expect(wrapper.text()).toContain('配额不能为负')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
  })

  it('切换项目后不沿用原项目的确认弹窗或保存结果', async () => {
    const { wrapper, post, notify } = mountConfig()
    await wrapper.get('input[type="number"]').setValue('930')
    await runPreviewDebounce()
    let finish!: (result: Awaited<ReturnType<typeof post>>) => void
    post.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    await findButtonByText(wrapper, '保存').trigger('click')
    await findButtonByText(wrapper, '确认').trigger('click')
    await wrapper.setProps({ project: createProject({ id: 102, pool_total_gpu_hours: '1200' }) })
    expect(wrapper.text()).not.toContain('确认调整')
    finish({ status: 1, data: createProject({ pool_total_gpu_hours: '930' }) })
    await flushPromises()
    expect(wrapper.emitted('updated')).toBeUndefined()
    expect(notify).not.toHaveBeenCalled()
    expect((wrapper.get('input[type="number"]').element as HTMLInputElement).value).toBe('1200')
    wrapper.unmount()
  })

  it('saves through the existing update endpoint and clears dirty state', async () => {
    const { wrapper, post, notify } = mountConfig()

    await wrapper.find('input[type="number"]').setValue('930')
    await runPreviewDebounce()
    await findButtonByText(wrapper, '保存').trigger('click')
    await findButtonByText(wrapper, '确认').trigger('click')
    await flushPromises()

    expect(post).toHaveBeenNthCalledWith(2, '/api/plugins/training-core/projects/101/pool/update', {
      pool_total_gpu_hours: '930',
    })
    expect(notify).toHaveBeenCalledWith('配额已更新（已审计）', 'success')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
  })

  it('fails closed when a change would break in-flight budget consistency', async () => {
    const { wrapper } = mountConfig({
      preview: {
        project_id: '101',
        previous_pool_total_gpu_hours: '780',
        new_pool_total_gpu_hours: '700',
        pool_used_gpu_hours: 620,
        pool_reserved_gpu_hours: 300,
        pool_committed_gpu_hours: 920,
        pool_remaining_after_gpu_hours: -220,
        current_over_committed: false,
        will_be_over_committed: true,
        budget_source_user_id: 1,
        user_pool_unlimited: true,
        user_pool_remaining_gpu_hours: null,
        inflight_reserved_gpu_hours: 300,
        would_affect_inflight_budget_consistency: true,
        would_be_rejected: true,
        minimum_safe_pool_total_gpu_hours: 920,
      },
    })

    await wrapper.find('input[type="number"]').setValue('700')
    await runPreviewDebounce()

    expect(wrapper.text()).toContain('后端会拒绝保存')
    expect(wrapper.text()).toContain('至少 920 GPU·h')
    expect(findButtonByText(wrapper, '保存').attributes('disabled')).toBeDefined()
    expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
  })
})
