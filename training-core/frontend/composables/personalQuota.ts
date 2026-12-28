export interface PersonalQuota {
  userId: number
  configured: boolean
  unlimited: boolean
  total: string | null
  used: string
  reserved: string
  remaining: string | null
  overQuota: boolean
}

function decimalAmount(value: unknown, allowNegative = false): string {
  // The API emits exact decimal strings. Don't round GPU hours through Number.
  if (typeof value !== 'string' || !/^-?\d+(?:\.\d+)?$/.test(value) || (!allowNegative && value.startsWith('-'))) {
    throw new Error('invalid quota amount')
  }
  return value
}

export function formatQuotaAmount(value: string): string {
  if (!value.includes('.')) return value
  return value.replace(/0+$/, '').replace(/\.$/, '')
}

/** Validate the self-only API response; malformed/missing data is never shown as zero or unlimited. */
export function parsePersonalQuota(value: unknown): PersonalQuota {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('invalid personal quota')
  const row = value as Record<string, unknown>
  if (typeof row.user_id !== 'number' || !Number.isSafeInteger(row.user_id) || row.user_id <= 0
      || typeof row.configured !== 'boolean' || typeof row.unlimited !== 'boolean' || typeof row.over_quota !== 'boolean') {
    throw new Error('invalid personal quota metadata')
  }
  const total = row.total_gpu_hours_per_month === null ? null : decimalAmount(row.total_gpu_hours_per_month)
  const remaining = row.remaining_this_cycle === null ? null : decimalAmount(row.remaining_this_cycle, true)
  const used = decimalAmount(row.used_this_cycle)
  const reserved = decimalAmount(row.reserved_this_cycle)
  if ((total === null) !== row.unlimited || (remaining === null) !== row.unlimited) {
    throw new Error('inconsistent unlimited quota')
  }
  if (!row.configured && (row.unlimited || row.over_quota || [total, remaining, used, reserved].some(amount => amount === null || formatQuotaAmount(amount) !== '0'))) {
    throw new Error('inconsistent unconfigured quota')
  }
  return { userId: row.user_id, configured: row.configured, unlimited: row.unlimited, total, used, reserved, remaining, overQuota: row.over_quota }
}
