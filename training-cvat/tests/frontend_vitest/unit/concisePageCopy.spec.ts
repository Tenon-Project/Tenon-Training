import { frontendPath } from '@plugin-test-paths'
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const pages = [
  ['CvatImportRuns.vue', ['training_cvat.runs.subtitle', 'training_cvat.common.eyebrow']],
  [
    "CvatConnections.vue",
    [
      "training_cvat.connections.subtitle",
      "training_cvat.common.eyebrow"
    ]
  ],
  [
    "CvatImportWizard.vue",
    [
      "training_cvat.wizard.subtitle",
      "training_cvat.common.eyebrow"
    ]
  ],
  [
    "CvatImportDetail.vue",
    [
      "training_cvat.detail.sidebar.factsSubtitle",
      "training_cvat.detail.eyebrow"
    ]
  ]
] as const

describe('concise page introductions', () => {
  it.each(pages)('%s omits redundant introductions', (page, keys) => {
    const source = readFileSync(frontendPath(__dirname, page), 'utf8')
    for (const key of keys) expect(source).not.toContain("t('" + key + "'")
  })
})
