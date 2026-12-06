import { describe, expect, it } from 'vitest'
import { parseWorkspaceCatalog, parseWorkspaceOperations, parseWorkspaceTraffic } from '../../frontend/composables/workspaceSessionDetailParsers.ts'

const id = '76805f10-386a-46b1-b94e-eddf28a813b4'
const other = 'b7e6a5f4-0c1d-4e2f-9a3b-5c6d7e8f9a0b'
const traffic = { workspace_id: id, window_count: 1, ingress_bytes: 1024, egress_bytes: 2048,
  peak_connections: 2, active_milliseconds: 1000, rate_limit_events: 0, backpressure_milliseconds: 0, abnormal_disconnects: 0 }
const operation = { id: '1636b628-9b75-4dbd-a4ec-24f42cc385af', workspace_id: id, actor_user_id: 7,
  kind: 'start', state: 'succeeded', attempts: 0, error_code: '', error_message: '', result: {},
  started_at: null, completed_at: null, created_at: '2026-08-20T08:00:00Z', updated_at: '2026-08-20T08:00:00Z' }

describe('会话详情响应边界', () => {
  it('目录仅完整四组数组代表空态，错误或缺字段不伪装为空目录', () => {
    expect(parseWorkspaceCatalog({ projects: [], templates: [], runtime_pools: [], items: [] }).items).toEqual([])
    for (const value of [{}, null, { items: [] }, { status: 0 }, { projects: [], templates: null, runtime_pools: [], items: [] }]) {
      expect(() => parseWorkspaceCatalog(value)).toThrow()
    }
  })
  it('仅明确空数组可作为操作空态，畸形响应拒绝', () => {
    expect(parseWorkspaceOperations({ items: [] }, id)).toEqual([])
    for (const value of [null, {}, { items: null }, { items: {} }, { items: Array(21).fill(operation) }]) {
      expect(() => parseWorkspaceOperations(value, id)).toThrow()
    }
  })

  it('跨资源操作和流量拒绝，紧凑UUID仍归一', () => {
    expect(() => parseWorkspaceOperations({ items: [{ ...operation, workspace_id: other }] }, id)).toThrow()
    expect(() => parseWorkspaceTraffic({ ...traffic, workspace_id: other }, id)).toThrow()
    expect(parseWorkspaceOperations({ items: [{ ...operation, workspace_id: id.replaceAll('-', '') }] }, id)[0].workspace_id).toBe(id)
  })

  it.each([true, '7', -1, 0.5, NaN, Number.MAX_SAFE_INTEGER + 1, null])('非法流量计数%s拒绝', value => {
    expect(() => parseWorkspaceTraffic({ ...traffic, peak_connections: value }, id)).toThrow()
  })

  it('非法日期、尝试次数与结果风险不能显示为有效操作', () => {
    for (const fields of [{ updated_at: 'invalid' }, { attempts: -1 }, { result: { forced_with_unsaved_risk: 'false' } }]) {
      expect(() => parseWorkspaceOperations({ items: [{ ...operation, ...fields }] }, id)).toThrow()
    }
  })
})
