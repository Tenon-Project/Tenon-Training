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

describe('日志主题样式作用域', () => {
  it('工具栏与正文用自然间距分组，日志高度随视口受限', () => {
    const source = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/LogTail.vue'), 'utf8')
    const { descriptor } = parse(source)
    const compiled = compileStyle({ source: descriptor.styles[0]!.content, filename: 'LogTail.vue', id: 'data-v-log-spacing-test', scoped: true })
    expect(compiled.errors).toEqual([])
    expect(source).not.toContain('<v-card')
    expect(source).not.toContain('<v-divider')
    expect(source).toContain('<section class="training-log-tail"')
    expect(compiled.code).toMatch(/\.training-log-tail__toolbar[^\{]*\{[^}]*min-height: 50px;\s*padding: 8px 12px 8px 14px;/)
    expect(compiled.code).toContain('block-size: clamp(18rem, 65vh, 46rem)')
    expect(compiled.code).toContain('block-size: clamp(18rem, 65dvh, 46rem)')
    expect(compiled.code).toMatch(/\.training-log-tail__content[^\{]*\{[^}]*overflow: auto;/)
    expect(source).toContain('name="no-logs"')
    expect(source).toContain('name="no-search-results"')
    expect(compiled.code).toMatch(/\.training-log-tail--compact[^\{]*\.training-log-tail__toolbar[^\{]*\{\s*min-height: 48px;/)
    expect(compiled.code).toMatch(/\.training-log-tail--compact[^\{]*\.training-log-tail__empty[^\{]*\{\s*height: auto;\s*min-height: 96px;/)
  })

  it('暗色变量继承宿主主题且仅作用于日志区域', () => {
    const source = readFileSync(resolve(cwd(), '../src/plugins/training/training-core/frontend/components/LogTail.vue'), 'utf8')
    const { descriptor } = parse(source)
    const style = descriptor.styles[0]!
    const compiled = compileStyle({ source: style.content, filename: 'LogTail.vue', id: 'data-v-log-theme-test', scoped: true })
    expect(compiled.errors).toEqual([])
    expect(compiled.code).toContain('.v-theme--dark .training-log-tail[data-v-log-theme-test]')
    expect(compiled.code).not.toMatch(/(?:^|\n)\.v-theme--dark\s*\{/)
    expect(compiled.code).toContain('--training-log-background: #0d131f')
    expect(compiled.code).toContain('--training-log-foreground: rgb(var(--v-theme-on-surface))')
  })
})
