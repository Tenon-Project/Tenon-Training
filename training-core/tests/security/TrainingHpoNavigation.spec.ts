import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import TrainingHpoStudyList from '../../frontend/TrainingHpoStudyList.vue'

const study = (id: string) => ({
  id, project_id: 'project-1', experiment_id: 'experiment-1', name: id,
  strategy: 'random', objective_metric: 'loss', direction: 'minimize',
  max_trials: 10, max_concurrent_trials: 1, max_total_gpu_hours: '0', state: 'draft',
  search_space: { lr: { type: 'double', minval: 0.001, maxval: 0.1 } },
  job_template: { entrypoint: 'train.py' }, asha_num_rungs: 3, asha_divisor: 4,
  asha_rung_interval: 100, created_by_user_id: 1,
  created_at: '2026-10-05T00:00:00Z', updated_at: '2026-10-05T00:00:00Z',
  trial_count: 0, completed_trial_count: 0, best_objective_value: null, best_trial_no: null,
})

const stubs = {
  VContainer: { template: '<main><slot /></main>' },
  VIcon: { template: '<i />' },
  VBtn: { template: '<button><slot /></button>' },
  VAlert: { template: '<aside><slot /><slot name="append" /></aside>' },
  VTextField: { inheritAttrs: false, template: '<input />' },
  VSelect: { inheritAttrs: false, template: '<select />' },
  VProgressLinear: { template: '<div />' },
  VProgressCircular: { template: '<div />' },
  VSkeletonLoader: { template: '<div />' },
  VSpacer: { template: '<span />' },
  VTooltip: { template: '<div><slot name="activator" :props="{}" /></div>' },
  VDataTableFooter: { template: '<div />' },
  VChip: { template: '<span><slot /></span>' },
  VDataTable: { props: ['items'], template: '<div><slot v-if="!items.length" name="no-data" /></div>' },
  VDialog: { template: '<div />' },
  VNavigationDrawer: {
    props: ['modelValue'],
    template: '<aside v-if="modelValue" data-test="drawer"><slot /></aside>',
  },
  HpoStudyDetailPanel: {
    props: ['study'],
    emits: ['close'],
    template: '<section data-test="detail">{{ study.name }}<button data-test="close" @click="$emit(\'close\')">Close</button></section>',
  },
}

async function setup(query: string, get: ReturnType<typeof vi.fn>) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/hpo', component: defineComponent({ template: '<div />' }) }],
  })
  await router.push('/hpo' + query)
  await router.isReady()
  const wrapper = mount(TrainingHpoStudyList, {
    props: { projectId: 'project-1' },
    global: {
      plugins: [router], stubs,
      provide: { httpClient: { get }, pluginFrontendHost: { hasPermission: () => false } },
    },
  })
  await flushPromises()
  return { router, wrapper }
}

function client() {
  return vi.fn(async (url: string) => {
    if (url.endsWith('/hpo-studies')) return [study('study-1'), study('study-2')]
    if (url.endsWith('/trials')) return []
    return study(url.endsWith('/study-2') ? 'study-2' : 'study-1')
  })
}

describe('HPO detail navigation boundary', () => {
  it('keeps the list closed until an authorized Study is selected', async () => {
    const get = client()
    const { wrapper } = await setup('', get)
    expect(wrapper.find('[data-test="detail"]').exists()).toBe(false)
    expect(get).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('restores the selected Study and keeps it closed after refresh following close', async () => {
    const { router, wrapper } = await setup('?studyId=study-2', client())
    expect(wrapper.find('[data-test="detail"]').text()).toContain('study-2')
    await wrapper.find('[data-test="close"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({})
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="detail"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each(['?studyId=foreign-study', '?studyId=study-1&studyId=study-2'])('does not request unauthorized or ambiguous detail: %s', async query => {
    const get = client()
    const { wrapper } = await setup(query, get)
    expect(get).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-test="detail"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('discards a slow previous detail response after navigation to a different Study', async () => {
    let resolvePrevious!: (value: unknown) => void
    const fallback = client()
    const get = vi.fn((url: string) => url.endsWith('/study-1')
      ? new Promise(resolve => { resolvePrevious = resolve })
      : fallback(url))
    const { router, wrapper } = await setup('?studyId=study-1', get)
    await router.push('/hpo?studyId=study-2')
    await flushPromises()
    resolvePrevious(study('study-1'))
    await flushPromises()
    expect(wrapper.find('[data-test="detail"]').text()).toContain('study-2')
    expect(get.mock.calls.filter(([url]) => url.endsWith('/study-1/trials'))).toHaveLength(0)
    wrapper.unmount()
  })

  it('closes detail after list failure without presenting an empty state, then restores on retry', async () => {
    const get = client()
    const { wrapper } = await setup('?studyId=study-2', get)
    get.mockRejectedValueOnce(new Error('offline'))
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="detail"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('无法加载 HPO Study')
    expect(wrapper.text()).not.toContain('暂无 HPO Study')
    await wrapper.findAll('button').find(button => button.text() === '重试')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="detail"]').text()).toContain('study-2')
    wrapper.unmount()
  })
})
