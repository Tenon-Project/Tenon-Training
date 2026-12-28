import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import PersonalQuotaCard from '@plugin/HostSlots/PersonalQuotaCard.vue'
import { formatQuotaAmount, parsePersonalQuota } from '@plugin/composables/personalQuota.ts'
import zhCN from '@plugin/i18n/zh-CN.json'

const snapshot = {
  user_id: 7,
  configured: true,
  total_gpu_hours_per_month: '100.000000',
  used_this_cycle: '12.500000',
  reserved_this_cycle: '5.000001',
  remaining_this_cycle: '82.499999',
  unlimited: false,
  over_quota: false,
}

const get = vi.fn()
const btn = {
  props: ['disabled', 'loading'],
  template: '<button type="button" :disabled="disabled"><slot /></button>',
}
function translate(key: string): string {
  let value: unknown = zhCN
  for (const part of key.split('.')) {
    if (!value || typeof value !== 'object' || !(part in value)) return key
    value = (value as Record<string, unknown>)[part]
  }
  return typeof value === 'string' ? value : key
}
function render(user?: { id: number }, embedded = false, sample = false) {
  return mount(PersonalQuotaCard, {
    props: { user, embedded, dashboardData: { __isSamplePreview: sample } },
    global: {
      stubs: { VBtn: btn },
      provide: {
        httpClient: { get },
        pluginSDK: { i18n: translate },
        pluginFrontendHost: { hasPermission: () => true },
      },
    },
  })
}
afterEach(() => {
  get.mockReset()
})

describe('personal quota card', () => {
  it('reads only pools/me and renders exact total, used, reserved and remaining amounts', async () => {
    get.mockResolvedValue({ status: 1, data: snapshot })
    const wrapper = render({ id: 7 })
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(get).toHaveBeenCalledWith('/api/plugins/training-core/pools/me', expect.objectContaining({ suppressErrorToast: true }))
    expect(wrapper.get('[data-test=personal-quota-total]').text()).toContain('100')
    expect(wrapper.get('[data-test=personal-quota-used]').text()).toContain('12.5')
    expect(wrapper.get('[data-test=personal-quota-reserved]').text()).toContain('5.000001')
    expect(wrapper.get('[data-test=personal-quota-remaining]').text()).toContain('82.499999')
    expect(wrapper.findAll('dl > div')).toHaveLength(4)
    wrapper.unmount()
  })

  it('embeds within the configured dashboard frame without duplicate title or live data in sample preview', async () => {
    get.mockResolvedValue({status: 1, data: snapshot})
    const wrapper = render(undefined, true, true)
    await flushPromises()
    expect(wrapper.classes()).toContain('personal-quota-card--embedded')
    expect(wrapper.find('h2').exists()).toBe(false)
    expect(wrapper.get('[data-test=personal-quota-remaining]').text()).toContain('75')
    expect(get).not.toHaveBeenCalled()
    await wrapper.setProps({dashboardData: {__isSamplePreview: false}})
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-test=personal-quota-remaining]').text()).toContain('82.499999')
    wrapper.unmount()
    const profile = render({id: 7})
    expect(profile.get('h2').text()).toContain('个人额度')
    profile.unmount()
  })

  it('distinguishes configured zero, explicit unlimited and unconfigured quota', async () => {
    get.mockResolvedValue({ status: 1, data: {
      ...snapshot, configured: false, total_gpu_hours_per_month: '0', used_this_cycle: '0',
      reserved_this_cycle: '0', remaining_this_cycle: '0',
    } })
    const wrapper = render()
    await flushPromises()
    expect(wrapper.text()).toContain('个人额度未配置')
    expect(wrapper.text()).not.toContain('不限')
    get.mockResolvedValue({ status: 1, data: { ...snapshot, total_gpu_hours_per_month: null, remaining_this_cycle: null, unlimited: true } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test=personal-quota-total]').text()).toContain('不限')
    expect(wrapper.get('[data-test=personal-quota-remaining]').text()).toContain('不限')
    expect(wrapper.get('[data-test=personal-quota-used]').text()).toContain('12.5')
    expect(wrapper.text()).not.toContain('个人额度未配置')
    get.mockResolvedValue({ status: 1, data: { ...snapshot, total_gpu_hours_per_month: '0', used_this_cycle: '0', reserved_this_cycle: '0', remaining_this_cycle: '0' } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('个人额度未配置')
    expect(wrapper.get('[data-test=personal-quota-remaining]').text()).toContain('0')
    wrapper.unmount()
  })

  it('does not render a wrong user, failed request or malformed response as real quota', async () => {
    get.mockResolvedValue({ status: 1, data: { ...snapshot, user_id: 8 } })
    const wrapper = render({ id: 7 })
    await flushPromises()
    expect(wrapper.find('[data-test=personal-quota-metrics]').exists()).toBe(false)
    expect(wrapper.get('[role=alert]').text()).toContain('无法加载个人额度')
    get.mockRejectedValue(new Error('offline'))
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test=personal-quota-metrics]').exists()).toBe(false)
    get.mockResolvedValue({ status: 1, data: { ...snapshot, remaining_this_cycle: null } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test=personal-quota-metrics]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('preserves signed remaining quota and reports over-quota state', async () => {
    get.mockResolvedValue({ status: 1, data: { ...snapshot, remaining_this_cycle: '-1.000001', over_quota: true } })
    const wrapper = render()
    await flushPromises()
    expect(wrapper.get('[data-test=personal-quota-remaining]').text()).toContain('-1.000001')
    expect(wrapper.text()).toContain('已使用与预留额度超过')
    wrapper.unmount()
  })

  it('rejects missing explicit configured state and non-decimal input without rounding', () => {
    expect(() => parsePersonalQuota({ ...snapshot, configured: undefined })).toThrow()
    expect(() => parsePersonalQuota({ ...snapshot, used_this_cycle: 'Infinity' })).toThrow()
    expect(() => parsePersonalQuota({ ...snapshot, used_this_cycle: '-1' })).toThrow()
    expect(formatQuotaAmount('10000000000000000.000001')).toBe('10000000000000000.000001')
  })
})
