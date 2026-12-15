/**
 * 数据集文件预览共享逻辑（P09 概览缩略图 / P29 文件查看器）。
 *
 * 从后端获取 S3存储 预签名下载元数据，经面板反向代理下载 blob，
 * 供调用方生成 object URL 预览。未知字段一律拒绝；响应不完整按错误处理，
 * 不伪造预览内容。
 */
import { trainingEndpoints } from './trainingEndpoints.ts'
import type { TrainingHttpClient } from './useTrainingApi.ts'
import { unwrapTrainingApiPayload } from './useTrainingApi.ts'
import { proxyPresignedTarget } from './s3PresignedProxy.ts'

export interface DatasetFilePreviewMeta {
  mode: 'presigned'
  presigned_url: string
  size_bytes: number
  mime_type: string
}

export interface DatasetFileBlobResult {
  blob: Blob
  mimeType: string
  sizeBytes: number
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function readString(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

function readNonNegativeNumber(value: unknown): number {
  const parsed = Number(value ?? 0)
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 0
}

/** 对文件路径按段编码，保留目录分隔符。 */
export function encodePathSegments(value: string): string {
  return value.split('/').map(encodeURIComponent).join('/')
}

/** 解析预签名文件元数据，拒绝不完整或未知形态的响应。 */
export function normalizePresignedFileMeta(value: unknown): DatasetFilePreviewMeta {
  if (!isRecord(value) || value.mode !== 'presigned' || !value.presigned_url) {
    const reason = isRecord(value) ? readString(value.reason) : ''
    throw new Error(reason || 'dataset.file.unavailable')
  }
  return {
    mode: 'presigned',
    presigned_url: readString(value.presigned_url),
    size_bytes: readNonNegativeNumber(value.size_bytes),
    mime_type: readString(value.mime_type),
  }
}

/** 通过 XHR 下载 blob，使自定义 S3存储 签名 Host header 可控。 */
function downloadBlob(url: string, headers: Record<string, string>): Promise<Blob> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('GET', url, true)
    xhr.responseType = 'blob'
    Object.entries(headers).forEach(([name, value]) => xhr.setRequestHeader(name, value))
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response as Blob)
      else reject(new Error(`S3 HTTP ${xhr.status}`))
    }
    xhr.onerror = () => reject(new Error('dataset.file.request_failed'))
    xhr.send()
  })
}

/** 判断 S3存储 下载错误是否值得刷新预签名 URL 后重试。 */
function shouldRefreshPresignedUrl(err: unknown): boolean {
  const message = err instanceof Error ? err.message : ''
  return /S3 HTTP (401|403|408|429|5\d\d)/i.test(message) || message === 'dataset.file.request_failed'
}

/**
 * 拉取指定版本文件的 blob（预签名元数据 + 代理下载，4xx/5xx 时刷新元数据重试一次）。
 * HTTP 客户端缺失或参数不完整时返回 null；失败抛 Error，由调用方决定错误 UI。
 */
export async function fetchDatasetFileBlob(
  client: TrainingHttpClient | null,
  projectId: string,
  datasetId: string,
  versionId: string,
  filePath: string,
): Promise<DatasetFileBlobResult | null> {
  if (!client || !versionId || !filePath) return null
  const requestMeta = async () => unwrapTrainingApiPayload(await client.get<unknown>(
    trainingEndpoints.datasets.versionFile(projectId, datasetId, versionId, encodePathSegments(filePath)),
  ))
  let meta = normalizePresignedFileMeta(await requestMeta())
  for (let attempt = 1; attempt <= 2; attempt += 1) {
    try {
      const target = proxyPresignedTarget(meta.presigned_url)
      const blob = await downloadBlob(target.url, target.headers)
      return { blob, mimeType: meta.mime_type, sizeBytes: meta.size_bytes }
    } catch (err) {
      if (attempt < 2 && shouldRefreshPresignedUrl(err)) {
        meta = normalizePresignedFileMeta(await requestMeta())
        continue
      }
      throw err
    }
  }
  return null
}
