import { mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it } from 'vitest'
import LogTail from '../../../frontend/components/LogTail.vue'
import zhCN from '../../../frontend/i18n/zh-CN.json'

describe('日志标题层级', () => {
  it('完整面板不重复日志 Tab 标题，切换预览时恢复独立标题', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div />' } }] })
    await router.push('/')
    const wrapper = mount(LogTail, {
      props: { jobId: '' },
      global: { plugins: [router, createVuetify({ components })], provide: {
        pluginFrontendHost: { hasPermission: () => false },
        pluginSDK: { i18n: (key: string) => key === 'training_core.log.clear' ? zhCN.training_core.log.clear : key },
      } },
    })
    try {
      const toolbar = wrapper.get('.training-log-tail__toolbar')
      expect(toolbar.find('.mdi-console-line').exists()).toBe(false)
      expect(toolbar.findAll('span').some(span => span.text() === '日志')).toBe(false)
      expect(toolbar.text()).toContain('导出日志')
      expect(toolbar.find('[title="暂停"]').exists()).toBe(true)
      expect(toolbar.find('[title="清空"]').exists()).toBe(true)
      await wrapper.setProps({ compact: true })
      expect(toolbar.text()).toContain('日志（最新 100 行）')
      expect(toolbar.find('.mdi-console-line').exists()).toBe(true)
      expect(toolbar.text()).toContain('复制')
      expect(toolbar.text()).toContain('打开完整日志')
      await wrapper.setProps({ compact: false })
      expect(toolbar.text()).not.toContain('日志（最新 100 行）')
      expect(toolbar.find('.mdi-console-line').exists()).toBe(false)
      expect(toolbar.text()).toContain('导出日志')
      expect(toolbar.find('[title="暂停"]').exists()).toBe(true)
      expect(toolbar.find('[title="清空"]').exists()).toBe(true)
    } finally {
      wrapper.unmount()
    }
  })
})
