import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter, createWebHistory, type RouteLocationRaw } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useTrainingPageBack } from '../../../frontend/composables/useTrainingPageBack.ts'
import TrainingJobDetail from '../../../frontend/TrainingJobDetail.vue'
import zhCN from '../../../frontend/i18n/zh-CN.json'

function createBackProbeComponent(
  fallback: () => RouteLocationRaw,
  excludeBackPatterns?: () => Array<string | RegExp>,
) {
  return defineComponent({
    setup() {
      return useTrainingPageBack({ fallback, excludeBackPatterns })
    },
    template: '<div />',
  })
}

const activeHistories: Array<{ destroy: () => void }> = []

function createTrackedWebRouter(routes: Array<{ path: string; component: ReturnType<typeof defineComponent> }>) {
  const history = createWebHistory()
  activeHistories.push(history)
  return createRouter({ history, routes })
}

beforeEach(() => {
  window.history.replaceState(null, '', '/')
})

afterEach(() => {
  while (activeHistories.length) {
    activeHistories.pop()?.destroy()
  }
  window.history.replaceState(null, '', '/')
})

describe('useTrainingPageBack', () => {
  it('页内多次切换 tab 推入 query 历史后，点击返回直接回到进入前的上一步而非上一个 tab', async () => {
    const router = createTrackedWebRouter([
      { path: '/', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/projects/:projectId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/experiments/:experimentId', component: defineComponent({ template: '<div />' }) },
    ])
    await router.push('/plugins/training-core/projects/p1?tab=jobs&page=2')
    await router.push('/plugins/training-core/jobs/j1')
    await router.isReady()

    const Probe = createBackProbeComponent(() => '/plugins/training-core/experiments/e1')
    const wrapper = mount(Probe, { global: { plugins: [router] } })

    await router.push({ path: '/plugins/training-core/jobs/j1', query: { tab: 'logs' } })
    await router.push({ path: '/plugins/training-core/jobs/j1', query: { tab: 'resources' } })
    await router.push({ path: '/plugins/training-core/jobs/j1', query: { tab: 'artifacts' } })
    await flushPromises()

    wrapper.vm.goBack()
    await vi.waitFor(() => {
      expect(router.currentRoute.value.fullPath).toBe('/plugins/training-core/projects/p1?tab=jobs&page=2')
    })
    wrapper.unmount()
  })

  it('深链接直达当前页并在页内切换多个 tab 后，点击返回进入明确父级 fallback', async () => {
    window.history.replaceState(null, '', '/plugins/training-core/jobs/j1')
    const router = createTrackedWebRouter([
      { path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/experiments/:experimentId', component: defineComponent({ template: '<div />' }) },
    ])

    const Probe = createBackProbeComponent(() => '/plugins/training-core/experiments/e1')
    const wrapper = mount(Probe, { global: { plugins: [router] } })
    await router.isReady()

    await router.push({ path: '/plugins/training-core/jobs/j1', query: { tab: 'logs' } })
    await router.push({ path: '/plugins/training-core/jobs/j1', query: { tab: 'resources' } })
    await flushPromises()

    await wrapper.vm.goBack()
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/plugins/training-core/experiments/e1')
    wrapper.unmount()
  })

  it('无 history.state 位置信息时（如 memory history 直达），仍可稳定退回父级 fallback', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) },
        { path: '/plugins/training-core/experiments/:experimentId', component: defineComponent({ template: '<div />' }) },
      ],
    })
    await router.push('/plugins/training-core/jobs/j1')
    await router.isReady()

    const Probe = createBackProbeComponent(() => '/plugins/training-core/experiments/e1')
    const wrapper = mount(Probe, { global: { plugins: [router] } })

    await wrapper.vm.goBack()
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/plugins/training-core/experiments/e1')
    wrapper.unmount()
  })

  it('前置页面命中排除模式（如子页面、提交页、登录页）时跳过 ping-pong 并回到父级 fallback', async () => {
    const router = createTrackedWebRouter([
      { path: '/', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/datasets/:datasetId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/datasets/:datasetId/resources', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/projects/:projectId/datasets', component: defineComponent({ template: '<div />' }) },
    ])
    await router.push('/plugins/training-core/datasets/d1/resources')
    await router.push('/plugins/training-core/datasets/d1')
    await router.isReady()

    const Probe = createBackProbeComponent(
      () => '/plugins/training-core/projects/p1/datasets',
      () => ['/plugins/training-core/datasets/d1/'],
    )
    const wrapper = mount(Probe, { global: { plugins: [router] } })

    await wrapper.vm.goBack()
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/plugins/training-core/projects/p1/datasets')
    wrapper.unmount()
  })

  it('在复用同一详情组件切换不同实体路由时重置入口锚点', async () => {
    window.history.replaceState(null, '', '/plugins/training-core/jobs/j1')
    const router = createTrackedWebRouter([
      { path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/projects', component: defineComponent({ template: '<div />' }) },
    ])

    const Probe = createBackProbeComponent(() => '/plugins/training-core/projects')
    const wrapper = mount(Probe, { global: { plugins: [router] } })
    await router.isReady()

    await router.push({ path: '/plugins/training-core/jobs/j1', query: { tab: 'logs' } })
    await router.push('/plugins/training-core/jobs/j2')
    await router.push({ path: '/plugins/training-core/jobs/j2', query: { tab: 'resources' } })
    await flushPromises()

    wrapper.vm.goBack()
    await vi.waitFor(() => {
      expect(router.currentRoute.value.fullPath).toBe('/plugins/training-core/jobs/j1?tab=logs')
    })
    wrapper.unmount()
  })

  it('TrainingJobDetail 切换多个 tab 后点击头部返回按钮直接退回到进入前的项目任务列表', async () => {
    const passthrough = { template: '<div><slot /><slot name="append" /></div>' }
    const stubs = Object.fromEntries([
      'VContainer', 'VProgressLinear', 'VIcon', 'VChip', 'VTab', 'VWindow', 'VWindowItem',
      'VCard', 'VCardTitle', 'VDivider', 'VCardText', 'VTable', 'VRow', 'VCol', 'VDialog',
      'VCardActions', 'VSpacer', 'VTextField', 'VSelect',
    ].map(name => [name, passthrough]))

    const router = createTrackedWebRouter([
      { path: '/', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/projects/:projectId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/jobs/:jobId', component: defineComponent({ template: '<div />' }) },
      { path: '/plugins/training-core/experiments/:experimentId', component: defineComponent({ template: '<div />' }) },
    ])
    await router.push('/plugins/training-core/projects/p1?tab=jobs')
    await router.push('/plugins/training-core/jobs/job-1')
    await router.isReady()

    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/artifacts') || url.endsWith('/checkpoints') || url.endsWith('/model-versions')) {
        return { status: 1, data: { list: [] } }
      }
      if (url.endsWith('/timeline')) {
        return { status: 1, data: { timeline: [], diagnostics: [] } }
      }
      if (url.endsWith('/jobs/job-1')) {
        return {
          status: 1,
          data: {
            id: 'job-1',
            project_id: 'p1',
            experiment_id: 'exp-1',
            submitted_by_user_id: 1,
            state: 'completed',
            artifact_outputs: [{ name: 'best', path: 'weights/best.pt', type: 'model', required: true, status: 'missing' }],
            entrypoint: 'train.py',
            gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', min_memory_gb: 0 },
            priority: 0,
            max_runtime_seconds: 3600,
          },
        }
      }
      return { status: 1, data: { id: 'context', name: 'Context' } }
    })

    const wrapper = mount(TrainingJobDetail, {
      global: {
        plugins: [router],
        provide: {
          pluginSDK: {
            i18n: (key: string) => {
              const value = key.split('.').reduce<unknown>((acc, segment) => (
                acc && typeof acc === 'object' ? (acc as Record<string, unknown>)[segment] : undefined
              ), zhCN)
              return typeof value === 'string' ? value : key
            },
          },
          httpClient: { get },
          pluginFrontendHost: {
            notify: vi.fn(),
            hasPermission: (permission: string) => permission.endsWith('.read'),
          },
        },
        stubs: {
          ...stubs,
          VForm: { template: '<form><slot /></form>' },
          VAlert: { props: ['text'], template: '<aside>{{ text }}<slot /><slot name="append" /></aside>' },
          VBtn: { props: ['loading'], template: '<button :disabled="loading"><slot /></button>' },
          VTabs: { name: 'VTabs', props: ['modelValue'], emits: ['update:modelValue'], template: '<nav><slot /></nav>' },
          JobDetailHeader: {
            name: 'JobDetailHeader',
            emits: ['back', 'stop', 'retry', 'clone', 'archive'],
            template: '<header><button class="job-back-btn" @click="$emit(\'back\')">back</button></header>',
          },
          JobLifecycleRail: true,
          JobDeclaredOutputs: true,
          JobArtifactsTable: true,
          JobCheckpointsTable: true,
          LogTail: true,
          JobResourceCharts: true,
          RunMetricPanel: true,
          VSkeletonLoader: true,
          UserIdentity: true,
          UnifiedTimelinePanel: true,
        },
      },
    })

    await flushPromises()
    expect(wrapper.text()).toContain('必需产物收集失败')
    expect(wrapper.text()).toContain('weights/best.pt')
    const tabs = wrapper.findComponent({ name: 'VTabs' })
    tabs.vm.$emit('update:modelValue', 'logs')
    await flushPromises()
    tabs.vm.$emit('update:modelValue', 'resources')
    await flushPromises()
    tabs.vm.$emit('update:modelValue', 'artifacts')
    await flushPromises()
    expect(router.currentRoute.value.query.tab).toBe('artifacts')

    await wrapper.get('.job-back-btn').trigger('click')
    await vi.waitFor(() => {
      expect(router.currentRoute.value.fullPath).toBe('/plugins/training-core/projects/p1?tab=jobs')
    })
    wrapper.unmount()
  })
})
