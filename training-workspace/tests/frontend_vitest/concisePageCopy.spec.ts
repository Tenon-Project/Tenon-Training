import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const pages = [
  [
    "RuntimeTemplateReleaseManager.vue",
    [
      "training_workspace.releaseManager.subtitle"
    ]
  ],
  [
    "WorkspaceManager.vue",
    [
      "training_workspace.manager.subtitle"
    ]
  ],
  [
    "WorkspaceAiGovernance.vue",
    [
      "training_workspace.governance.summary",
      "training_workspace.governance.adminHint"
    ]
  ],
  [
    "WorkspacePrivateEditorEntry.vue",
    [
      "training_workspace.editor.subtitle"
    ]
  ],
  [
    "WorkspaceProjectSelector.vue",
    [
      "training_workspace.projectSelector.subtitle"
    ]
  ]
] as const

describe('concise page introductions', () => {
  it.each(pages)('%s omits redundant introductions', (page, keys) => {
    const source = readFileSync(new URL('../../frontend/' + page, import.meta.url), 'utf8')
    for (const key of keys) expect(source).not.toContain("t('" + key + "'")
  })
})
