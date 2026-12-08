import { describe, expect, it } from 'vitest'

import { parseExperimentJob } from '../../../frontend/composables/experimentDetailParsers.ts'

const project = 'f0050000-0000-4000-8000-000000000001'
const experiment = 'f0050000-0000-4000-8000-000000000002'

function jobPayload(overrides: Record<string, unknown> = {}) {
  return {
    id: 'f0050000-0000-4000-8000-000000000003',
    project_id: project,
    experiment_id: experiment,
    state: 'completed',
    can_archive: true,
    dataset_version_ids: [],
    dataset_version_labels: [],
    entrypoint: 'train.py',
    estimated_gpu_hours: '0.50',
    ...overrides,
  }
}

describe('训练任务显示名解析', () => {
  it('保留用户可见任务名与名称来源，避免列表回退到入口脚本', () => {
    const job = parseExperimentJob(jobPayload({ name: 'gpu-p4-platform-contract-v1', name_source: 'user' }), project, experiment)

    expect(job.name).toBe('gpu-p4-platform-contract-v1')
    expect(job.name_source).toBe('user')
  })

  it('历史任务没有名称时保持 null，由界面回退到入口脚本', () => {
    const job = parseExperimentJob(jobPayload(), project, experiment)

    expect(job.name).toBeNull()
    expect(job.name_source).toBeNull()
  })

  it('拒绝未知的名称来源取值', () => {
    const job = parseExperimentJob(jobPayload({ name: 'alpha', name_source: 'legacy' }), project, experiment)

    expect(job.name_source).toBeNull()
  })
})
