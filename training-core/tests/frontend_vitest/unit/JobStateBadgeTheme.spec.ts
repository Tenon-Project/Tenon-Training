import { mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it } from 'vitest'
import JobStateBadge from '@plugin/components/JobStateBadge.vue'

describe('任务中性状态主题', () => {
  it.each(['completed', 'failed', 'running'])('%s 图标独立于表格中会被裁剪的文字区域', state => {
    const wrapper = mount(JobStateBadge, {
      props: { state },
      global: { plugins: [createVuetify({ components })] },
    })
    expect(wrapper.find('.v-chip__prepend .v-icon').exists()).toBe(true)
    expect(wrapper.find('.v-chip__content .v-icon').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each(['light', 'dark'])('在%s主题沿用语义前景色而非固定浅灰', theme => {
    for (const state of ['queued', 'cancelled', 'deleted', 'unexpected']) {
      const wrapper = mount(JobStateBadge, {
        props: { state },
        global: { plugins: [createVuetify({ components, theme: { defaultTheme: theme } })] },
      })
      expect(wrapper.findComponent(components.VChip).props('color')).toBe('on-surface-variant')
      expect(wrapper.findComponent(components.VChip).props('disabled')).not.toBe(true)
      wrapper.unmount()
    }
  })
})
