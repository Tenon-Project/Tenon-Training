import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import TrainingCodeSource from '@plugin/components/code/TrainingCodeSource.vue'

const Slot = { template: '<div><slot /></div>' }
const Button = { props: ['disabled', 'type'], template: '<button :disabled="disabled" :type="type"><slot /></button>' }
const ready = { id: 'snapshot-ready', source_kind: 'upload', content_hash: 'a'.repeat(64), status: 'ready' }
const pending = { id: 'snapshot-pending', source_kind: 'upload', content_hash: '', status: 'pending' }
const repo = { id: 'repo-1', url: 'ssh://git@example.test/org/project.git', default_branch: 'main', managed: true, can_browse_refs: true }

function fixture(historical = [ready, pending], repositories = [repo]) {
  const get = vi.fn(async (url: string) => {
    if (url.includes('code-snapshots')) return { status: 1, data: {list: historical} }
    if (url.includes('/branches')) return {status:1,data:{list:[{name:'main'},{name:'dev'}]}}
    if (url.includes('/commits')) return {status:1,data:{list:[{sha:'b'.repeat(40),subject:'Latest'},{sha:'c'.repeat(40),subject:'Previous'}]}}
    return {status:1,data:{list:repositories}}
  })
  const post = vi.fn()
  const wrapper = mount(TrainingCodeSource, {
    props: { projectId: 'project-1' },
    global: {
      provide: { httpClient: { get, post }, pluginFrontendHost: { hasPermission: () => true } },
      stubs: { VCard: Slot, VCardText: Slot, VCardTitle: Slot, VBtn: Button, VIcon: true, VAlert: Slot },
    },
  })
  return {wrapper, get, post}
}

describe('training code versions', () => {
  it('defaults to Git; even an existing uploaded version is never requested or shown', async () => {
    const {wrapper, get, post} = fixture()
    await flushPromises()
    const source = wrapper.get('select[name="code_version"]')
    expect(source.element.value).toBe('')
    expect(wrapper.findAll('option').map(o => o.element.value)).toEqual(['','git:repo-1'])
    expect(wrapper.find('input[type=file]').exists()).toBe(false)
    expect(wrapper.text()).not.toMatch(/上传|快照/)
    expect(get.mock.calls.some(([url]) => url.includes('code-snapshots'))).toBe(false)
    expect(wrapper.emitted('update:gitSource')?.at(-1)).toEqual([null])
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('reads branches and actual commits, binding the immutable Git selection without creating a snapshot', async () => {
    const {wrapper, get, post} = fixture([])
    await flushPromises()
    expect(wrapper.text()).not.toContain('历史代码版本')
    await wrapper.get('select[name="code_version"]').setValue('git:repo-1')
    await flushPromises()
    expect(get.mock.calls.some(([url]) => url.includes('/branches?project_id=project-1'))).toBe(true)
    expect(wrapper.emitted('update:gitSource')?.at(-1)).toEqual([{repository_id:'repo-1',commit_sha:'b'.repeat(40)}])
    await wrapper.get('select[name="code_branch"]').setValue('dev')
    await flushPromises()
    expect(get.mock.calls.some(([url]) => url.includes('ref=dev'))).toBe(true)
    await wrapper.get('select[name="code_commit"]').setValue('c'.repeat(40))
    expect(wrapper.emitted('update:gitSource')?.at(-1)).toEqual([{repository_id:'repo-1',commit_sha:'c'.repeat(40)}])
    expect(post).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('blocks a new task when only historical uploads exist and no Git repository is available', async () => {
    const {wrapper, get} = fixture([ready], [])
    await flushPromises()
    expect(wrapper.findAll('option').map(o => o.element.value)).toEqual([''])
    expect(wrapper.emitted('busy')?.at(-1)).toEqual([true])
    expect(wrapper.text()).toContain('当前项目暂无可用代码仓库')
    expect(get.mock.calls.some(([url]) => url.includes('code-snapshots'))).toBe(false)
    wrapper.unmount()
  })
})
