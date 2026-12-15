import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import PipelineStepConfigPanel from '../../../frontend/components/PipelineStepConfigPanel.vue'
import type { PipelineStep } from '../../../frontend/types/pipeline.ts'

describe('pipeline environment selection', () => {
  it('omits a cleared optional environment reference instead of submitting null', async () => {
    const wrapper = mount(PipelineStepConfigPanel, {
      props: {
        modelValue: { step_id: 'step-1', step_key: 'train', name: 'Train', description: '', retry_limit: 0, order_index: 0, job_spec_json: { env_preset_version_id: 'env-1', entrypoint: 'train.py' } },
        contracts: [], environmentOptions: [], codeSnapshotOptions: [], datasetOptions: [], secretOptions: [], gpuVendors: [], gpuMaximum: 1,
        loadingReferences: false, loadingCapacity: false, canWrite: true,
      },
      global: {
        provide: { pluginSDK: { i18n: (key: string) => key } },
        stubs: {
          VTabs: { template: '<div><slot /></div>' }, VTab: true, VWindow: { template: '<div><slot /></div>' }, VWindowItem: { template: '<div><slot /></div>' },
          VTextField: { inheritAttrs: false, template: '<input />' }, VTextarea: { inheritAttrs: false, template: '<textarea />' },
          VSelect: { name: 'VSelect', props: ['label', 'items', 'modelValue'], template: '<div />' }, VAutocomplete: true,
          VAlert: true, VIcon: true, VChip: true, VBtn: true, VRow: true, VCol: true,
        },
      },
    })
    const selector = wrapper.findAllComponents({ name: 'VSelect' }).find(component => component.props('label') === 'training_core.pipelines.editor.environment')
    expect(selector).toBeDefined()
    selector?.vm.$emit('update:modelValue', null)
    const emitted = wrapper.emitted('update:modelValue')?.[0]?.[0] as PipelineStep | undefined
    expect(emitted?.job_spec_json).toEqual({ entrypoint: 'train.py' })
    await wrapper.setProps({
      gpuVendors: [{ id: 'NVIDIA', label: 'NVIDIA (2)' }],
      modelValue: { ...wrapper.props('modelValue'), job_spec_json: { gpu_request: { vendor: 'nvidia', count: 1, min_memory_gb: 0 } } },
    })
    const vendor = wrapper.findAllComponents({ name: 'VSelect' }).find(component => component.props('label') === 'training_core.pipelines.editor.gpuVendor')
    expect(vendor?.props('items')).toEqual([{ id: 'nvidia', label: 'NVIDIA (2)' }])
    expect(vendor?.props('modelValue')).toBe('nvidia')
    wrapper.unmount()
  })
})
