import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({ t: (_key: string, fallback?: string) => fallback ?? _key }),
}))

import JobDeclaredOutputs from '@plugin/components/JobDeclaredOutputs.vue'

const stubs = {
  VCard: { template: '<section><slot /></section>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VDivider: { template: '<hr />' },
  VList: { template: '<ul><slot /></ul>' },
  VListItem: { template: '<li><slot name="title" /><slot name="subtitle" /><slot name="append" /></li>' },
  VChip: { template: '<span class="chip"><slot /></span>' },
  VIcon: { template: '<i />' },
  VBtn: {
    props: ['loading'],
    emits: ['click'],
    template: '<button type="button" @click="$emit(\'click\')"><slot /></button>',
  },
}

describe('JobDeclaredOutputs', () => {
  it('shows all independently matched paths', () => {
    const wrapper = mount(JobDeclaredOutputs, { props: {
      outputs: [{ name: 'checkpoints', path: '.', type: 'model', required: true, mode: 'files',
        pattern: 'run_*.pt', pattern_kind: 'glob', status: 'ready', matches: [
          { path: 'run_1.pt', status: 'ready', artifact_id: 'a' }, { path: 'run_2.pt', status: 'ready', artifact_id: 'b' },
        ] }], canRetry: false, busy: false,
    }, global: { stubs } })
    expect(wrapper.text()).toContain('run_1.pt')
    expect(wrapper.text()).toContain('run_2.pt')
    wrapper.unmount()
  })
  it('shows collection failure detail next to the failed output', () => {
    const wrapper = mount(JobDeclaredOutputs, {
      props: {
        outputs: [{
          name: 'best.pt',
          path: 'outputs/best.pt',
          type: 'model',
          required: true,
          status: 'failed',
          detail: '文件大小 2048 超过上限 1024 字节',
        }],
        canRetry: true,
        busy: false,
      },
      global: { stubs },
    })

    expect(wrapper.text()).toContain('best.pt')
    expect(wrapper.text()).toContain('文件大小 2048 超过上限 1024 字节')
    wrapper.unmount()
  })

  it('emits retry only when the caller allows re-collection', async () => {
    const wrapper = mount(JobDeclaredOutputs, {
      props: {
        outputs: [{
          name: 'metrics.json',
          path: 'outputs/metrics.json',
          type: 'metric',
          required: true,
          status: 'missing',
          detail: '文件不存在',
        }],
        canRetry: true,
        busy: false,
      },
      global: { stubs },
    })

    const button = wrapper.get('button')
    expect(button.text()).toBe('重新收集')
    await button.trigger('click')
    expect(wrapper.emitted('retry')).toEqual([[]])

    await wrapper.setProps({ canRetry: false })
    expect(wrapper.find('button').exists()).toBe(false)
    wrapper.unmount()
  })
})
