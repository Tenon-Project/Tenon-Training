import { describe, expect, it } from 'vitest'
import { trainingRouteParam } from '../../../frontend/utils/routeParams'

function makeRoute(
  path: string,
  params: Record<string, string | string[] | undefined> = {},
): { path: string; params: Record<string, string | string[] | undefined> } {
  return { path, params }
}

describe('trainingRouteParam', () => {
  it('resolves datasetId from plugin catch-all paths', () => {
    const route = makeRoute('/plugins/training-core/datasets/11111111-2222-3333-4444-555555555555/resources')

    expect(trainingRouteParam(route, 'datasetId')).toBe('11111111-2222-3333-4444-555555555555')
  })

  it('prefers vue-router params when available', () => {
    const route = makeRoute('/plugins/training-core/datasets/from-path/resources', {
      datasetId: 'from-param',
    })

    expect(trainingRouteParam(route, 'datasetId')).toBe('from-param')
  })
})
