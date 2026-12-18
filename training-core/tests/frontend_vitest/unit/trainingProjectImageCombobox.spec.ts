import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'

const io = vi.hoisted(() => ({
  get: vi.fn(),
}))

vi.mock('@plugin/composables/useTrainingApi.ts', () => ({
  useTrainingApi: () => ({
    httpClient: {},
    apiCall: async (request: (client: { get: typeof io.get }) => Promise<unknown>) => {
      const response = await request({ get: io.get }) as { status?: number; data?: unknown }
      return response?.status === 1 ? response.data : response
    },
  }),
}))

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({
    t: (key: string, fallback?: string) => fallback || key,
  }),
}))

import TrainingProjectFormDialog from '../../../frontend/TrainingProjectFormDialog.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

const vuetify = createVuetify({ components })

const VDialogStub = {
  props: ['modelValue'],
  emits: ['update:modelValue'],
  template: '<div v-if="modelValue"><slot /></div>',
}

function defaultForm() {
  return {
    name: '',
    slug: '',
    pool_total_gpu_hours: '0',
    agent_auto_approve_threshold_gpu_hours: '',
    default_image: '',
    group_id: '',
    description: '',
  }
}

function mountHarness() {
  const Harness = defineComponent({
    components: { TrainingProjectFormDialog },
    setup() {
      const open = ref(true)
      const form = ref(defaultForm())
      const submitting = ref(false)
      return { open, form, submitting }
    },
    template: `
      <TrainingProjectFormDialog
        v-model="open"
        v-model:form="form"
        :submitting="submitting"
      />
    `,
  })
  const wrapper = mount(Harness, {
    attachTo: document.body,
    global: {
      plugins: [vuetify],
      stubs: { VDialog: VDialogStub },
    },
  })
  return { wrapper }
}

interface ImageOption {
  title: string
  value: string
  props?: { subtitle: string }
}

describe('TrainingProjectFormDialog default image combobox', () => {
  it('selects a published image without leaking its display label into default_image', async () => {
    io.get.mockResolvedValue({
      status: 1,
      data: {
        list: [{
          id: 'image-1',
          name: 'pytorch',
          repository: 'pytorch/pytorch',
          tag: '2.0',
          architecture: 'x86_64',
          push_reference: 'registry.local/pytorch/pytorch:2.0',
        }],
      },
    })
    const { wrapper } = mountHarness()
    await flushPromises()

    const combobox = wrapper.findComponent({ name: 'VCombobox' })
    expect(combobox.exists()).toBe(true)
    expect(io.get).toHaveBeenCalledWith('/api/plugins/training-core/container-images?limit=100')
    expect(combobox.props('itemValue')).toBe('value')
    expect(combobox.props('returnObject')).toBe(false)
    const options: ImageOption[] = [{
      title: 'registry.local/pytorch/pytorch:2.0',
      value: 'registry.local/pytorch/pytorch:2.0',
      props: { subtitle: 'x86_64' },
    }]
    expect(combobox.props('items')).toEqual(options)

    const input = wrapper.get('[data-test="training-project-image"] input')
    await input.trigger('keydown', { key: 'ArrowDown' })
    await flushPromises()
    const items = Array.from(document.querySelectorAll('.v-list-item'))
    const option = items.find(item => item.textContent?.includes('registry.local/pytorch/pytorch:2.0'))
    expect(option).toBeTruthy()
    ;(option as HTMLElement).click()
    await flushPromises()

    const state = wrapper.vm as unknown as { form: { default_image: string } }
    expect(state.form.default_image).toBe('registry.local/pytorch/pytorch:2.0')

    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(state.form.default_image).toBe('registry.local/pytorch/pytorch:2.0')

    await input.setValue('custom/private:tag')
    await flushPromises()
    expect(state.form.default_image).toBe('custom/private:tag')

    wrapper.unmount()
  })

  it('shows a loading placeholder instead of an empty catalog while the request is pending', async () => {
    let resolveCatalog: (value: unknown) => void = () => {}
    io.get.mockReturnValue(new Promise(resolve => {
      resolveCatalog = resolve
    }))
    const { wrapper } = mountHarness()
    await flushPromises()

    const combobox = wrapper.findComponent({ name: 'VCombobox' })
    expect(combobox.props('noDataText')).toBe('加载中...')

    resolveCatalog({ status: 1, data: { list: [] } })
    await flushPromises()
    expect(combobox.props('noDataText')).toBe('暂无已发布镜像，可直接输入镜像引用')

    wrapper.unmount()
  })

  it('reports a load failure instead of an empty catalog when the request fails', async () => {
    io.get.mockRejectedValue(new Error('catalog unavailable'))
    const { wrapper } = mountHarness()
    await flushPromises()

    const combobox = wrapper.findComponent({ name: 'VCombobox' })
    expect(combobox.props('noDataText')).toBe('镜像目录加载失败，可直接输入镜像引用')
    expect(wrapper.text()).toContain('镜像目录加载失败，可直接输入镜像引用')

    wrapper.unmount()
  })
})
