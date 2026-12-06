import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import CvatImportLifecycle from '../../../frontend/components/CvatImportLifecycle.vue'

const run = {
  id: 'run-1',
  source_kind: 'task',
  source_id: 17,
  source_name_snapshot: '道路缺陷标注',
  dataset_name: '道路缺陷',
  template_id: 'ultralytics-yolo-detect',
  requested_version: 'v1',
  status: 'importing',
  progress: 64,
}

const lifecycleTranslations: Record<string, string> = {
  'training_cvat.lifecycle.queued.title': '等待开始',
  'training_cvat.lifecycle.queued.description': '任务已创建，正在等待后台 Worker',
  'training_cvat.lifecycle.exporting.title': '正在请求导出',
  'training_cvat.lifecycle.exporting.description': '正在向 CVAT 请求数据集快照',
  'training_cvat.lifecycle.waiting_cvat.title': '等待 CVAT 生成文件',
  'training_cvat.lifecycle.waiting_cvat.description': 'CVAT 正在打包图像与标注',
  'training_cvat.lifecycle.importing.title': '正在保存数据',
  'training_cvat.lifecycle.importing.description': '正在安全解包并写入数据集存储',
  'training_cvat.lifecycle.validating.title': '正在校验数据',
  'training_cvat.lifecycle.validating.description': '正在检查目录结构和训练入口',
}

function mountLifecycle(status = run.status) {
  return mount(CvatImportLifecycle, {
    props: { run: { ...run, status } },
    global: {
      provide: {
        pluginSDK: { i18n: (key: string) => lifecycleTranslations[key] || '' },
      },
      stubs: {
        VAlert: { template: '<div role="alert"><slot /></div>' },
        VIcon: { template: '<i aria-hidden="true" />' },
      },
    },
  })
}

describe('CvatImportLifecycle', () => {
  it('renders the real import state as a readable ordered timeline', () => {
    const wrapper = mountLifecycle()

    expect(wrapper.get('section').attributes('aria-label')).toBe('导入生命周期')
    expect(wrapper.findAll('li')).toHaveLength(5)
    expect(wrapper.text()).toContain('等待开始')
    expect(wrapper.text()).toContain('正在保存数据')
    expect(wrapper.findAll('.cvat-import-lifecycle__item--done')).toHaveLength(3)
    expect(wrapper.findAll('.cvat-import-lifecycle__item--active')).toHaveLength(1)
  })

  it('does not fabricate a stage history when the backend only reports a failed run', () => {
    const wrapper = mountLifecycle('failed')

    expect(wrapper.get('[role="alert"]').text()).toContain('导入在后台处理过程中停止')
    expect(wrapper.findAll('.cvat-import-lifecycle__item--done')).toHaveLength(0)
    expect(wrapper.findAll('.cvat-import-lifecycle__item--active')).toHaveLength(0)
  })
})
