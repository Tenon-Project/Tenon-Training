/** 将 UUID 归一为无连字符小写，供不同来源（API/路由参数）的 ID 比较。 */
export function canonicalUuid(value: string): string {
  return value.replace(/-/g, '').toLowerCase()
}

/** 比较两个 UUID 是否在归一化后相等；空串一律视为不相等。 */
export function sameUuid(first: string, second: string): boolean {
  return Boolean(first && second) && canonicalUuid(first) === canonicalUuid(second)
}
