import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'
import LogTail from '@plugin/components/LogTail.vue'
import english from '@plugin/i18n/en.json'

const passThrough = { template: '<div><slot /></div>' }
describe('实时日志不可用反馈', () => {
  it('无有效票据时使用英文词典产品文案，不显示端点上线说明', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/jobs/:id', component: passThrough }] })
    await router.push('/jobs/76805f10-386a-46b1-b94e-eddf28a813b4')
    const get = vi.fn(async () => ({ status: 1, data: { job_id: '76805f10-386a-46b1-b94e-eddf28a813b4', stream: 'all', chunks: [] } }))
    const post = vi.fn(async () => ({ status: 1, data: {} }))
    const strings: Record<string, string> = {
      'training_core.log.messages.ticketUnavailable': english.training_core.log.messages.ticketUnavailable,
      'training_core.log.errors.ticketFailed': english.training_core.log.errors.ticketFailed,
    }
    const wrapper = mount(LogTail, {
      props: { jobId: '76805f10-386a-46b1-b94e-eddf28a813b4' },
      global: { plugins: [router], provide: { httpClient: { get, post }, pluginFrontendHost: { hasPermission: () => true }, pluginSDK: { pluginId: 'training-core', i18n: (key: string) => strings[key] || key } },
        stubs: { VCard: passThrough, VCardTitle: passThrough, VChip: passThrough, VIcon: passThrough,
          VTooltip: passThrough, VTextField: passThrough, VSpacer: passThrough, VDivider: passThrough, VProgressLinear: passThrough, VAlert: passThrough, VBtn: { template: '<button><slot /></button>' } } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain(english.training_core.log.errors.ticketFailed)
    expect(wrapper.find('pre').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('endpoint')
    expect(wrapper.text()).not.toContain('端点')
    expect(post).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
})
