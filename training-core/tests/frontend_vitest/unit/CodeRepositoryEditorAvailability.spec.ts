import { defineComponent, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { useCodeRepositoryActions } from '@plugin/composables/useCodeRepositoryActions.ts'
import type { CodeRepository } from '@plugin/composables/codeDeliveryParsers.ts'

const entry = { plugin_id: 'training-workspace', component_name: 'WorkspacePrivateEditorEntry', entry_file: 'WorkspacePrivateEditorEntry.vue' }
const project = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
const repo: CodeRepository = { id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', project_id: project, url: 'https://gitea.invalid/demo.git', status: 'active', can_edit: true, credential_ref: '', default_branch: 'main', created_at: null, updated_at: null }
const Editor = defineComponent({ template: '<div>Workspace IDE</div>' })

function fixture(rows: unknown, permitted = true) {
  const listComponents = vi.fn().mockResolvedValue(rows)
  const loadComponent = vi.fn().mockResolvedValue(Editor)
  let actions!: ReturnType<typeof useCodeRepositoryActions>
  const wrapper = mount(defineComponent({
    setup() {
      actions = useCodeRepositoryActions({ projectId: ref(project), active: ref(true), repositories: ref([repo]) })
      return () => null
    },
  }), { global: { provide: {
    pluginSDK: { hasPermission: (permission: string) => permission === 'plugin.training-core.code.file.write' || (permitted && permission === 'plugin.training-workspace.workspace.write') },
    pluginFrontendHost: { listComponents, loadComponent },
  } } })
  return { get actions() { return actions }, listComponents, loadComponent, wrapper }
}

describe('Code repository editor availability', () => {
  it('prioritizes verified workspace entry, also enabling explicit lightweight editing', async () => {
    const f = fixture([entry])
    await flushPromises()
    expect(f.actions.canOpenEditor.value).toBe(true)
    expect(f.actions.canEditFile.value).toBe(true)
    await f.actions.openEditor(repo.id)
    expect(f.loadComponent).toHaveBeenCalledWith('training-workspace', 'WorkspacePrivateEditorEntry.vue', entry)
    expect(f.actions.editorComponent.value).toBe(Editor)
    f.wrapper.unmount()
  })
  it.each([{ rows: [] }, { rows: [entry, entry] }, { rows: [{ ...entry, entry_file: '' }] }])('falls back to inline editor with missing or invalid workspace catalog', async ({ rows }) => {
    const f = fixture(rows)
    await flushPromises()
    expect(f.actions.canOpenEditor.value).toBe(false)
    expect(f.actions.canEditFile.value).toBe(true)
    await f.actions.openEditor(repo.id)
    expect(f.loadComponent).not.toHaveBeenCalled()
    f.wrapper.unmount()
  })
  it('does not expose a workspace entry when user lacks its permission', async () => {
    const f = fixture([entry], false)
    await flushPromises()
    expect(f.actions.canOpenEditor.value).toBe(false)
    expect(f.actions.canEditFile.value).toBe(true)
    expect(f.listComponents).not.toHaveBeenCalled()
    f.wrapper.unmount()
  })
})


it('renders a semantic branded loading document synchronously before the editor component resolves', async () => {
  const doc = document.implementation.createHTMLDocument('')
  const popup = { document: doc, opener: window, closed: false, location: { href: 'about:blank' }, close: vi.fn() }
  const open = vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window)
  const f = fixture([entry])
  await flushPromises()
  let resolve!: (editor: typeof Editor) => void
  f.loadComponent.mockImplementationOnce(() => new Promise(r => { resolve = r }))
  const pending = f.actions.openEditor(repo.id)
  expect(open).toHaveBeenCalledWith('about:blank', '_blank')
  expect(popup.opener).toBeNull()
  expect(doc.querySelector('main h1')?.textContent).toBeTruthy()
  expect(doc.querySelector('progress')?.hasAttribute('value')).toBe(false)
  expect(doc.querySelector('main')?.textContent).toContain('Tenon')
  expect(doc.head.querySelector('style')?.textContent).toContain('prefers-reduced-motion')
  resolve(Editor)
  await pending
  f.wrapper.unmount()
  open.mockRestore()
})
