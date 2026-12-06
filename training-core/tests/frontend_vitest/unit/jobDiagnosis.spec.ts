import { describe, expect, it } from 'vitest'
import { parseJobDiagnosis } from '../../../frontend/composables/jobDiagnosis.ts'

describe('parseJobDiagnosis', () => {
  it('reads the diagnosis summary the jobs endpoint projects for a failed job', () => {
    const summary = parseJobDiagnosis({
      state: 'failed',
      diagnosis_available: true,
      diagnosis_count: 2,
      diagnosis_severity: 'error',
    })

    expect(summary.available).toBe(true)
    expect(summary.count).toBe(2)
    expect(summary.severity).toBe('error')
  })

  it('reports no diagnosis when the job carries none', () => {
    const summary = parseJobDiagnosis({
      state: 'completed',
      diagnosis_available: false,
      diagnosis_count: 0,
      diagnosis_severity: null,
    })

    expect(summary.available).toBe(false)
    expect(summary.count).toBe(0)
    expect(summary.severity).toBeNull()
  })

  it('treats a missing or false flag as no diagnosis even when a count is present', () => {
    expect(parseJobDiagnosis({ diagnosis_count: 3 }).available).toBe(false)
    expect(parseJobDiagnosis({ diagnosis_available: false, diagnosis_count: 3 }).count).toBe(0)
    expect(parseJobDiagnosis({ diagnosis_available: 'true', diagnosis_count: 1 }).available).toBe(false)
  })

  it('rejects an available flag without a usable count instead of showing an empty entry', () => {
    expect(parseJobDiagnosis({ diagnosis_available: true }).available).toBe(false)
    expect(parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: 0 }).available).toBe(false)
    expect(parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: -1 }).available).toBe(false)
    expect(parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: 1.5 }).available).toBe(false)
    expect(parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: '2' }).available).toBe(false)
    expect(parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: Number.MAX_SAFE_INTEGER + 1 }).available).toBe(false)
  })

  it('keeps a real aggregate count beyond one diagnosis page', () => {
    expect(parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: 501, diagnosis_severity: 'warning' }))
      .toEqual({ available: true, count: 501, severity: 'warning' })
  })

  it('keeps the diagnosis available while refusing an unknown severity value', () => {
    const unknown = parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: 1, diagnosis_severity: 'critical' })
    expect(unknown.available).toBe(true)
    expect(unknown.count).toBe(1)
    expect(unknown.severity).toBeNull()

    const missing = parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: 1 })
    expect(missing.available).toBe(true)
    expect(missing.severity).toBeNull()
  })

  it('accepts every severity the backend declares', () => {
    for (const severity of ['error', 'warning', 'info'] as const) {
      expect(parseJobDiagnosis({ diagnosis_available: true, diagnosis_count: 1, diagnosis_severity: severity }).severity).toBe(severity)
    }
  })

  it('degrades malformed payloads to no diagnosis', () => {
    expect(parseJobDiagnosis(null).available).toBe(false)
    expect(parseJobDiagnosis(undefined).available).toBe(false)
    expect(parseJobDiagnosis('failed').available).toBe(false)
    expect(parseJobDiagnosis(['diagnosis_available']).available).toBe(false)
    expect(parseJobDiagnosis(42).available).toBe(false)
  })
})
