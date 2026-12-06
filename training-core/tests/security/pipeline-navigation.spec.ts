import { describe, expect, it } from 'vitest'
import { pipelineSelection } from '../../frontend/composables/usePipelineListNavigation.ts'
import type { PipelineListItem } from '../../frontend/types/pipeline.ts'

const item: PipelineListItem = {
  pipeline_id: '34f1063b-3e09-4d8c-a150-397a7b9ddd02', project_id: 'project-a',
  name: 'pipeline', description: '', version: 1, is_valid: true, validation_error: null,
  ready_to_run: false, step_count: 1, trigger_mode: 'manual', latest_run_state: null,
  latest_run_at: null, owner_name: '', created_at: '', updated_at: '',
}
describe('流水线详情 query 资源边界', () => {
  it('同一资源 id 在其他项目列表中不允许恢复', () => {
    expect(pipelineSelection({ pipelineId: item.pipeline_id }, [item], 'project-b')).toBeNull()
    expect(pipelineSelection({ pipelineId: item.pipeline_id }, [item], 'project-a')).toEqual(item)
  })
  it('拒绝列表外 UUID、重复参数和路径注入，不选择任意资源', () => {
    expect(pipelineSelection({ pipelineId: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa' }, [item], 'project-a')).toBeNull()
    expect(pipelineSelection({ pipelineId: [item.pipeline_id, item.pipeline_id] }, [item], 'project-a')).toBeNull()
    expect(pipelineSelection({ pipelineId: '../project-b/pipeline' }, [item], 'project-a')).toBeNull()
  })
})
