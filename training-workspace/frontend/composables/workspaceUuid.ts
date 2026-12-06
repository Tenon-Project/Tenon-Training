export function workspaceUuid(value: unknown): string {
  if (typeof value !== 'string') return ''
  const compact = value.replace(/-/g, '').toLowerCase()
  if (!/^[0-9a-f]{32}$/.test(compact) || !/^(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i.test(value)) return ''
  return `${compact.slice(0, 8)}-${compact.slice(8, 12)}-${compact.slice(12, 16)}-${compact.slice(16, 20)}-${compact.slice(20)}`
}

export function sameWorkspaceUuid(left: unknown, right: unknown): boolean {
  const normalized = workspaceUuid(left)
  return normalized !== '' && normalized === workspaceUuid(right)
}
