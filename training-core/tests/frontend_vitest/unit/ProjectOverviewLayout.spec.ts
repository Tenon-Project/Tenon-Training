import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import { cwd } from 'node:process'
import { describe, expect, it } from 'vitest'

const require = createRequire(resolve(cwd(), 'package.json'))
const { compileStyle, parse } = require('@vue/compiler-sfc') as {
  parse: (source: string) => { descriptor: { styles: Array<{ content: string }> } }
  compileStyle: (options: { source: string; filename: string; id: string; scoped: boolean }) => { errors: unknown[]; code: string }
}
function style(file: string): string {
  const source = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend', file), 'utf8')
  const { descriptor } = parse(source)
  const result = compileStyle({ source: descriptor.styles[0]!.content, filename: file, id: 'data-v-project-layout', scoped: true })
  expect(result.errors).toEqual([])
  return result.code
}

describe('project overview proportions', () => {
  it('uses the same opaque theme surface for project quota and the adjacent overview cards', () => {
    const css = style('components/ProjectOverview.vue')
    expect(css).toMatch(/\.project-overview__quota\[data-v-project-layout\][^{]*\{[^}]*background: rgb\(var\(--v-theme-surface\)\)/)
    expect(css).toMatch(/\.project-overview__design-card\[data-v-project-layout\][^{]*\{[^}]*background: rgb\(var\(--v-theme-surface\)\)/)
  })

  it('给项目表格统一主题表面并为异步内容保留高度', () => {
    expect(style('TrainingProjectsList.vue')).toMatch(/\.training-projects__table-surface[^{]*\{[^}]*background: rgb\(var\(--v-theme-surface\)\)/)
    expect(style('components/ProjectPanelPlaceholder.vue')).toMatch(/\.project-panel-placeholder[^{]*\{[^}]*min-height: 320px/)
    const source = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/TrainingProjectDetail.vue'), 'utf8')
    expect(source.match(/loadingComponent: ProjectPanelPlaceholder/g)).toHaveLength(5)
    expect(source.match(/errorComponent: ProjectPanelPlaceholder/g)).toHaveLength(5)
  })
  it('tightens member rows and settings spacing without replacing navigation', () => {
    const memberCss = style('components/ProjectMembers.vue')
    expect(memberCss).toMatch(/\.project-members__mobile-card[^{]*\{[^}]*padding: 10px 0;[^}]*border-bottom:/)
    expect(memberCss).not.toMatch(/\.project-members__mobile-card[^{]*\{[^}]*border-radius:/)
    expect(style('components/ProjectSettingsPanel.vue')).toContain('padding-block: 0')
    const notification = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/ProjectNotificationPreferences.vue'), 'utf8')
    expect(notification).toContain('v-model="draft.enabled" color="primary" density="comfortable"')
    expect(notification).toContain('justify-end mt-4')
  })

  it('shares project tabs and keeps code content inside the same surface', () => {
    const source = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/TrainingProjectDetail.vue'), 'utf8')
    const panel = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/ProjectCodeWorkspace.vue'), 'utf8')
    expect(source).toContain('<v-window-item value="code" eager :transition="false" :reverse-transition="false">')
    expect(source).toContain('<ProjectCodeWorkspace v-if="canOpenCode && codeVisited"')
    expect(panel).not.toContain('<v-tabs')
    expect(panel).not.toContain('<h1')
    expect(style('components/ProjectCodeWorkspace.vue')).toContain('project-code-workspace')
  })

  it('keeps summary statistics in one level without a second enclosing card', () => {
    const css = style('components/ProjectOverview.vue')
    const section = css.match(/\.project-overview__stats-section[^{]*\{([^}]+)\}/)?.[1]
    expect(section).toBeDefined()
    expect(section).not.toMatch(/border|padding|background/)
    expect(css).toMatch(/\.project-overview__stat-card[^{]*\{[^}]*background: rgb\(var\(--v-theme-surface\)\)/)
    expect(css).toMatch(/\.project-overview__design-card-heading[^{]*\{[^}]*min-height: 50px/)
    expect(css).toMatch(/\.project-overview__design-facts[^{]*\{[^}]*margin: 12px 0 0;\s*gap: 8px/)
  })

  it('lets the project header grow with content rather than enforcing a tall empty hero', () => {
    const css = style('components/ProjectDetailHero.vue')
    expect(css).not.toContain('min-height: 160px')
    expect(css).toContain('font-size: 24px')
    expect(css).toContain('grid-template-columns: minmax(0, 1fr) auto')
    expect(css).not.toContain('.project-detail-hero__icon')
    expect(css).not.toContain('.project-detail-hero__card')
    expect(css).toContain('font-size: 20px')
  })

  it('resets divider spacing only inside the project detail surface', () => {
    const css = style('TrainingProjectDetail.vue')
    expect(css).toMatch(/\.training-project-detail__surface\[data-v-project-layout\] >\s+\.v-divider/)
    expect(css).toContain('.training-project-detail__overview[data-v-project-layout] .project-overview__design-card > .v-divider')
    expect(css).not.toMatch(/(?:^|\n)\.v-divider\s*\{/)
  })

  it('avoids nested tab cards and uses a unified code repository shell with compact commit rows', () => {
    const detail = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/TrainingProjectDetail.vue'), 'utf8')
    expect(detail).not.toContain('training-project-detail__tab-card')
    expect(detail).toContain('<TrainingDatasetList ref="datasetPanel" :key="projectId" :active="activeTab === \'datasets\'" embedded />')
    expect(detail).toContain('<TrainingEnvPresetList ref="envPresetPanel" :key="projectId" :active="activeTab === \'env-presets\'" embedded />')

    const codeHeader = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/code/CodeRepositoryHeader.vue'), 'utf8')
    const codeWorkspace = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/ProjectCodeWorkspace.vue'), 'utf8')
    const commitList = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/code/CodeCommitList.vue'), 'utf8')
    expect(codeHeader).toContain('code-repository-header__clone')
    expect(codeWorkspace).toContain('project-code-workspace__commit-banner')
    expect(codeWorkspace).toContain('project-code-workspace__history-btn')
    expect(commitList).not.toContain('<v-table')
    expect(commitList).toContain('code-commit-list__items')

    const envDialog = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/EnvPresetEditDialog.vue'), 'utf8')
    expect(envDialog.indexOf('env-preset-container-image-select')).toBeLessThan(envDialog.indexOf('env-preset-dialog__advanced'))
  })
})
