/** 将 UUID 归一为无连字符小写，供不同来源（API/路由参数）的 ID 比较。 */
export function canonicalUuid(value: string): string {
  return value.replace(/-/g, '').toLowerCase()
}

/** 将 32 位无连字符或 36 位 UUID 归一为小写标准带连字符 8-4-4-4-12 格式，供后端路径与流标识匹配。 */
export function standardUuid(value: string): string {
  const raw = value.trim().toLowerCase()
  const compact = raw.replace(/-/g, '')
  if (/^[0-9a-f]{32}$/.test(compact)) {
    return `${compact.slice(0, 8)}-${compact.slice(8, 12)}-${compact.slice(12, 16)}-${compact.slice(16, 20)}-${compact.slice(20)}`
  }
  return raw
}

/** 比较两个 UUID 是否在归一化后相等；空串一律视为不相等。 */
export function sameUuid(first: string, second: string): boolean {
  return Boolean(first && second) && canonicalUuid(first) === canonicalUuid(second)
}
