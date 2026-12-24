import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import ArtifactOutputsEditor from '@plugin/components/ArtifactOutputsEditor.vue'
import type { ArtifactOutputRule } from '@plugin/types/artifactDelivery.ts'

describe('ArtifactOutputsEditor', () => {
  it('keeps a red delete action in the primary control row in every collection mode', async () => {
    const rules: ArtifactOutputRule[] = [
      { name: 'single', path: 'best.pt', type: 'model', required: true },
      { name: 'files', path: 'weights', type: 'checkpoint', mode: 'files', pattern: '*.pt', required: true },
      { name: 'directory', path: 'report', type: 'archive', mode: 'directory', pattern: '', required: true },
    ]
    const wrapper = mount(ArtifactOutputsEditor, {
      props: { modelValue: rules },
      global: { stubs: {
        VRow: { template: '<div class="test-row"><slot /></div>' },
        VCol: { template: '<div><slot /></div>' },
        VSelect: true, VTextField: true, VCheckbox: true,
        VBtn: { props: ['icon','color'], template: '<button :data-icon="icon" :data-color="color"><slot /></button>' },
      } },
    })
    const rows = wrapper.findAll('.test-row')
    expect(rows).toHaveLength(3)
    for (const row of rows) {
      const remove = row.get('.artifact-output-fields__remove')
      expect(remove.get('button').attributes('data-icon')).toBe('mdi-delete-outline')
      expect(remove.get('button').attributes('data-color')).toBe('error')
      expect(Array.from(row.element.children).indexOf(remove.element)).toBe(4)
    }
    await rows[1].get('button').trigger('click')
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual([rules[0],rules[2]])
    wrapper.unmount()
  })
  it('switches directory ZIP and independent matching files without legacy filter fields', async () => {
    const wrapper = mount(ArtifactOutputsEditor, {
      props: { modelValue: [{ name: 'weights', path: 'best.pt', type: 'model', required: true }] },
      global: { stubs: {
        VRow: { template: '<div><slot /></div>' }, VCol: { template: '<div><slot /></div>' },
        VSelect: { name: 'VSelect', props: ['label', 'modelValue', 'readonly'], template: '<div />' },
        VTextField: { name: 'VTextField', props: ['label', 'modelValue'], template: '<input />' },
        VBtn: true, VCheckbox: true,
      } },
    })
    const getMode = () => wrapper.findAllComponents({ name: 'VSelect' }).find(c => c.props('label') === 'training_core.artifactDelivery.mode')!
    const last = () => wrapper.emitted('update:modelValue')!.at(-1)![0] as ArtifactOutputRule[]
    getMode().vm.$emit('update:modelValue', 'directory')
    expect(last()).toEqual([{ name: 'weights', required: true, type: 'archive', path: '.', mode: 'directory', pattern: '', pattern_kind: 'regex' }])
    await wrapper.setProps({ modelValue: last() })
    expect(wrapper.findAllComponents({ name: 'VTextField' }).some(c => c.props('label') === 'training_core.artifactDelivery.optionalRegex')).toBe(true)
    getMode().vm.$emit('update:modelValue', 'files')
    expect(last()[0]).toMatchObject({ mode: 'files', pattern_kind: 'glob', path: '.' })
    await wrapper.setProps({ modelValue: last() })
    const filter = wrapper.findAllComponents({ name: 'VTextField' }).find(c => c.props('label') === 'training_core.artifactDelivery.filter')!
    filter.vm.$emit('update:modelValue', 'run_*.pt')
    expect(last()[0].pattern).toBe('run_*.pt')
    await wrapper.setProps({ modelValue: last() })
    getMode().vm.$emit('update:modelValue', 'file')
    expect(last()[0]).not.toHaveProperty('pattern')
    expect(last()[0]).not.toHaveProperty('pattern_kind')
    wrapper.unmount()
  })
})
