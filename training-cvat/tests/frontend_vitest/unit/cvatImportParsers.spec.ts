import { describe, expect, it } from 'vitest'
import { parseCvatImportRun } from '../../../frontend/composables/cvatImportParsers.ts'

const run = {
  id: '94802e79-a693-4351-9603-b4a8975eaca1', source_kind: 'task', source_id: 19,
  source_name_snapshot: '道路标注', dataset_name: '道路数据', template_id: 'ultralytics-yolo-detect',
  requested_version: 'v1', status: 'completed', progress: 100,
}

describe('CVAT import validation summary contract', () => {
  it('reads the public validation_summary object', () => {
    expect(parseCvatImportRun({ ...run, validation_summary: { file_count: 2 } }).validation_summary).toEqual({ file_count: 2 })
  })

  it.each([null, [], 'invalid', 1])('rejects malformed validation_summary: %s', (value) => {
    expect(() => parseCvatImportRun({ ...run, validation_summary: value })).toThrow()
  })
})
