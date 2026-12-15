import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import JobCheckpointsTable from '../../../frontend/components/JobCheckpointsTable.vue'

describe('JobCheckpointsTable (U-27)', () => {
  const stubs = {
    JobResultTable: { template: '<table><slot /></table>' },
    VBtn: true,
    VChip: true,
  }

  it('displays logical_path as primary label and truncated object hash as secondary caption', () => {
    const hash = '1b263a9700112233445566778899aabbccddeeff00112233445566778899cdd6'
    const wrapper = mount(JobCheckpointsTable, {
      props: {
        items: [{
          id: 'ckpt-1',
          step: 10,
          metric_name: 'val_loss',
          metric_value: '0.25',
          retention_policy: 'keep',
          is_best: true,
          is_latest: false,
          artifact: {
            id: 'art-1',
            name: 'best.pt',
            object_key: `jobs/j1/verified/8f4375ec/${hash}`,
            metadata: { logical_path: 'outputs/a12repro/weights/best.pt' },
          },
        }],
        canWrite: true,
        busy: false,
        downloadingId: '',
        markingId: '',
      },
      global: {
        stubs,
        provide: { pluginSDK: { i18n: (key: string) => key } },
      },
    })

    const text = wrapper.text()
    expect(text).toContain('outputs/a12repro/weights/best.pt')
    expect(text).toContain('1b263a97…99cdd6')
    expect(text).not.toContain(hash)
  })

  it('falls back to artifact.name when logical_path is absent, then object_key tail', () => {
    const wrapper = mount(JobCheckpointsTable, {
      props: {
        items: [
          {
            id: 'ckpt-2',
            step: 5,
            artifact: {
              id: 'art-2',
              name: 'last.pt',
              object_key: 'jobs/j1/verified/aaa/abcdef1234567890abcdef1234567890',
            },
          },
          {
            id: 'ckpt-3',
            step: 1,
            artifact: {
              id: 'art-3',
              object_key: 'jobs/j1/checkpoints/plain.pt',
            },
          },
        ],
        canWrite: false,
        busy: false,
        downloadingId: '',
        markingId: '',
      },
      global: {
        stubs,
        provide: { pluginSDK: { i18n: (key: string) => key } },
      },
    })

    expect(wrapper.text()).toContain('last.pt')
    expect(wrapper.text()).toContain('plain.pt')
  })
})
