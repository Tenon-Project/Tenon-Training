import { describe, expect, it } from 'vitest'
import { parseManagedRepositoryCapabilities, parseManagedRepositoryOperation, parseManagedRepositoryOperations } from '../../../frontend/composables/managedRepositoryParsers.ts'

const project = '22222222-2222-4222-8222-222222222222'
const operation = { id: '11111111-1111-4111-8111-111111111111', project_id: project,
  repository_id: '33333333-3333-4333-8333-333333333333', name: 'classifier', state: 'queued', error_code: '', version: 1,
  attempts: 2, updated_at: '2026-12-09T00:00:00+08:00' }

describe('Managed repository responses', () => {
  it('accepts scoped operations and capability booleans', () => {
    expect(parseManagedRepositoryOperation(operation, project)).toEqual(operation)
    expect(parseManagedRepositoryCapabilities({ project_id: project, available: false }, project)).toBe(false)
  })

  it.each([
    { ...operation, project_id: '44444444-4444-4444-8444-444444444444' },
    { ...operation, id: 'not-a-uuid' }, { ...operation, version: true }, { ...operation, version: 2 ** 53 },
    { ...operation, state: 'available' }, { ...operation, state: 'failed' },
    { ...operation, error_code: 'private provider diagnostic' }, { ...operation, actor_user_id: 1 },
    { ...operation, attempts: -1 }, { ...operation, attempts: true }, { ...operation, updated_at: 'not-a-date' },
  ])('rejects unscoped, malformed or expanded operations', value => {
    expect(() => parseManagedRepositoryOperation(value, project)).toThrow()
  })

  it('rejects a receipt from another operation', () => {
    expect(() => parseManagedRepositoryOperation(operation, project, operation.repository_id)).toThrow()
  })

  it.each([
    { project_id: project, available: 'true' }, { project_id: project, available: true, url: 'https://private.test' },
    { project_id: operation.id, available: true },
  ])('does not infer provider availability', value => {
    expect(() => parseManagedRepositoryCapabilities(value, project)).toThrow()
  })

  it('accepts only complete, duplicate-free unfinished pages', () => {
    const value = { project_id: project, page: 1, page_size: 20, total: 1, list: [operation] }
    expect(parseManagedRepositoryOperations(value, project, 1)).toEqual({ list: [operation], total: 1 })
    for (const changed of [{ ...value, page: 2 }, { ...value, total: 2 }, { ...value, total: 2, list: [operation, operation] },
      { ...value, list: [{ ...operation, state: 'completed' }] }]) {
      expect(() => parseManagedRepositoryOperations(changed, project, 1)).toThrow()
    }
  })
})
