import { describe, expect, it } from 'vitest'
import { canLocateJobExperiment, canOpenProjectActivity } from '../../frontend/composables/projectActivityNavigation.ts'

const projectId = 'f0050000-0000-4000-8000-000000000001', id = 'f0050000-0000-4000-8000-000000000002'
const context = { id, projectId, items: [{ id, project_id: projectId }], permitted: true, loading: false, readState: 'available' as const }
describe('项目活动详情导航边界', () => {
  it('仅打开当前项目已成功读取的资源并归一 UUID', () => {
    expect(canOpenProjectActivity(context)).toBe(true)
    expect(canOpenProjectActivity({ ...context, id: id.replaceAll('-', '').toUpperCase() })).toBe(true)
  })
  it.each([
    { permitted: false }, { loading: true }, { readState: 'error' as const }, { readState: 'forbidden' as const },
    { items: [] }, { items: [{ id, project_id: 'another-project' }] }, { items: [{ id }] }, { id: 'foreign' },
  ])('拒绝失效权限、读取与项目资源 %j', change => {
    expect(canOpenProjectActivity({ ...context, ...change })).toBe(false)
  })
})

const experimentId = 'f0050000-0000-4000-8000-000000000003'
const locateContext = {
  experimentId,
  jobs: [{ experiment_id: experimentId, experiment_name: '实验 A' }],
  permitted: true,
  loading: false,
  readState: 'available' as const,
}
describe('任务列表定位实验边界', () => {
  it('仅打开当前任务中已见且具备实验读取权限的所属实验并归一 UUID', () => {
    expect(canLocateJobExperiment(locateContext)).toBe(true)
    expect(canLocateJobExperiment({ ...locateContext, experimentId: experimentId.replaceAll('-', '').toUpperCase() })).toBe(true)
  })
  it.each([
    { permitted: false }, { loading: true }, { readState: 'error' as const }, { readState: 'forbidden' as const },
    { jobs: [] }, { jobs: [{ experiment_id: null }] }, { jobs: [{ experiment_id: 'another-experiment' }] },
    { jobs: [{ experiment_id: experimentId }] }, { jobs: [{ experiment_id: experimentId, experiment_name: ' ' }] },
    { experimentId: '' }, { experimentId: 'foreign' },
  ])('拒绝无权限、未读取或不在任务集合中的实验 %j', change => {
    expect(canLocateJobExperiment({ ...locateContext, ...change })).toBe(false)
  })
})
