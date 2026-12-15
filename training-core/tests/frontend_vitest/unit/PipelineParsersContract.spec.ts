import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  isPipelineContractError,
  parsePipelineDetail,
  parsePipelineRunDetail,
} from '../../../frontend/composables/pipelineParsers.ts'
import { parsePipelineCapacity } from '../../../frontend/composables/pipelineReferenceParsers.ts'
import { usePipelineEditorResource } from '../../../frontend/composables/usePipelineEditorResource.ts'

// 后端真实响应形状 fixture（2026-12-14 smtrain1211 部署栈 GET 实证）：
// - 流水线详情 steps[].job_spec_json 可含存量 code_snapshot_id（E142 实证形状）
// - 运行详情 inputs 旧版含 code_snapshots（E139 实证形状），新版 5 键
// - GPU 容量后端恒输出 cpu_nodes（scheduler_facade 契约，E136 实证）

const listItemBase = {
  pipeline_id: 'pipe-1',
  project_id: 'project-1',
  name: 'a92-pipeline-test',
  description: 'contract fixture',
  version: 7,
  is_valid: true,
  validation_error: null,
  ready_to_run: true,
  created_at: '2026-12-13T22:30:34Z',
  updated_at: '2026-12-13T23:11:00Z',
  step_count: 1,
  trigger_mode: 'manual',
  latest_run_state: 'completed',
  latest_run_at: '2026-12-13T23:05:08Z',
  owner_name: 'admin',
}

const jobSpecWithLegacySnapshot = {
  entrypoint: 'train.py',
  gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', min_memory_gb: 0 },
  timeout_seconds: 3600,
  code_snapshot_id: 'dbc66e55-ab81-48d9-b927-7c9da92fa494',
  env_preset_version_id: 'f49705db-8344-45be-9e12-eef27dc16256',
}

const jobSpecCurrentContract = {
  entrypoint: 'train.py',
  gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', min_memory_gb: 0 },
  timeout_seconds: 3600,
  env_preset_version_id: 'f49705db-8344-45be-9e12-eef27dc16256',
}

function detailFixture(jobSpec: Record<string, unknown>) {
  return {
    ...listItemBase,
    steps: [{
      step_id: 'step-1',
      step_key: 'train',
      name: '训练步骤',
      description: '',
      job_spec_json: jobSpec,
      retry_limit: 0,
      order_index: 0,
    }],
    edges: [],
  }
}

const runDetailBase = {
  run_id: 'run-1',
  pipeline_id: 'pipe-1',
  project_id: 'project-1',
  pipeline_name: 'a92-pipeline-test',
  pipeline_version: 7,
  experiment_id: null,
  state: 'completed',
  started_at: '2026-12-13T23:00:00Z',
  finished_at: '2026-12-13T23:05:08Z',
  created_at: '2026-12-13T23:00:00Z',
  updated_at: '2026-12-13T23:05:08Z',
  triggered_by: 'admin',
  trigger_mode: 'manual',
  error_message: '',
  duration_seconds: 308,
  steps: [],
}

describe('pipeline response parser 契约（防前后端契约漂移单点阻断，E142/E139/E136）', () => {
  let warnSpy: ReturnType<typeof vi.spyOn>

  beforeEach(() => {
    warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => { /* 契约测试不打印告警 */ })
  })

  afterEach(() => {
    warnSpy.mockRestore()
  })

  it('详情解析接受含存量 code_snapshot_id 的 job_spec（降级告警，不抛错）', () => {
    const parsed = parsePipelineDetail(detailFixture(jobSpecWithLegacySnapshot))
    expect(parsed.steps[0].job_spec_json.entrypoint).toBe('train.py')
    expect(warnSpy).toHaveBeenCalled()
    expect(String(warnSpy.mock.calls[0][0])).toContain('code_snapshot_id')
  })

  it('详情解析接受当前契约 job_spec（无告警）', () => {
    const parsed = parsePipelineDetail(detailFixture(jobSpecCurrentContract))
    expect(parsed.steps[0].job_spec_json.timeout_seconds).toBe(3600)
    expect(warnSpy).not.toHaveBeenCalled()
  })

  it('job_spec 类型错误仍拒绝（宽松仅限未知字段）', () => {
    expect(() => parsePipelineDetail(detailFixture({ ...jobSpecCurrentContract, entrypoint: 42 }))).toThrow()
  })

  it('job_spec gpu_request 接受后端契约的 model/mig_profile 键（对齐 GPU_REQUEST_ALLOWED）', () => {
    const spec = {
      entrypoint: 'train.py',
      gpu_request: { count: 1, kind: 'gpu', vendor: 'nvidia', model: 'Tesla P4', mig_profile: '1g.10gb', min_memory_gb: 0 },
      timeout_seconds: 3600,
    }
    const parsed = parsePipelineDetail(detailFixture(spec))
    expect(parsed.steps[0].job_spec_json.gpu_request?.model).toBe('Tesla P4')
    expect(parsed.steps[0].job_spec_json.gpu_request?.mig_profile).toBe('1g.10gb')
    expect(warnSpy).not.toHaveBeenCalled()
  })

  it('运行详情解析接受旧版含 code_snapshots 的 inputs（降级告警，不抛错）', () => {
    const inputs = {
      environments: [],
      datasets: [],
      code_snapshots: [{ id: 'snap-1', label: 'Git / main@abc' }],
      secrets: [],
      entrypoints: ['train.py'],
      gpu_requests: [],
    }
    const parsed = parsePipelineRunDetail({ ...runDetailBase, inputs })
    expect(parsed.inputs.entrypoints).toEqual(['train.py'])
    expect(warnSpy).toHaveBeenCalled()
    expect(String(warnSpy.mock.calls[0][0])).toContain('code_snapshots')
  })

  it('运行详情解析接受当前 5 键 inputs（无告警）', () => {
    const inputs = {
      environments: [],
      datasets: [],
      secrets: [],
      entrypoints: ['train.py'],
      gpu_requests: [],
    }
    parsePipelineRunDetail({ ...runDetailBase, inputs })
    expect(warnSpy).not.toHaveBeenCalled()
  })

  it('GPU 容量解析接受后端恒输出的 cpu_nodes（E136）', () => {
    const capacity = {
      total_gpus_by_vendor: { nvidia: 1 },
      free_gpus_by_vendor: { nvidia: 1 },
      total_gpus: 1,
      free_gpus_total: 1,
      max_free_gpus_per_node: 1,
      by_node: [],
      cpu_nodes: 1,
    }
    const parsed = parsePipelineCapacity(capacity)
    expect(parsed.cpu_nodes).toBe(1)
    expect(warnSpy).not.toHaveBeenCalled()
  })

  it('GPU 容量解析对未知字段降级告警且数值类型仍严格', () => {
    const capacity = {
      total_gpus_by_vendor: 'bad',
      free_gpus_by_vendor: {},
      total_gpus: 0,
      free_gpus_total: 0,
      max_free_gpus_per_node: 0,
      by_node: [],
      unexpected_field: 1,
    }
    expect(() => parsePipelineCapacity(capacity)).toThrow()
    expect(() => parsePipelineCapacity({
      total_gpus_by_vendor: {},
      free_gpus_by_vendor: {},
      total_gpus: 0,
      free_gpus_total: 0,
      max_free_gpus_per_node: 0,
      by_node: [],
      unexpected_field: 1,
    })).not.toThrow()
  })

  it('信封级未知字段抛出带字段名的 PipelineContractError 且编辑器映射为不可重试的 contract 状态（U-30）', async () => {
    const unexpectedPayload = { ...detailFixture(jobSpecCurrentContract), mystery_v2_field: true }
    let caught: unknown = null
    try {
      parsePipelineDetail(unexpectedPayload)
    } catch (error) {
      caught = error
    }
    expect(isPipelineContractError(caught)).toBe(true)
    expect(String((caught as Error).message)).toContain('mystery_v2_field')

    const resource = usePipelineEditorResource(
      (fn => fn({ get: vi.fn().mockResolvedValue(unexpectedPayload) } as never)) as never,
      () => 'pipe-1',
    )
    const loaded = await resource.load()
    expect(loaded).toBeNull()
    expect(resource.error.value).toBe('contract')
    expect(resource.errorDetail.value).toContain('mystery_v2_field')
  })
})
