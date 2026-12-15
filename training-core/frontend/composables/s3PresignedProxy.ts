/**
 * S3 存储预签名 URL 到面板同源反向代理目标的统一转换。
 *
 * 预签名 URL 的 host 指向 S3 存储内网地址，浏览器无法直连（跨源网络策略拦截）。
 * 前端统一改写为同源 `/s3/<path>?<签名 query>`，并用 `X-S3-Presigned-Host` 头
 * 携带原始 host；nginx `/s3` 位置据此重写 Host 后转发，保持 SigV4 签名有效。
 */

/** S3 存储同源反向代理路径前缀（对应 nginx `/s3` 位置）。 */
export const S3_PROXY_PREFIX = '/s3'
/** 携带 SigV4 签名内原始 S3 host 的请求头（正常链路前端必带）。 */
export const S3_SIGNED_HOST_HEADER = 'X-S3-Presigned-Host'

export interface S3ProxyTarget {
  /** 改写后的请求 URL（命中代理时为相对路径，否则保持原值）。 */
  url: string
  /** 需要附加的请求头（未改写时为空对象）。 */
  headers: Record<string, string>
}

/**
 * 将 S3 预签名 URL 改写为面板同源反向代理 URL。
 *
 * @param rawUrl 后端返回的预签名 URL（http/https 绝对地址或已是相对代理路径）
 * @returns 代理 URL 与必须附加的请求头
 */
export function proxyPresignedTarget(rawUrl: string): S3ProxyTarget {
  if (!/^https?:\/\//i.test(rawUrl)) return { url: rawUrl, headers: {} }
  let parsed: URL
  try {
    parsed = new URL(rawUrl)
  } catch {
    return { url: rawUrl, headers: {} }
  }
  if (!parsed.host) return { url: rawUrl, headers: {} }
  const pathAndQuery = `${parsed.pathname}${parsed.search}`
  if (parsed.pathname.startsWith(`${S3_PROXY_PREFIX}/`)) {
    return { url: pathAndQuery, headers: { [S3_SIGNED_HOST_HEADER]: parsed.host } }
  }
  return { url: `${S3_PROXY_PREFIX}${pathAndQuery}`, headers: { [S3_SIGNED_HOST_HEADER]: parsed.host } }
}

/**
 * 解析预签名 URL 中 SigV4 签名实际覆盖的请求头名集合。
 *
 * @param rawUrl 携带 `X-Amz-SignedHeaders` 查询参数的预签名 URL
 * @returns 小写头名集合；无法解析时返回空集合
 */
export function signedHeaderNames(rawUrl: string): Set<string> {
  try {
    const signed = new URL(rawUrl).searchParams.get('X-Amz-SignedHeaders') || ''
    return new Set(signed.split(';').map(item => item.trim().toLowerCase()).filter(Boolean))
  } catch {
    return new Set()
  }
}

/**
 * 剔除未参与签名的 `x-amz-*` 头。
 *
 * 额外发送签名未覆盖的 `x-amz-*` 头会导致签名校验失败，
 * 因此仅保留签名覆盖的头与非 `x-amz-*` 头。
 *
 * @param headers 候选请求头
 * @param rawUrl 对应预签名 URL（用于读取签名头集合）
 * @returns 过滤后的请求头
 */
export function sanitizePresignedHeaders(headers: Record<string, string>, rawUrl: string): Record<string, string> {
  const signedHeaders = signedHeaderNames(rawUrl)
  return Object.entries(headers).reduce<Record<string, string>>((acc, [name, value]) => {
    const normalized = name.toLowerCase()
    if (normalized.startsWith('x-amz-') && !signedHeaders.has(normalized)) return acc
    acc[name] = value
    return acc
  }, {})
}
