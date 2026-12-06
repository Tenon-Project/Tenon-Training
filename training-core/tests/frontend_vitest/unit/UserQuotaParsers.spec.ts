import { describe, expect, it } from 'vitest'
import { parseUserQuotaCatalog, parseUserQuotaOverview } from '../../../frontend/composables/userQuotaParsers.ts'

const projectId = '11111111-1111-4111-8111-111111111111'

const catalog = {
  items: [{
    key: `7:${projectId}`,
    user_id: 7,
    user_label: 'Training Admin',
    project_id: projectId,
    project_name: 'Vision project',
    project_slug: 'vision-project',
  }],
  truncated: false,
}

const overview = {
  selected: {
    user: { id: 7, label: 'Training Admin' },
    project: { id: projectId, name: 'Vision project', slug: 'vision-project' },
  },
  summary: {
    gpu_cards: { quota: 4, used: 2, remaining: 2 },
    runtime_instances: { quota: 3, used: 1, remaining: 2 },
    training_concurrency: { quota: 2, used: 2, remaining: 0 },
    workspace_concurrency: { quota: 1, used: 0, remaining: 1 },
    persistent_storage: { quota_bytes: 10737418240, used_bytes: 6442450944, remaining_bytes: 4294967296 },
  },
  gpu_quotas: [{
    vendor: 'nvidia', model: 'H100', memory_gb: 80, free: 2, total: 4,
    quota: 4, used: 2, remaining: 2,
  }],
  runtime_instance_quotas: [{ type: 'code-server', quota: 3, used: 1, remaining: 2 }],
  storage_quotas: [{ type: 'shared', quota_bytes: 10737418240, used_bytes: 6442450944, remaining_bytes: 4294967296 }],
  sources: {
    jobs: { state: 'fresh' },
    scheduler: { state: 'fresh' },
    workspace: { state: 'fresh' },
  },
  notes: { gpu_model_is_inventory_only: true },
}

describe('user quota frontend contracts', () => {
  it('parses the catalog and overview without exposing internal fields', () => {
    expect(parseUserQuotaCatalog(catalog).items[0].project_id).toBe(projectId)
    const parsed = parseUserQuotaOverview(overview)
    expect(parsed.summary.persistent_storage.used_bytes).toBe(6442450944)
    expect(parsed.gpu_quotas[0].model).toBe('H100')
  })

  it('keeps over-quota remaining values representable', () => {
    const parsed = parseUserQuotaOverview({
      ...overview,
      summary: { ...overview.summary, training_concurrency: { quota: 1, used: 2, remaining: -1 } },
    })
    expect(parsed.summary.training_concurrency.remaining).toBe(-1)
  })

  it('rejects unknown fields, non-canonical ids, and negative usage', () => {
    expect(() => parseUserQuotaCatalog({ ...catalog, extra: true })).toThrow()
    expect(() => parseUserQuotaOverview({ ...overview, extra: true })).toThrow()
    expect(() => parseUserQuotaOverview({
      ...overview,
      selected: { ...overview.selected, project: { ...overview.selected.project, id: projectId.replaceAll('-', '') } },
    })).toThrow()
    expect(() => parseUserQuotaOverview({
      ...overview,
      gpu_quotas: [{ ...overview.gpu_quotas[0], used: -1 }],
    })).toThrow()
  })
})
