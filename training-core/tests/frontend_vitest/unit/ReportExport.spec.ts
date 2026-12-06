import { mount } from '@vue/test-utils'
import { computed, defineComponent, nextTick, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { useReportExport, type ReportExportSource } from '../../../frontend/composables/useReportExport'

describe('Report export lifecycle', () => {
  it('keeps exact snapshot bytes available until replacement or unmount', async () => {
    const create = vi.spyOn(URL, 'createObjectURL').mockReturnValueOnce('blob:report-first').mockReturnValueOnce('blob:report-second')
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
    const source = ref<ReportExportSource | null>({ title: 'UI验收 / 对比', markdown: '# 训练报告\n学习率 0.001\n' })
    const wrapper = mount(defineComponent({
      setup: () => useReportExport(computed(() => source.value)),
      template: '<a :href="downloadUrl" :download="downloadName">Download</a>',
    }))
    try {
      const blob = create.mock.calls[0][0] as Blob
      expect(await blob.text()).toBe(source.value!.markdown)
      expect(blob.size).toBe(new TextEncoder().encode(source.value!.markdown).length)
      expect(wrapper.find('a').attributes('download')).toBe('UI验收-对比.md')
      await wrapper.find('a').trigger('click')
      expect(revoke).not.toHaveBeenCalled()
      source.value = { title: 'Next report', markdown: '# Next\n' }
      await nextTick()
      expect(revoke).toHaveBeenCalledWith('blob:report-first')
      expect(wrapper.find('a').attributes('href')).toBe('blob:report-second')
      wrapper.unmount()
      expect(revoke).toHaveBeenCalledWith('blob:report-second')
    } finally { create.mockRestore(); revoke.mockRestore() }
  })
})
