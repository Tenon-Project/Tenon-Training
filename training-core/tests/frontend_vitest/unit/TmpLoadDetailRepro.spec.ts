import { describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { parsePipelineDetail } from '../../../frontend/composables/pipelineParsers.ts'
import { parseHpoStudies } from '../../../frontend/composables/hpoParsers.ts'

// 复现详情抽屉与 HPO 列表加载链（2026-12-14 部署栈真实响应）：
// - 流水线详情：job_spec 含 code_snapshot_id + gpu_request 含 model
// - HPO 列表：含 budget_exhausted 新终态行
const detailBody = JSON.parse(readFileSync('/tmp/smtrain1211/rv_pipe_detail_response.json', 'utf8'))
const hpoBody = JSON.parse(readFileSync('/tmp/smtrain1211/rv_hpo_list_response.json', 'utf8'))
const scope = {
  pipelineId: 'babb72c9-0f08-4209-a409-ec9720fc28c3',
  projectId: 'c7031464-ff65-4c88-9be5-08ade8c99d8d',
}

describe('loadDetail / HPO 列表加载链复现（真实响应）', () => {
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => { /* 静音降级告警 */ })

  it('流水线详情 parse + scope 校验通过（含 model 的 gpu_request）', () => {
    const parsed = parsePipelineDetail(detailBody.data)
    expect(parsed.pipeline_id).toBe(scope.pipelineId)
    expect(parsed.project_id).toBe(scope.projectId)
    if (parsed.pipeline_id !== scope.pipelineId || parsed.project_id !== scope.projectId) {
      throw new Error('pipeline-scope-mismatch')
    }
    expect(parsed.steps[0].job_spec_json?.gpu_request?.model).toBe('Tesla P4')
    expect(warnSpy.mock.calls[0][0]).toContain('code_snapshot_id')
  })

  it('HPO 列表 parse 接受 budget_exhausted 行', () => {
    const studies = parseHpoStudies(hpoBody.data)
    expect(studies.map((s) => s.name).sort()).toEqual(['a9-rv-fail', 'a9-rv-ok'])
    const fail = studies.find((s) => s.name === 'a9-rv-fail')
    expect(fail?.state).toBe('budget_exhausted')
  })
})
