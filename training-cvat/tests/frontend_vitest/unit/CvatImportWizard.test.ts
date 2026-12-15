import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import CvatImportWizard from '../../../frontend/CvatImportWizard.vue'

const routerState = vi.hoisted(() => ({
  push: vi.fn(),
  query: {} as Record<string, string>,
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: routerState.query }),
  useRouter: () => ({ push: routerState.push }),
}))

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  VAlert: { template: '<div role="alert"><slot /></div>' },
  VAvatar: passThrough,
  VAutocomplete: {
    inheritAttrs: false,
    props: ['modelValue', 'items', 'itemTitle', 'itemValue', 'label', 'disabled', 'loading'],
    emits: ['update:modelValue'],
    template: `
      <label>
        <span>{{ label }}</span>
        <select
          v-bind="$attrs"
          :disabled="disabled || loading"
          :value="modelValue"
          @change="$emit('update:modelValue', $event.target.value)"
        >
          <option value="" />
          <option v-for="item in items" :key="item[itemValue]" :value="item[itemValue]">
            {{ item[itemTitle] }}
          </option>
        </select>
      </label>
    `,
  },
  VBtn: {
    inheritAttrs: false,
    props: ['disabled', 'loading', 'to'],
    emits: ['click'],
    template: `
      <a v-if="to" v-bind="$attrs" :href="to"><slot /></a>
      <button v-else v-bind="$attrs" type="button" :disabled="disabled || loading" @click="$emit('click')">
        <slot />
      </button>
    `,
  },
  VBtnToggle: passThrough,
  VCard: passThrough,
  VCardActions: passThrough,
  CvatImportSummaryCard: { template: '<div data-testid="cvat-import-summary-card"><slot /></div>' },
  VCardSubtitle: passThrough,
  VCardText: passThrough,
  VCardTitle: passThrough,
  VChip: passThrough,
  VCol: passThrough,
  VContainer: { template: '<main><slot /></main>' },
  VDivider: { template: '<hr />' },
  VIcon: { template: '<i aria-hidden="true" />' },
  VProgressCircular: passThrough,
  VRadio: passThrough,
  VRadioGroup: passThrough,
  VRow: passThrough,
  VSelect: {
    inheritAttrs: false,
    props: ['modelValue', 'items', 'itemTitle', 'itemValue', 'label', 'disabled', 'loading'],
    emits: ['update:modelValue'],
    template: `
      <label>
        <span>{{ label }}</span>
        <select
          v-bind="$attrs"
          :disabled="disabled || loading"
          :value="modelValue"
          @change="$emit('update:modelValue', $event.target.value)"
        >
          <option value="" />
          <option v-for="item in items" :key="item[itemValue]" :value="item[itemValue]">
            {{ item[itemTitle] }}
          </option>
        </select>
      </label>
    `,
  },
  VSheet: passThrough,
  VSkeletonLoader: { template: '<div aria-label="加载中" />' },
  VSpacer: { template: '<span />' },
  VStepper: {
    props: ['modelValue'],
    template: `
      <section>
        <slot name="item.1" />
        <slot name="item.2" />
        <slot name="item.3" />
        <slot name="item.4" />
      </section>
    `,
  },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'label', 'disabled'],
    emits: ['update:modelValue'],
    template: `
      <label>
        <span>{{ label }}</span>
        <input
          v-bind="$attrs"
          :disabled="disabled"
          :value="modelValue"
          @input="$emit('update:modelValue', $event.target.value)"
        />
      </label>
    `,
  },
}

interface MountOptions {
  connections?: Array<Record<string, unknown>>
  connectionsResponse?: unknown
}

function mountWizard(options: MountOptions = {}) {
  const post = vi.fn(async (url: string) => {
    if (url.endsWith('/test')) {
      return {
        health: { version: '2.69.0' },
        templates: [
          { id: 'yolo', display_name: 'YOLO 检测', include_images: true, environment_requirement: 'Ultralytics' },
          { id: 'coco', display_name: 'COCO 检测', include_images: true, environment_requirement: '' },
        ],
      }
    }
    return null
  })
  const get = vi.fn(async (url: string) => {
    if (url.endsWith('/connections')) {
      return options.connectionsResponse !== undefined
        ? options.connectionsResponse
        : { items: options.connections || [] }
    }
    if (url.endsWith('/projects')) {
      return { items: [{ id: 12, name: '道路缺陷', updated_date: '2026-07-13T08:00:00Z', subset: '' }] }
    }
    return { items: [] }
  })

  const wrapper = mount(CvatImportWizard, {
    props: { projectId: '90fd3c0f-a3cb-41da-b07c-25e0e06629bb' },
    global: {
      provide: {
        httpClient: { get, post },
        pluginFrontendHost: { notify: vi.fn(), hasPermission: () => true },
      },
      stubs,
    },
  })

  return { get, post, wrapper }
}

beforeEach(() => {
  routerState.query = {}
  routerState.push.mockReset()
})

describe('CvatImportWizard', () => {
  it('shows a concrete first-run path when no CVAT connection is available', async () => {
    const { wrapper } = mountWizard()

    await flushPromises()

    expect(wrapper.text()).toContain('还没有可用的 CVAT 连接')
    expect(wrapper.text()).toContain('先配置 CVAT 连接')
    expect(wrapper.text()).toContain('配置 CVAT 地址和 Token 后即可选择训练数据。')
    expect(wrapper.text()).toContain('第 1 步，共 4 步')
  })

  it('validates the selected connection only after the user explicitly continues', async () => {
    const { get, post, wrapper } = mountWizard({
      connections: [{
        id: 'connection-1',
        name: '研发 CVAT',
        base_url: 'https://cvat.example.test',
        enabled: true,
        token_configured: true,
      }],
    })

    await flushPromises()
    await wrapper.get('[data-testid="cvat-connection-select"]').setValue('connection-1')
    await flushPromises()

    expect(post).not.toHaveBeenCalled()
    get.mockResolvedValueOnce({ items: [{ id: 12, name: '第一组' }], count: 2, next_page: 2 })
      .mockResolvedValueOnce({ items: [{ id: 13, name: '第二组' }], count: 2, next_page: null })

    await wrapper.get('[data-testid="cvat-validate-connection"]').trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(get.mock.calls.at(-1)?.[0]).toContain('page=2')
    expect(wrapper.text()).toContain('连接已验证')
    expect(wrapper.text()).toContain('CVAT 2.69.0')
    expect(wrapper.text()).toContain('2 个可用训练模板')
  })

  it('ignores the previous project connection list after navigation', async () => {
    let resolve!: (value: unknown) => void
    const first = new Promise(done => { resolve = done })
    const { get, wrapper } = mountWizard({ connectionsResponse: first })
    get.mockResolvedValueOnce({ items: [] })
    await wrapper.setProps({ projectId: '90fd3c0f-a3cb-41da-b07c-25e0e06629bc' })
    await flushPromises()
    resolve({ items: [{ id: 'old', enabled: true, name: '旧项目连接' }] })
    await flushPromises()
    expect(wrapper.text()).toContain('还没有可用的 CVAT 连接')
    expect(wrapper.text()).not.toContain('旧项目连接')
    wrapper.unmount()
  })

  it('preselects the connection carried from the connection page', async () => {
    routerState.query = { connectionId: 'connection-1' }
    const { wrapper } = mountWizard({
      connections: [{
        id: 'connection-1',
        name: '研发 CVAT',
        base_url: 'https://cvat.example.test',
        enabled: true,
        token_configured: true,
      }],
    })

    await flushPromises()

    expect(wrapper.get('[data-testid="cvat-connection-select"]').element)
      .toHaveProperty('value', 'connection-1')
  })

  it('shows a connection loading error when the host returns no response', async () => {
    const { wrapper } = mountWizard({ connectionsResponse: null })

    await flushPromises()

    expect(wrapper.text()).toContain('无法读取 CVAT 连接')
    expect(wrapper.text()).not.toContain('还没有可用的 CVAT 连接')
  })
})
