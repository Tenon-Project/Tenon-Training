import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import JobCheckpointsTable from '@plugin/components/JobCheckpointsTable.vue'

describe('JobCheckpointsTable (U-27)', () => {
  const stubs = {
    JobResultTable: { template: '<table><slot /></table>' },
    VBtn: true,
    VChip: true,
    VIcon: true,
  }

  it('displays the filename with an expandable logical path and truncated hash', () => {
    const hash = '1b263a97' + '0'.repeat(50) + '99cdd6'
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
    expect(wrapper.get('.checkpoint-filename').text()).toBe('best.pt')
    expect(wrapper.get('.checkpoint-filename').attributes('title')).toContain('outputs/a12repro/weights/best.pt')
    expect(wrapper.get('details').attributes('open')).toBeUndefined()
    expect(wrapper.get('.checkpoint-path__detail').text()).toBe('outputs/a12repro/weights/best.pt')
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

  it('renders a reported zero, a filename projection with provenance, and an unknown step distinctly', () => {
    const wrapper = mount(JobCheckpointsTable, {
      props: {
        items: [
          { id: 'reported', step: 0, display_step: 0, step_source: 'reported' },
          { id: 'from-filename', step: 0, display_step: 128, step_source: 'filename' },
          { id: 'unknown', step: 0, display_step: null, step_source: 'unknown' },
        ],
        canWrite: false, busy: false, downloadingId: '', markingId: '',
      },
      global: { stubs },
    })
    const rows = wrapper.findAll('tbody tr')
    expect(rows[0].get('.checkpoint-step-cell').text()).toBe('0')
    expect(rows[1].get('.checkpoint-step-cell').text()).toBe('128')
    expect(rows[1].get('.checkpoint-step-cell span').attributes('title')).toBeTruthy()
    expect(rows[2].get('.checkpoint-step-cell').text()).not.toBe('0')
  })
})
