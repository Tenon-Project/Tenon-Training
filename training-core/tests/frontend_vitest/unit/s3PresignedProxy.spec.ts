import { describe, expect, it } from 'vitest'
import {
  S3_PROXY_PREFIX,
  S3_SIGNED_HOST_HEADER,
  proxyPresignedTarget,
  sanitizePresignedHeaders,
  signedHeaderNames,
} from '../../../frontend/composables/s3PresignedProxy.ts'

const SIGNED_URL =
  'http://192.168.1.21:29000/file-distribution/plugin/training-core/code-uploads/p1/u1/source.zip'
  + '?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=c%2F20261212%2Fus-east-1%2Fs3%2Faws4_request'
  + '&X-Amz-Date=20261212T030000Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=host&X-Amz-Signature=abc123'

describe('s3PresignedProxy 预签名 URL 同源代理改写', () => {
  it('绝对 S3 地址改写为 /s3 同源路径并携带签名 Host 头', () => {
    const target = proxyPresignedTarget(SIGNED_URL)
    expect(target.url).toBe(
      `${S3_PROXY_PREFIX}/file-distribution/plugin/training-core/code-uploads/p1/u1/source.zip?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=c%2F20261212%2Fus-east-1%2Fs3%2Faws4_request&X-Amz-Date=20261212T030000Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=host&X-Amz-Signature=abc123`,
    )
    expect(target.headers).toEqual({ [S3_SIGNED_HOST_HEADER]: '192.168.1.21:29000' })
  })

  it('已是 /s3 前缀的相对路径保持路径、不附加头（同源无需签名 Host）', () => {
    const target = proxyPresignedTarget('/s3/file-distribution/plugin/training-core/a/b.zip?X-Amz-Signature=abc')
    expect(target.url).toBe('/s3/file-distribution/plugin/training-core/a/b.zip?X-Amz-Signature=abc')
    expect(target.headers).toEqual({})
  })

  it('非 http(s) 输入原样返回且不带头', () => {
    expect(proxyPresignedTarget('not-a-url')).toEqual({ url: 'not-a-url', headers: {} })
    expect(proxyPresignedTarget('')).toEqual({ url: '', headers: {} })
  })

  it('非法 URL 原样返回且不带头', () => {
    expect(proxyPresignedTarget('http://').headers).toEqual({})
  })

  it('signedHeaderNames 解析小写头名集合', () => {
    expect(signedHeaderNames(SIGNED_URL)).toEqual(new Set(['host']))
    expect(signedHeaderNames('http://h/x?X-Amz-SignedHeaders=host;content-type')).toEqual(new Set(['host', 'content-type']))
    expect(signedHeaderNames('http://h/x')).toEqual(new Set())
  })

  it('sanitizePresignedHeaders 丢弃未签名的 x-amz-* 头，保留其余头', () => {
    const cleaned = sanitizePresignedHeaders(
      { 'X-Amz-Content-Sha256': 'UNSIGNED', 'X-Amz-Meta-Extra': 'x', 'Content-Type': 'application/octet-stream' },
      SIGNED_URL,
    )
    expect(cleaned).toEqual({ 'Content-Type': 'application/octet-stream' })
  })
})
