import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import JobEntrypointEditor from '@plugin/components/JobEntrypointEditor.vue'

const reference = { id: 'version-1', label: 'Campus:v1', token: '{dataset:00000000-0000-4000-8000-000000000001:v1}' }
const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')

function setup(writeText: ReturnType<typeof vi.fn>) {
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
  const notify = vi.fn()
  const wrapper = mount(JobEntrypointEditor, {
    props: { modelValue: 'python train.py', references: [reference], readOnly: false, errorMessages: [] },
    global: { provide: { pluginFrontendHost: { notify } }, stubs: { VIcon: true } },
  })
  return { wrapper, notify }
}

afterEach(() => {
  if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard)
  else delete (navigator as Partial<Navigator>).clipboard
})

describe('dataset entrypoint clipboard', () => {
  it('copies the literal and shows exactly one global success toast without inline feedback', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    const { wrapper, notify } = setup(writeText)
    await wrapper.get('button[aria-label="复制 Campus:v1 变量"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith(reference.token)
    expect(notify).toHaveBeenCalledExactlyOnceWith('已复制 Campus:v1 变量', 'success')
    expect(wrapper.find('[role=status]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('已复制')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('shows a warning toast on clipboard denial without claiming success', async () => {
    const { wrapper, notify } = setup(vi.fn().mockRejectedValue(new Error('denied')))
    await wrapper.get('button[aria-label="复制 Campus:v1 变量"]').trigger('click')
    await flushPromises()
    expect(notify).toHaveBeenCalledExactlyOnceWith(expect.stringContaining('无法复制'), 'warning')
    expect(wrapper.find('[role=status]').exists()).toBe(false)
    wrapper.unmount()
  })
})
