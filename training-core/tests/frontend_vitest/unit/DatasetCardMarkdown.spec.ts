import { mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import DatasetCardMarkdown from '../../../frontend/components/DatasetCardMarkdown.vue'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

function render(source: string) {
  return mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(DatasetCardMarkdown, { source, showHeader: true }),
    }),
  }), {
    global: {
      plugins: [createVuetify({ components })],
      provide: { pluginFrontendHost: { notify: vi.fn() } },
    },
  })
}

describe('数据集数据卡渲染', () => {
  it('渲染标题与正文段落', () => {
    const wrapper = render('# 情感分类数据集\n\n这是一个用于二分类的中文语料。')
    expect(wrapper.text()).toContain('情感分类数据集')
    expect(wrapper.text()).toContain('二分类的中文语料')
    wrapper.unmount()
  })

  it('元数据区展示 key/value 而不是把整段 YAML 原样输出', () => {
    const wrapper = render('---\nlicense: cc-by-4.0\nlanguage: zh\n---\n\n# 标题\n\n正文。')
    expect(wrapper.text()).toContain('license')
    expect(wrapper.text()).toContain('cc-by-4.0')
    expect(wrapper.text()).toContain('language')
    wrapper.unmount()
  })

  it('空内容时展示空态而不是留白', () => {
    const wrapper = render('')
    expect(wrapper.text().length).toBeGreaterThan(0)
    wrapper.unmount()
  })

  it('不执行正文里的脚本或活跃 HTML', () => {
    const wrapper = render('# 标题\n\n<script>window.__pwned = true</script>\n\n<img src=x onerror="window.__pwned=1">')
    // 原始 HTML 必须被转义成文本，而不是作为标签与事件属性插入 DOM。
    expect(wrapper.html()).not.toContain('<script')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).toContain('<img src=x')
    expect((window as unknown as { __pwned?: boolean }).__pwned).toBeUndefined()
    wrapper.unmount()
  })
})
