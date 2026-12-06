import { describe, expect, it } from 'vitest'
import { parseDatasetSchema } from '../../frontend/composables/datasetSchemaParsers.ts'

const version = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const schema = {
  id: 'schema-1', dataset_version_id: version, project_id: 'project-1', schema_hash: 'f'.repeat(64),
  fields_json: [{ name: 'image', type: 'string', nullable: false }], inferred: false,
  source_profile_id: null, created_by_id: 1, created_at: '2026-10-07T00:00:00Z',
}

describe('dataset schema response boundary', () => {
  it('accepts only an actual null empty response and the routed version', () => {
    expect(parseDatasetSchema(null, version)).toBeNull()
    expect(parseDatasetSchema(schema, version.replaceAll('-', '').toUpperCase())).toEqual(schema)
    expect(() => parseDatasetSchema(schema, 'foreign-version')).toThrow()
  })
  it.each([
    undefined, {}, [], { ...schema, unexpected: true }, { ...schema, inferred: 'false' },
    { ...schema, fields_json: [{ name: 3, type: 'str', nullable: true }] },
    { ...schema, fields_json: [{ name: 'image', type: 'str', nullable: 'false' }] },
    { ...schema, fields_json: [{ name: 'image', type: 'str', nullable: false, unexpected: true }] },
  ])('rejects malformed responses instead of showing an empty schema', value => {
    expect(() => parseDatasetSchema(value, version)).toThrow()
  })
})
