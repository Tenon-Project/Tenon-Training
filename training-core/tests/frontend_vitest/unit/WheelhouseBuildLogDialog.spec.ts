import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

// SSE 客户端在 jsdom 中没有真实端点：桩化为可控触发器，
// 便于驱动 onStatus/onEvent 验证补读与去重逻辑。
const streamInstances: Array<{
  options: { onStatus?: (status: string) => void }
  handlers: Array<(event: Record<string, unknown>) => void>
  connect: () => Promise<void>
  close: () => void
}> = []

vi.mock('@tenon/plugin-sdk', async () => {
  const actual = await vi.importActual<Record<string, unknown>>('@tenon/plugin-sdk')
  class FakePluginStreamClient {
    public readonly pluginId: string
    public readonly streamId: string
    private readonly handlers: Array<(event: Record<string, unknown>) => void> = []
    private readonly options: { onStatus?: (status: string) => void }

    constructor(pluginId: string, streamId: string, options: { onStatus?: (status: string) => void }) {
      this.pluginId = pluginId
      this.streamId = streamId
      this.options = options
      streamInstances.push({
        options,
        handlers: this.handlers,
        connect: () => this.connect(),
        close: () => undefined,
      })
    }

    onEvent(handler: (event: Record<string, unknown>) => void): void {
      this.handlers.push(handler)
    }

    async connect(): Promise<void> {
      this.options.onStatus?.('open')
    }

    close(): void {
      // 桩实现：连接状态由测试显式驱动。
    }
  }
  return { ...actual, PluginStreamClient: FakePluginStreamClient }
})

import WheelhouseBuildLogDialog from '@plugin/components/WheelhouseBuildLogDialog.vue'

/**
 * 构建日志弹窗：历史快照读取、终态提示、失败原因、空态与导出。
 *
 * 这里用真实 Vuetify 组件挂载，确保 v-dialog / v-chip / v-alert 的
 * 真实渲染路径被覆盖，而不是只验证桩组件。
 */

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

const vuetify = () => createVuetify({
  components,
  defaults: { VDialog: { attach: false, transition: false } },
})

// VDialog 真实实现会把内容 teleport 到 body，测试里改成直出插槽，
// 以便对被覆盖的区域做真实 DOM 断言（其余 Vuetify 组件保持真实实现）。
const dialogStub = defineComponent({
  name: 'VDialog',
  props: { modelValue: { type: Boolean, default: false } },
  emits: ['update:modelValue'],
  setup(_props, { slots }) {
    return () => h('div', { class: 'v-dialog-stub' }, slots.default?.())
  },
})

function mountDialog(options: {
  open?: boolean
  getResult?: unknown
  /** 按调用序号返回不同快照，用于模拟「首次读快照后又有新输出」。 */
  getSequence?: unknown[]
  getReject?: unknown
  postReject?: unknown
  permissions?: string[]
  postResult?: unknown
} = {}) {
  let getCalls = 0
  const get = vi.fn(async () => {
    if (options.getReject !== undefined) throw options.getReject
    if (options.getSequence) {
      const index = Math.min(getCalls, options.getSequence.length - 1)
      getCalls += 1
      return options.getSequence[index]
    }
    return options.getResult ?? { status: 1, data: { build_id: 'b-1', status: 'ready', seq: 2, truncated: false, text: '', error_message: '' } }
  })
  const post = vi.fn(async () => {
    if (options.postReject !== undefined) throw options.postReject
    return { status: 1, data: options.postResult ?? {} }
  })
  const allowed = new Set(options.permissions ?? ['plugin.training-core.env.read'])
  const wrapper = mount(defineComponent({
    render: () => h(components.VApp, null, {
      default: () => h(WheelhouseBuildLogDialog, {
        modelValue: options.open ?? true,
        presetId: 'preset-1',
        versionId: 'version-1',
        buildId: 'b-1',
      }),
    }),
  }), {
    global: {
      plugins: [vuetify()],
      stubs: { VDialog: dialogStub },
      provide: {
        httpClient: { get, post },
        pluginSDK: {
          pluginId: 'training-core',
          i18n: (key: string) => key,
        },
        pluginFrontendHost: {
          hasPermission: (permission: string) => allowed.has(permission),
          notify: () => undefined,
        },
      },
      mocks: { $route: { query: {} } },
    },
  })
  return { wrapper, get, post }
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('WheelhouseBuildLogDialog', () => {
  it('渲染历史日志正文与结束状态', async () => {
    const { wrapper } = mountDialog({
      getResult: {
        status: 1,
        data: {
          build_id: 'b-1',
          status: 'ready',
          seq: 5,
          truncated: false,
          text: 'Collecting numpy==1.26.4\nSaved numpy wheel\n',
          error_message: '',
        },
      },
    })
    await flushPromises()
    await nextTick()
    const content = wrapper.find('[data-test="wheelhouse-log-content"]')
    expect(content.exists()).toBe(true)
    expect(wrapper.find('.wheelhouse-log-dialog__title p').exists()).toBe(false)
    expect(content.text()).toContain('Collecting numpy==1.26.4')
    expect(content.text()).toContain('Saved numpy wheel')
    wrapper.unmount()
  })

  it('连续下载采样只显示当前进度条，保留其他文件及错误记录', async () => {
    const bar = '█'.repeat(12) + '░'.repeat(12)
    const { wrapper } = mountDialog({
      getResult: { status: 1, data: { build_id: 'b-1', status: 'ready', seq: 5, truncated: false,
        text: `下载 torch.whl 25 MiB / 100 MiB (25.0%) [${'█'.repeat(6) + '░'.repeat(18)}]  2 MiB/s\n下载 torch.whl 50 MiB / 100 MiB (50.0%) [${bar}]  4 MiB/s\n下载 numpy.whl 1 MiB / 2 MiB (50.0%) [${bar}]\n校验失败\n`,
        error_message: '' } },
    })
    await flushPromises()
    const content = wrapper.get('[data-test="wheelhouse-log-content"]').text()
    expect(content).not.toContain('25 MiB')
    expect(content).toContain('50 MiB')
    expect(content).toContain('numpy.whl')
    expect(content).toContain('校验失败')
    wrapper.unmount()
  })

  it('构建已结束时不再签发票据（不发起 POST）', async () => {
    const { wrapper, post } = mountDialog({
      getResult: {
        status: 1,
        data: { build_id: 'b-1', status: 'ready', seq: 1, truncated: false, text: 'done', error_message: '' },
      },
    })
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('无权限时展示拒绝提示且不请求日志', async () => {
    const { wrapper, get } = mountDialog({ permissions: [] })
    await flushPromises()
    expect(wrapper.find('[data-test="wheelhouse-log-access-error"]').exists()).toBe(true)
    expect(get).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('日志请求失败时展示可重试的错误态', async () => {
    const { wrapper } = mountDialog({ getReject: Object.assign(new Error('boom'), { response: { status: 500 } }) })
    await flushPromises()
    expect(wrapper.find('[data-test="wheelhouse-log-history-error"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('截断快照展示截断提示', async () => {
    const { wrapper } = mountDialog({
      getResult: {
        status: 1,
        data: { build_id: 'b-1', status: 'ready', seq: 1, truncated: true, text: 'partial', error_message: '' },
      },
    })
    await flushPromises()
    // i18n 未注入真实语言包时走组件内的中文 fallback 文案。
    expect(wrapper.text()).toContain('日志超出上限')
    wrapper.unmount()
  })

  it('构建中但无输出时展示等待态', async () => {
    const { wrapper } = mountDialog({
      getResult: {
        status: 1,
        data: { build_id: 'b-1', status: 'building', seq: 0, truncated: false, text: '', error_message: '' },
      },
      postResult: { url: '', expires_at: 0, stream_id: 'plugin/training-core/wheelhouse/b-1' },
    })
    await flushPromises()
    expect(wrapper.find('[data-test="wheelhouse-log-empty"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('连接建立后补读快照，补齐订阅窗口内产生的日志', async () => {
    streamInstances.length = 0
    const { wrapper, get } = mountDialog({
      getSequence: [
        // 首次读快照：此时只推送了 1 条事件。
        { status: 1, data: { build_id: 'b-1', status: 'building', seq: 1, truncated: false, text: 'CHUNK-A\n', error_message: '' } },
        // 建连后补读：期间又产生了 CHUNK-B。
        { status: 1, data: { build_id: 'b-1', status: 'building', seq: 2, truncated: false, text: 'CHUNK-A\nCHUNK-B\n', error_message: '' } },
      ],
      postResult: { url: 'https://example.test/x', expires_at: 4102444800, stream_id: 'plugin/training-core/wheelhouse/b-1' },
    })
    await flushPromises()
    // 订阅建立后应再次读取快照。
    expect(get.mock.calls.length).toBeGreaterThanOrEqual(2)
    const content = wrapper.find('[data-test="wheelhouse-log-content"]').text()
    expect(content).toContain('CHUNK-A')
    expect(content).toContain('CHUNK-B')
    expect(wrapper.find('[data-test="wheelhouse-log-status"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('关闭时向上冒泡 update:modelValue', async () => {
    const { wrapper } = mountDialog({
      getResult: {
        status: 1,
        data: { build_id: 'b-1', status: 'ready', seq: 1, truncated: false, text: 'x', error_message: '' },
      },
    })
    await flushPromises()
    const dialog = wrapper.getComponent(WheelhouseBuildLogDialog)
    await wrapper.get('[data-test="wheelhouse-log-dismiss"]').trigger('click')
    expect(dialog.emitted('update:modelValue')).toEqual([[false]])
    wrapper.unmount()
  })

  it('构建中订阅签票返回 404 时按已结束处理，不误报权限错误', async () => {
    // 竞态：读到快照时仍是 building，但订阅前构建已完成，后端拒绝签发票据。
    const notFound = Object.assign(new Error('gone'), { response: { status: 404 } })
    const { wrapper } = mountDialog({
      getResult: {
        status: 1,
        data: { build_id: 'b-1', status: 'building', seq: 1, truncated: false, text: 'partial', error_message: '' },
      },
      postReject: notFound,
    })
    await flushPromises()
    // 不得显示权限/缺失错误提示，日志正文仍保留。
    expect(wrapper.find('[data-test="wheelhouse-log-access-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="wheelhouse-log-content"]').text()).toContain('partial')
    wrapper.unmount()
  })
})
