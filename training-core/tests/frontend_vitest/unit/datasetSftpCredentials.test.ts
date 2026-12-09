import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import DatasetSftpCredentials from '../../../frontend/components/DatasetSftpCredentials.vue'

const ButtonStub = defineComponent({
  props: ['disabled', 'loading', 'ariaLabel'],
  emits: ['click'],
  setup(props, { emit, slots }) {
    return () => h('button', {
      type: 'button',
      'aria-label': props.ariaLabel,
      disabled: Boolean(props.disabled || props.loading),
      onClick: () => emit('click'),
    }, slots.default?.())
  },
})

const stubs = {
  VBtn: ButtonStub,
  VChip: { template: '<span><slot /></span>' },
  VIcon: { props: ['icon'], template: '<i :data-icon="icon" />' },
  VSpacer: { template: '<span />' },
}

function mountCredentials(overrides: Record<string, unknown> = {}) {
  return mount(DatasetSftpCredentials, {
    props: {
      host: '192.168.1.32',
      port: 2022,
      username: 'up_0123456789abcdef',
      password: 'secret-password',
      expiresInSeconds: 120,
      ...overrides,
    },
    global: { stubs },
  })
}

function buttonByAria(wrapper: ReturnType<typeof mount>, label: string) {
  const button = wrapper.findAll('button').find(item => item.attributes('aria-label') === label)
  if (!button) throw new Error(`button not found: ${label}`)
  return button
}

describe('DatasetSftpCredentials', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    })
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('shows connection fields, masked password, countdown and terminal command', () => {
    const wrapper = mountCredentials()
    expect(wrapper.text()).toContain('临时 SFTP 账号已签发')
    expect(wrapper.text()).toContain('02:00')
    expect(wrapper.text()).toContain('192.168.1.32')
    expect(wrapper.text()).toContain('2022')
    expect(wrapper.text()).toContain('up_0123456789abcdef')
    expect(wrapper.text()).not.toContain('secret-password')
    expect(wrapper.text()).toContain('sftp -P 2022 up_0123456789abcdef@192.168.1.32')
    expect(wrapper.text()).toContain('直接将数据集文件或文件夹拖入根目录')
    wrapper.unmount()
  })

  it('reveals and copies the password, and emits refresh', async () => {
    const wrapper = mountCredentials()
    await buttonByAria(wrapper, '显示').trigger('click')
    expect(wrapper.text()).toContain('secret-password')

    await buttonByAria(wrapper, '复制临时用户名').trigger('click')
    await flushPromises()
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('up_0123456789abcdef')
    expect(wrapper.text()).toContain('已复制')

    const refresh = wrapper.findAll('button').find(item => item.text().includes('刷新凭证'))
    expect(refresh).toBeTruthy()
    await refresh!.trigger('click')
    expect(wrapper.emitted('refresh')).toHaveLength(1)
    wrapper.unmount()
  })

  it('marks the account expired when the countdown reaches zero', async () => {
    const wrapper = mountCredentials({ expiresInSeconds: 2 })
    expect(wrapper.text()).toContain('剩余 00:02')
    vi.advanceTimersByTime(3000)
    await flushPromises()
    expect(wrapper.text()).toContain('临时 SFTP 账号已过期')
    wrapper.unmount()
  })

  it('resets the countdown when refreshed credentials keep the same ttl', async () => {
    const wrapper = mountCredentials({ expiresInSeconds: 120 })
    vi.advanceTimersByTime(30_000)
    await flushPromises()
    expect(wrapper.text()).toContain('剩余 01:30')

    await wrapper.setProps({
      username: 'up_fedcba9876543210',
      password: 'rotated-password',
      expiresInSeconds: 120,
    })
    await flushPromises()
    expect(wrapper.text()).toContain('剩余 02:00')
    wrapper.unmount()
  })
})
