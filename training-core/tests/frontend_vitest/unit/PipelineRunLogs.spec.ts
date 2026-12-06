import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it, vi } from 'vitest'
import PipelineRunDetail from '../../../frontend/TrainingPipelineRunDetail.vue'

async function render(state: string, stepState: string, query = '', retryLimit: number | null = 0) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/pipeline-runs/:id', component: { template: '<div />' } }] })
  await router.push('/pipeline-runs/run-1' + query)
  const detail = {
    run_id: 'run-1', pipeline_id: 'pipeline-1', project_id: 'project-1', pipeline_name: '训练流程',
    pipeline_version: 1, experiment_id: null, state, started_at: null, finished_at: null,
    created_at: null, updated_at: null, triggered_by: '', trigger_mode: 'manual', error_message: '', duration_seconds: 1,
    inputs: { environments: [], datasets: [], code_snapshots: [], secrets: [], entrypoints: [], gpu_requests: [] },
    steps: [{ step_run_id: 'step-run-1', step_id: 'step-1', step_key: 'train', step_name: '训练',
      job_id: 'job-1', state: stepState, retry_attempt: 0, retry_limit: retryLimit,
      started_at: null, finished_at: null, error_message: '', duration_seconds: 1 }],
  }
  const get = vi.fn(async (url: string) => ({ status: 1, data: url.includes('/pipeline-runs/') ? detail : {
    pipeline_id: 'pipeline-1', project_id: 'project-1', pipeline_name: '训练流程', nodes: [], edges: [], run_states: {}, artifacts: [],
  } }))
  const wrapper = mount(PipelineRunDetail, {
    props: { runId: 'run-1' },
    global: { plugins: [router, createVuetify({ components })], provide: {
      httpClient: { get }, pluginFrontendHost: { hasPermission: (permission: string) => permission.endsWith('.read') },
      pluginSDK: { pluginId: 'training-core' },
    }, stubs: {
      LogTail: { props: { jobId: String, finished: Boolean, compact: Boolean }, template: '<section class="log-probe" :data-job="jobId" :data-finished="finished" :data-compact="compact" />' },
    } },
  })
  await flushPromises()
  return { wrapper, router }
}

describe('流水线日志订阅状态与导航', () => {
  it('历史运行未知重试上限显示破折号', async () => {
    const { wrapper } = await render('failed', 'failed', '', null)
    try {
      await wrapper.findAll('[role="tab"]').find(tab => tab.text() === '节点')!.trigger('click')
      await flushPromises()
      expect(wrapper.find('table').text()).toContain('0 / —')
    } finally { wrapper.unmount() }
  })
  it.each([['running', 'completed', true], ['failed', 'failed', true], ['running', 'running', false]])(
    '按所选步骤状态决定日志终态：流程 %s，步骤 %s', async (state, stepState, finished) => {
      const { wrapper } = await render(String(state), String(stepState))
      try {
        const logs = wrapper.findAll('.log-probe')
        expect(logs).toHaveLength(1)
        expect(logs[0]!.attributes('data-finished')).toBe(String(finished))
        expect(logs[0]!.attributes('data-job')).toBe('job-1')
      } finally { wrapper.unmount() }
    },
  )
  it('日志深链保留query与hash，切换和返回时仅挂载当前日志面板', async () => {
    const { wrapper, router } = await render('completed', 'completed', '?filter=kept&tab=logs#result')
    try {
      expect(wrapper.findAll('.log-probe')).toHaveLength(1)
      expect(wrapper.get('.log-probe').attributes('data-compact')).toBe('false')
      await wrapper.findAll('[role="tab"]').find(tab => tab.text() === '概览')!.trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.query).toEqual({ filter: 'kept' })
      expect(router.currentRoute.value.hash).toBe('#result')
      expect(wrapper.get('.log-probe').attributes('data-compact')).toBe('true')
      router.back()
      await vi.waitFor(() => expect(router.currentRoute.value.query.tab).toBe('logs'))
      await flushPromises()
      expect(wrapper.findAll('.log-probe')).toHaveLength(1)
      expect(wrapper.get('.log-probe').attributes('data-compact')).toBe('false')
    } finally { wrapper.unmount() }
  })
})
