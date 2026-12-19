import { frontendPath } from '@plugin-test-paths'
import { describe, expect, it } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'
import { parseHpoStudies, parseHpoStudy, parseHpoTrials } from '@plugin/composables/hpoParsers'

const pluginRoot = frontendPath(__dirname)

function readPluginSource(relativePath: string): string {
  return fs.readFileSync(path.join(pluginRoot, relativePath), 'utf8')
}

const study = {
  id: 'study-1',
  project_id: 'project-1',
  experiment_id: 'experiment-1',
  name: 'vision-search',
  strategy: 'asha',
  objective_metric: 'loss',
  direction: 'minimize',
  max_trials: 10,
  max_concurrent_trials: 2,
  max_total_gpu_hours: '0',
  state: 'pending_approval',
  search_space: {
    learning_rate: { type: 'log', minval: '0.0001', maxval: '0.1' },
    optimizer: { type: 'categorical', vals: ['adam', 'sgd'] },
    batch_size: { type: 'categorical', vals: [16, 32] },
  },
  job_template: { entrypoint: 'python train.py', gpu_request: { count: 1, kind: 'gpu' } },
  asha_num_rungs: 3,
  asha_divisor: 4,
  asha_rung_interval: 100,
  created_by_user_id: 7,
  created_at: '2026-08-26T00:00:00Z',
  updated_at: '2026-08-26T00:00:00Z',
  trial_count: 2,
  completed_trial_count: 1,
  best_objective_value: '0.25',
  best_trial_no: 2,
  approval_id: 'approval-1',
}

describe('Training HPO frontend wiring', () => {
  it('parses real study summaries, approval responses, and primitive categorical values', () => {
    expect(parseHpoStudy(study)).toMatchObject({
      trial_count: 2,
      best_objective_value: '0.25',
      approval_id: 'approval-1',
    })
    expect(parseHpoStudies([study])).toHaveLength(1)
    expect(() => parseHpoStudy({ ...study, unexpected: true })).toThrow()
  })

  it('accepts the log-scale base field returned by the backend for log parameters', () => {
    const withBase = {
      ...study,
      search_space: {
        learning_rate: { type: 'log', minval: '0.0001', maxval: '0.1', base: 10 },
      },
    }
    expect(parseHpoStudy(withBase).search_space.learning_rate).toMatchObject({
      type: 'log',
      minval: 0.0001,
      maxval: 0.1,
      base: 10,
    })
    // base 为非数值时应被拒绝，而不是静默丢弃或渲染
    expect(() => parseHpoStudy({
      ...study,
      search_space: { learning_rate: { type: 'log', minval: '0.0001', maxval: '0.1', base: 'abc' } },
    })).toThrow()
  })

  it('rejects malformed trial payloads instead of rendering untyped response data', () => {
    expect(parseHpoTrials([{
      id: 'trial-1', study_id: 'study-1', project_id: 'project-1', trial_no: 1,
      state: 'completed', params: { learning_rate: 0.01 }, objective_value: '0.4',
      rung: 1, pruned: false, failure_type: '', job_id: 'job-1',
    }])).toHaveLength(1)
    expect(() => parseHpoTrials([{ id: 'trial-1', study_id: 'study-1', project_id: 'project-1', trial_no: '1', state: 'completed', params: {} }])).toThrow()
  })
  it('接受后端固定超参数的合法val，保留0和false，缺失值拒绝', () => {
    for (const val of [0, false, 'adam', ['x'], { value: 1 }]) {
      expect(parseHpoStudy({ ...study, search_space: { fixed: { type: 'const', val } } }).search_space.fixed.val).toEqual(val)
    }
    expect(() => parseHpoStudy({ ...study, search_space: { fixed: { type: 'const' } } })).toThrow()
    expect(() => parseHpoStudy({ ...study, search_space: { fixed: { type: 'const', val: null } } })).toThrow()
  })

  it('keeps desktop detail in a temporary right-side drawer and narrow detail in the shared sheet', () => {
    const page = readPluginSource('TrainingHpoStudyList.vue')
    const detail = readPluginSource('components/HpoStudyDetailPanel.vue')
    expect(page).toContain('v-model="detailDrawer"')
    expect(page).toContain('location="right"')
    const drawer = page.match(/<v-navigation-drawer\b[^>]*>/)?.[0] || ''
    expect(drawer).toContain('temporary')
    expect(drawer).toContain('width="680"')
    expect(page).toContain('class="training-hpo__drawer"')
    expect(page).toContain('v-model="detailSheet"')
    expect(page).toContain('class="sm-bottom-sheet"')
    expect(page).toContain(':close-on-back="false"')
    expect(page).not.toContain('training-hpo__inline-detail')
    expect(page).toContain('mobileDetailSheet')
    expect(detail).toContain('sm-detail-panel--scrollable')
    expect(detail).toContain('PluginSheetHandle')
    expect(detail).toContain('PluginExpandableTitle')
    expect(page).toContain("import { formatDateTime } from './composables/useFormatting.ts'")
    expect(page).toContain('text-transform: none !important')
    expect(readPluginSource('composables/useHpoStudyDetails.ts')).toContain('trainingEndpoints.hpo.trials')
    expect(page).toContain('useHpoStudyCatalog')
    expect(readPluginSource('composables/useHpoStudyCatalog.ts')).toContain('parseHpoStudies')
    expect(page).toContain('training_core.hpo.detailPanel.trialLabel')
    expect(detail).toContain('training_core.hpo.detailPanel.noTrendData')
    expect(detail).toContain('class="hpo-detail__overview"')
    expect(detail).toContain('class="hpo-detail__results-grid"')
    expect(detail).toContain('const visibleTrials = computed')
    expect(detail).toContain('function formatParamValue')
    expect(detail).toContain('text-transform: none !important')
    expect(detail).toContain('grid-template-columns: minmax(88px, .95fr) minmax(64px, .65fr) minmax(90px, 1.1fr)')
    expect(detail).toContain('rgb(var(--v-theme-surface))')
    expect(page).not.toContain('max_total_gpu_hours')
    expect(detail).not.toContain('max_total_gpu_hours')
  })
})
