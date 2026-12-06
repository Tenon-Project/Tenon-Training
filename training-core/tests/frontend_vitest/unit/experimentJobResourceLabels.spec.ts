import { describe, expect, it } from 'vitest'
import { joinDatasetLabels, parseJobResourceLabels, repositoryDisplayName } from '../../../frontend/composables/experimentJobLabels.ts'

describe('repositoryDisplayName', () => {
  it.each([
    ['animals-classification', 'animals-classification'],
    ['https://fixture-user:fixture-password@git.example.invalid/team/roads.git?token=fixture-token#private', 'roads'],
    ['git@git.example.invalid:team/roads.git', 'roads'],
    ['https://fixture-user:fixture-password@git.example.invalid?token=fixture-token', 'git.example.invalid'],
    ['https://fixture-user:fixture-password@', ''],
    ['file://fixture-user:fixture-password@git.example.invalid', ''],
  ])('仓库名称不回显URL凭据和查询参数 %s', (value, expected) => {
    expect(repositoryDisplayName(value)).toBe(expected)
  })
})

describe('parseJobResourceLabels', () => {
  it('reads the readable labels the jobs endpoint already projects', () => {
    const labels = parseJobResourceLabels({
      env_preset_version_id: 'ebe89841-ae3a-5d95-a95e-98b1baca5941',
      env_preset_version_label: 'PyTorch CUDA Runtime v1',
      dataset_version_ids: ['6daf02d9-2293-584c-b372-9e3f24b9cae1'],
      dataset_version_labels: ['ImageNet Mini v2026.08'],
    })

    expect(labels.envLabel).toBe('PyTorch CUDA Runtime v1')
    expect(labels.datasetLabels).toEqual(['ImageNet Mini v2026.08'])
    expect(labels.hasEnvPresetVersion).toBe(true)
    expect(labels.datasetVersionCount).toBe(1)
  })

  it('trims labels and drops blank entries without shifting the count', () => {
    const labels = parseJobResourceLabels({
      env_preset_version_id: 'x',
      env_preset_version_label: '  PyTorch CUDA Runtime v1  ',
      dataset_version_ids: ['a', 'b', 'c'],
      dataset_version_labels: ['  ImageNet Mini v2026.08  ', '   ', null],
    })

    expect(labels.envLabel).toBe('PyTorch CUDA Runtime v1')
    expect(labels.datasetLabels).toEqual(['ImageNet Mini v2026.08'])
    expect(labels.datasetVersionCount).toBe(3)
  })

  it('falls back to the reference count when the backend omits readable labels', () => {
    const labels = parseJobResourceLabels({
      env_preset_version_id: 'ebe89841-ae3a-5d95-a95e-98b1baca5941',
      dataset_version_ids: ['a', 'b'],
    })

    expect(labels.envLabel).toBe('')
    expect(labels.datasetLabels).toEqual([])
    expect(labels.hasEnvPresetVersion).toBe(true)
    expect(labels.datasetVersionCount).toBe(2)
  })

  it('reports no configuration when the job row carries no resource references at all', () => {
    const labels = parseJobResourceLabels({ id: 'job-1', state: 'queued' })

    expect(labels.envLabel).toBe('')
    expect(labels.datasetLabels).toEqual([])
    expect(labels.hasEnvPresetVersion).toBe(false)
    expect(labels.datasetVersionCount).toBe(0)
  })

  it('rejects malformed label payloads instead of rendering them', () => {
    expect(parseJobResourceLabels(null).envLabel).toBe('')
    expect(parseJobResourceLabels(undefined).datasetLabels).toEqual([])
    expect(parseJobResourceLabels('not-a-record').envLabel).toBe('')
    expect(parseJobResourceLabels(['a']).envLabel).toBe('')

    const wrongTypes = parseJobResourceLabels({
      env_preset_version_label: 42,
      env_preset_version_id: { id: 'x' },
      dataset_version_labels: 'ImageNet Mini v2026.08',
      dataset_version_ids: { 0: 'a' },
    })
    expect(wrongTypes.envLabel).toBe('')
    expect(wrongTypes.datasetLabels).toEqual([])
    expect(wrongTypes.hasEnvPresetVersion).toBe(false)
    expect(wrongTypes.datasetVersionCount).toBe(0)
  })

  it('keeps every dataset version readable when a job consumes more than one', () => {
    const labels = parseJobResourceLabels({
      dataset_version_ids: ['a', 'b'],
      dataset_version_labels: ['ImageNet Mini v2026.08', 'animals v3'],
    })

    expect(labels.datasetLabels).toEqual(['ImageNet Mini v2026.08', 'animals v3'])
    expect(joinDatasetLabels(labels.datasetLabels)).toBe('ImageNet Mini v2026.08, animals v3')
  })

  it('returns an empty string for joining when there are no dataset labels', () => {
    expect(joinDatasetLabels([])).toBe('')
  })
})
