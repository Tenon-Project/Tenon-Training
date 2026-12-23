import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetImportJobsPanel from '@plugin/components/DatasetImportJobsPanel.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

function render(jobs: unknown[], { canWrite = true, get = vi.fn(async () => ({ status: 1, data: { list: jobs } })) } = {}) {
  const projectId = ref('project-1')
  const post = vi.fn(async () => ({ status: 1, data: {} }))
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(DatasetImportJobsPanel, { projectId: projectId.value, canWrite }),
    }),
  }), {
    global: {
      plugins: [createVuetify({ components })],
      provide: { httpClient: { get, post }, pluginFrontendHost: { notify: vi.fn() } },
    },
  })
  return { wrapper, get, post, projectId }
}

describe('导入任务面板', () => {
  it('cards-only emits target and actions, tracks completion and refreshes only once', async () => {
    const initial = { id: 'id', provider: 'modelscope', repo_id: 'org/source', dataset_name: 'target', version_label: 'v2', state: 'running', processed_files: 4, total_files: 5 }
    const get = vi.fn().mockResolvedValue({ status: 1, data: { list: [initial] } })
    const cards = vi.fn(), completed = vi.fn()
    const wrapper = mount(defineComponent({
      render: () => h(components.VApp, null, { default: () => h(DatasetImportJobsPanel, {
        projectId: 'project-1', canWrite: true, cardsOnly: true, onImportCards: cards, onCompleted: completed,
      }) }),
    }), { global: { plugins: [createVuetify({ components })], provide: { httpClient: { get }, pluginFrontendHost: { notify: vi.fn() } } } })
    await flushPromises()
    expect(wrapper.find('.import-jobs').exists()).toBe(false)
    expect(cards.mock.lastCall?.[0][0]).toMatchObject({ name: 'target', version: 'v2', provider: 'ModelScope', progress: 80, status: 'active' })
    get.mockResolvedValue({ status: 1, data: { list: [{ ...initial, state: 'completed', dataset_id: 'dataset-1', processed_files: 5 }] } })
    const panel = wrapper.findComponent(DatasetImportJobsPanel)
    await (panel.vm as unknown as { refresh: () => Promise<void> }).refresh()
    await flushPromises()
    expect(cards.mock.lastCall?.[0][0]).toMatchObject({ status: 'completed', datasetId: 'dataset-1' })
    expect(completed).toHaveBeenCalledTimes(1)
    await (panel.vm as unknown as { refresh: () => Promise<void> }).refresh()
    await flushPromises()
    expect(completed).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('切换项目后丢弃上一项目晚到的记录', async () => {
    const oldJob = { id: 'old', provider: 'hf', repo_id: 'org/old', state: 'completed' }
    const newJob = { id: 'new', provider: 'hf', repo_id: 'org/new', state: 'completed' }
    const response = (job: typeof oldJob) => ({ status: 1, data: { list: [job] } })
    let finishOld!: (value: ReturnType<typeof response>) => void
    const get = vi.fn().mockResolvedValue(response(newJob))
    get.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
    const { wrapper, projectId } = render([], { get })

    projectId.value = 'project-2'
    await flushPromises()
    finishOld(response(oldJob))
    await flushPromises()

    expect(wrapper.text()).toContain('org/new')
    expect(wrapper.text()).not.toContain('org/old')
    wrapper.unmount()
  })

  it('列出任务的仓库、状态与进度', async () => {
    const { wrapper } = render([
      {
        id: 'job-1', provider: 'hf', repo_id: 'stanfordnlp/imdb', revision: 'main',
        state: 'running', total_files: 5, processed_files: 2,
        resolved_revision: 'e6281661ce1c48d982bc483cf8a173c1bbeb5d31',
      },
    ])
    await flushPromises()

    expect(wrapper.text()).toContain('stanfordnlp/imdb')
    expect(wrapper.text()).toContain('下载中')
    expect(wrapper.text()).toContain('2 / 5')
    expect(wrapper.text()).toContain('e6281661')
    wrapper.unmount()
  })

  it('没有任务时整块不渲染，避免占位噪音', async () => {
    const { wrapper } = render([])
    await flushPromises()

    expect(wrapper.find('.import-jobs').exists()).toBe(false)
    wrapper.unmount()
  })

  it('进行中任务提供取消入口，终态任务不提供', async () => {
    const { wrapper } = render([
      { id: 'a', provider: 'hf', repo_id: 'org/running', revision: 'main', state: 'running', total_files: 2, processed_files: 0 },
      { id: 'b', provider: 'hf', repo_id: 'org/done', revision: 'main', state: 'completed', total_files: 2, processed_files: 2 },
    ])
    await flushPromises()

    const cancelButtons = wrapper.findAll('button').filter(btn => btn.text().includes('取消'))
    expect(cancelButtons.length).toBe(1)
    wrapper.unmount()
  })

  it('失败任务展示逐文件错误原因', async () => {
    const { wrapper } = render([
      {
        id: 'job-2', provider: 'hf', repo_id: 'org/demo', revision: 'main',
        state: 'failed', total_files: 2, processed_files: 1,
        error_message: '1 个文件下载失败: bad.csv: HTTP 404',
      },
    ])
    await flushPromises()

    expect(wrapper.text()).toContain('bad.csv')
    expect(wrapper.text()).toContain('HTTP 404')
    wrapper.unmount()
  })

  it('无写权限时不提供取消入口', async () => {
    const { wrapper } = render([
      { id: 'c', provider: 'hf', repo_id: 'org/x', revision: 'main', state: 'running', total_files: 1, processed_files: 0 },
    ], { canWrite: false })
    await flushPromises()

    const cancelButtons = wrapper.findAll('button').filter(btn => btn.text().includes('取消'))
    expect(cancelButtons.length).toBe(0)
    wrapper.unmount()
  })

  it('终态任务展示结果文件数而不是进度条', async () => {
    const { wrapper } = render([
      { id: 'done', provider: 'hf', repo_id: 'org/ok', revision: 'main', state: 'completed', total_files: 5, processed_files: 5 },
    ])
    await flushPromises()

    expect(wrapper.text()).toContain('5 / 5 个文件')
    expect(wrapper.text()).toContain('100%')
    wrapper.unmount()
    wrapper.unmount()
  })
})
