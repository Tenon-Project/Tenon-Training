import { describe, expect, it } from 'vitest'
import {
  parseCodeRepositoryList,
  parseProjectName,
  parseTrainingSecretList,
} from '../../../frontend/composables/codeDeliveryParsers.ts'

const repository = {
  id: 'repo-public-id',
  project_id: 'project-1',
  url: 'https://github.com/skyfsj/Tenon-UI.git',
  credential_ref: '',
  default_branch: 'main',
  status: 'active',
  created_at: '2026-08-24T11:00:00Z',
  updated_at: '2026-08-24T11:00:00Z',
}

describe('code delivery response parsers', () => {
  it('parses the real project, repository, and secret envelopes', () => {
    expect(parseProjectName({ name: '视觉验收项目' })).toBe('视觉验收项目')
    expect(parseCodeRepositoryList({ list: [repository] })).toEqual([{
      id: repository.id,
      project_id: repository.project_id,
      url: repository.url,
      credential_ref: repository.credential_ref,
      default_branch: repository.default_branch,
      status: repository.status,
      created_at: repository.created_at,
      updated_at: repository.updated_at,
    }])
    expect(parseTrainingSecretList({ list: [{ name: 'registry', host_secret_ref: 'plugin-secret://ref', revoked_at: null }] })).toEqual([
      { name: 'registry', host_secret_ref: 'plugin-secret://ref', revoked_at: null },
    ])
  })

  it('rejects null envelopes and malformed fields instead of showing a false empty page', () => {
    expect(() => parseProjectName(null)).toThrow()
    expect(() => parseCodeRepositoryList(null)).toThrow()
    expect(() => parseTrainingSecretList({ list: [{ name: 'registry', host_secret_ref: null, revoked_at: null }] })).toThrow()
  })

})
