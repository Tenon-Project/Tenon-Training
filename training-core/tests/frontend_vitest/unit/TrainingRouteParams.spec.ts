import { describe, expect, it } from 'vitest'

import { trainingRouteParam } from '../../../frontend/utils/routeParams'

type TrainingRouteFixture = {
  path: string
  params: Record<string, string | string[] | undefined>
}

describe('training-core route param resolver', () => {
  it('reads explicit vue-router params when available', () => {
    const route: TrainingRouteFixture = {
      params: { projectId: 'from-param' },
      path: '/plugins/training-core/projects/from-path',
    }

    expect(trainingRouteParam(route, 'projectId')).toBe('from-param')
  })

  it('extracts project id from plugin dynamic catch-all routes', () => {
    const route: TrainingRouteFixture = {
      params: {
        pluginId: 'training-core',
        pageName: ['projects', 'bceef5bf-fd0e-4261-a8b8-b7cd9d21077a'],
      },
      path: '/plugins/training-core/projects/bceef5bf-fd0e-4261-a8b8-b7cd9d21077a',
    }

    expect(trainingRouteParam(route, 'projectId')).toBe('bceef5bf-fd0e-4261-a8b8-b7cd9d21077a')
  })

  it('extracts experiment and job ids from plugin paths', () => {
    expect(trainingRouteParam({
      params: {},
      path: '/plugins/training-core/experiments/exp-1/jobs/submit',
    }, 'experimentId')).toBe('exp-1')

    expect(trainingRouteParam({
      params: {},
      path: '/plugins/training-core/jobs/job-1',
    }, 'jobId')).toBe('job-1')
  })
})
