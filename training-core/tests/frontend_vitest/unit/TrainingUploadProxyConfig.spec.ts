import { describe, expect, it } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'

const repoRoot = path.resolve(__dirname, '../../../../../../..')
const viteConfig = fs.readFileSync(
  path.join(repoRoot, 'web_develop/vite.config.js'),
  'utf8',
)
const nginxConfig = fs.readFileSync(
  path.join(repoRoot, 'deploy/nginx/default.conf'),
  'utf8',
)

describe('Training upload proxy config', () => {
  // 代理路径段 `/minio` 与 `x-minio-presigned-host` 是跨仓线协议常量
  // （web_develop presignedUpload.ts、nginx、本测试三方共用），不属于
  // 本次 minio→S3 改名范围，刻意保留。
  it('keeps Vite S3 upload proxy on the same origin', () => {
    for (const prefix of ['/s3', '/minio']) {
      expect(viteConfig).toContain(`'${prefix}': s3Proxy('${prefix}')`)
    }
    expect(viteConfig).toContain("target: minioProxyTarget")
    expect(viteConfig).toContain("path.replace(new RegExp('^' + prefix), '')")
    expect(viteConfig).toContain("proxyReq.setHeader('Host', signedHost)")
    expect(viteConfig).toContain("['x-s3-presigned-host', 'x-minio-presigned-host']")
    expect(viteConfig).toContain("s3SignedHostHeaders.forEach((name) => proxyReq.removeHeader(name))")
    expect(viteConfig).toContain("proxyReq.removeHeader('authorization')")
  })

  it('keeps Nginx S3 upload proxy compatible with presigned Host validation', () => {
    expect(nginxConfig).toContain('map $http_x_minio_presigned_host $minio_proxy_host')
    expect(nginxConfig).toContain('"" rustfs:9000')
    expect(nginxConfig).toContain('location /minio/')
    expect(nginxConfig).toContain('set $s3_backend rustfs:9000')
    expect(nginxConfig).toContain('proxy_pass http://$s3_backend')
    expect(nginxConfig).toContain('proxy_set_header Host $minio_proxy_host')
    expect(nginxConfig).toContain('client_max_body_size 0')
    expect(nginxConfig).toContain('proxy_request_buffering off')
  })
})
