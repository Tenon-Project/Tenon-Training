import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import TrainingPipelineEditor from '../../../frontend/TrainingPipelineEditor.vue'
import locale from '../../../frontend/i18n/zh-CN.json'

function translate(key: string): string {
  let value: unknown = locale
  for (const part of key.split('.')) {
    value = value && typeof value === 'object' ? (value as Record<string, unknown>)[part] : undefined
  }
  return typeof value === 'string' ? value : key
}

async function loadFailedEditor(status: number) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div />' } }] })
  await router.push('/')
  await router.isReady()
  const wrapper = mount(TrainingPipelineEditor, {
    props: { pipelineId: '148ea8d2-07c0-476a-931d-d207c10ed8b0' },
    global: {
      plugins: [router],
      provide: {
        httpClient: { get: vi.fn().mockRejectedValue({ response: { status } }) },
        pluginSDK: { i18n: translate },
        pluginFrontendHost: { hasPermission: () => false },
      },
      stubs: {
        VContainer: { template: '<main><slot /></main>' },
        VIcon: true,
        VProgressCircular: true,
        VSkeletonLoader: true,
        VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
        VBtn: { emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' },
      },
    },
  })
  await flushPromises()
  return wrapper
}

describe('pipeline editor load failure actions', () => {
  it.each([
    [403, locale.training_core.pipelines.editor.pipelineForbidden],
    [404, locale.training_core.pipelines.editor.pipelineNotFound],
  ])('shows a return action for HTTP %s instead of an unusable retry', async (status, message) => {
    const wrapper = await loadFailedEditor(status as number)
    expect(wrapper.text()).toContain(message)
    expect(wrapper.get('button').text()).toBe(locale.training_core.common.actions.back)
    expect(wrapper.text()).not.toContain(locale.training_core.pipelines.detailLoadFailed)
    wrapper.unmount()
  })

  it('keeps retry available for service failures', async () => {
    const wrapper = await loadFailedEditor(503)
    expect(wrapper.text()).toContain(locale.training_core.pipelines.detailLoadFailed)
    expect(wrapper.get('button').text()).toBe(locale.training_core.pipelines.retry)
    wrapper.unmount()
  })
})
