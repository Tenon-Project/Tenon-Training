import { describe, expect, it } from 'vitest'
import { parseJobArtifactDownload } from '../../frontend/composables/jobArtifactParsers.ts'

const scope = { id: 'd268c59f-912a-4c13-97ba-1a08808c6e48', jobId: '621af87c-8d26-48c0-891c-274d696a1f9d', projectId: '9cb66ca1-11c6-47f5-99c8-96d89c2c4100' }
function download(url: string) {
  return { artifact: { id: scope.id, job_id: scope.jobId, project_id: scope.projectId, deleted: false }, download_url: url, expires_seconds: 300 }
}

describe('公开资源 URL 字符边界', () => {
  it.each([...Array.from({ length: 33 }, (_, code) => code), 127])('拒绝产出物URL中的ASCII字符%d', code => {
    const url = `https://storage.example.test/item${String.fromCharCode(code)}.bin`
    expect(() => parseJobArtifactDownload(download(url), scope)).toThrow()
  })
  it('保留已编码空格与非ASCII文件名', () => {
    const url = 'https://storage.example.test/模型%20结果.bin'
    expect(parseJobArtifactDownload(download(url), scope)).toBe(url)
  })
})
