import { describe, expect, it } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'

const source = fs.readFileSync(
  path.resolve(__dirname, '../../../frontend/components/DatasetUploadDialog.vue'),
  'utf8',
)
const poolSource = fs.readFileSync(path.resolve(__dirname, '../../../frontend/composables/datasetHashWorkerPool.ts'), 'utf8')

describe('Training DatasetUploadDialog', () => {
  it('supports local directory selection in the web upload flow', () => {
    expect(source).toContain('webkitdirectory')
    expect(source).toContain("webSourceMode")
    expect(source).toContain("value=\"directory\"")
  })

  it('uses directory chunk upload endpoints with retry support', () => {
    expect(source).toContain('trainingEndpoints.datasets.prepareDirectoryUpload')
    expect(source).toContain('trainingEndpoints.datasets.prepareDirectoryFile')
    expect(source).toContain('trainingEndpoints.datasets.completeDirectoryUpload')
    expect(source).toContain('uploadBlobWithRetry')
    expect(source).toContain('refreshDirectoryChunk')
    expect(source).toContain('task.chunk = await refreshDirectoryChunk')
    expect(source).toContain('const UPLOAD_CONCURRENCY = 6')
    expect(source).toContain('const UPLOAD_RETRY_ATTEMPTS = 3')
    expect(source).toContain('runDatasetUploadPipeline<UploadEntry[], Transfer>')
    expect(source).toContain('groupUploadFiles')
    expect(source).toContain('trainingEndpoints.datasets.prepareDirectoryFiles')
    expect(source).toContain('prepareConcurrency: PREPARE_CONCURRENCY')
    expect(source).toContain('uploadConcurrency: UPLOAD_CONCURRENCY')
  })

  it('reserves a dataset shell before committing the first uploaded version', () => {
    expect(source).toContain('trainingEndpoints.projects.reserveDataset')
    expect(source).not.toContain('placeholderHash')
  })

  it('abandons uncommitted reservations when the dialog closes', () => {
    expect(source).toContain('trainingEndpoints.projects.abandonDataset')
    expect(source).toContain('abandonUncommittedReservations')
    expect(source).toContain('Promise.allSettled')
    expect(source).toContain("void abandonUncommittedReservations()")
  })

  it('routes presigned S3 uploads through the same-origin proxy', () => {
    // 同源代理逻辑已抽到共享模块 s3PresignedProxy.ts（独立单测 s3PresignedProxy.spec.ts 覆盖改写细节）；
    // dialog 侧仅保留响应形态解析（resolvePresignedUploadTarget/Headers）并调用共享改写函数。
    const proxySource = fs.readFileSync(
      path.resolve(__dirname, '../../../frontend/composables/s3PresignedProxy.ts'),
      'utf8',
    )
    expect(source).toContain("from '../composables/s3PresignedProxy.ts'")
    expect(source).toContain('proxyPresignedTarget')
    expect(source).toContain('sanitizePresignedHeaders')
    expect(source).toContain('resolvePresignedUploadTarget')
    expect(proxySource).toContain("const S3_PROXY_PREFIX = '/s3'")
    expect(proxySource).toContain("const S3_SIGNED_HOST_HEADER = 'X-S3-Presigned-Host'")
    expect(proxySource).toContain('`${S3_PROXY_PREFIX}${pathAndQuery}`')
    expect(proxySource).toContain('parsed.search')
    expect(proxySource).toContain('X-Amz-SignedHeaders')
  })

  it('hashes files before prepare so uploads can be deduplicated', () => {
    expect(source).toContain('const HASH_CHUNK_SIZE_BYTES = 4 * 1024 * 1024')
    expect(source).toContain('const HASH_CONCURRENCY = 2')
    expect(source).toContain('hashSelectedEntries')
    expect(source).toContain('calculateFileSha256')
    expect(source).toContain('sha256: entry.sha256')
    expect(source).toContain('skip_upload')
    expect(source).toContain('skipUpload')
  })

  it('ships a built-in WASM hasher with full JS fallback', () => {
    expect(source).toContain('SHA256_WASM_BASE64')
    expect(source).toContain('WebAssembly.instantiate')
    expect(source).toContain('calculateFileSha256Wasm')
    expect(source).toContain('class WasmSha256')
    expect(source).toContain('createWorkerHasher')
    expect(source).toContain('Worker WASM sha256 failed')
    expect(source).toContain('TenonUploadWasm')
    expect(source).toContain('serverManagerUploadWasm')
    expect(source).toContain('sha256File')
    expect(source).toContain('calculateFileSha256Worker')
    expect(source).toContain('new DatasetHashWorkerPool')
    expect(poolSource).toContain('new Worker')
    expect(source).toContain('createHashWorkerUrl')
    expect(source).toContain('calculateFileSha256Js')
    expect(source).toContain('class IncrementalSha256')
  })
})
