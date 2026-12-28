import { defineComponent, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useCodeRepositoryActions } from '@plugin/composables/useCodeRepositoryActions.ts'
import type { CodeRepository } from '@plugin/composables/codeDeliveryParsers.ts'

const entry = { plugin_id: 'training-workspace', component_name: 'WorkspacePrivateEditorEntry', entry_file: 'WorkspacePrivateEditorEntry.vue' }
const project = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
const repo: CodeRepository = { id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', project_id: project, url: 'https://gitea.invalid/demo.git', status: 'active', can_edit: true, credential_ref: '', default_branch: 'main', created_at: null, updated_at: null }
const Editor = defineComponent({ template: '<div>Workspace IDE</div>' })

function fixture(rows: unknown, permitted = true, inferencePermitted = false) {
  const listComponents = vi.fn().mockResolvedValue(rows)
  const loadComponent = vi.fn().mockResolvedValue(Editor)
  let actions!: ReturnType<typeof useCodeRepositoryActions>
  const wrapper = mount(defineComponent({
    setup() {
      actions = useCodeRepositoryActions({ projectId: ref(project), active: ref(true), repositories: ref([repo]) })
      return () => null
    },
  }), { global: { provide: {
    pluginSDK: { hasPermission: (permission: string) => permission === 'plugin.training-core.code.file.write' || (permitted && permission === 'plugin.training-workspace.workspace.write') || (inferencePermitted && permission === 'plugin.training-workspace.workspace.inference.use') },
    pluginFrontendHost: { listComponents, loadComponent },
  } } })
  return { get actions() { return actions }, listComponents, loadComponent, wrapper }
}

function popup(): Window {
  const tab={opener:null,closed:false,location:{href:'about:blank'},document:document.implementation.createHTMLDocument('Editor'),close:vi.fn(()=>{tab.closed=true})}
  return tab as unknown as Window
}
beforeEach(()=>{vi.spyOn(window,'open').mockImplementation(()=>popup());vi.spyOn(window,'focus').mockImplementation(()=>{})})
afterEach(()=>vi.restoreAllMocks())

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
  const inferenceEntry = { plugin_id: 'training-workspace', component_name: 'WorkspaceAiGovernance', route_path: '/plugins/example/registered-ai-source' }
  it('uses the registered AI governance route, never an assumed path', async () => {
    const f = fixture([entry, inferenceEntry], true, true)
    await flushPromises()
    expect(f.actions.canConfigureInference.value).toBe(true)
    expect(f.actions.inferenceSourcePath.value).toBe(inferenceEntry.route_path)
    f.wrapper.unmount()
  })
  it.each([
    { rows: [entry] },
    { rows: [entry, inferenceEntry, inferenceEntry] },
    { rows: [entry, { ...inferenceEntry, plugin_id: 'other-plugin' }] },
    { rows: [entry, { ...inferenceEntry, route_path: 'https://external.invalid/source' }] },
    { rows: [entry, { ...inferenceEntry, route_path: '/plugins/example/:missing' }] },
  ])('hides AI source when registered page is missing, ambiguous, unrelated or invalid', async ({ rows }) => {
    const f = fixture(rows, true, true)
    await flushPromises()
    expect(f.actions.canOpenEditor.value).toBe(true)
    expect(f.actions.canConfigureInference.value).toBe(false)
    expect(f.actions.inferenceSourcePath.value).toBeNull()
    f.wrapper.unmount()
  })
  it('does not expose AI source without its independent permission', async () => {
    const f = fixture([entry, inferenceEntry], true, false)
    await flushPromises()
    expect(f.actions.canOpenEditor.value).toBe(true)
    expect(f.actions.canConfigureInference.value).toBe(false)
    expect(f.actions.inferenceSourcePath.value).toBeNull()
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


it('reserves one tab synchronously before asynchronous component loading and transfers ownership', async () => {
  const tab = popup()
  vi.mocked(window.open).mockReturnValueOnce(tab)
  const f = fixture([entry])
  await flushPromises()
  let resolve!: (editor: typeof Editor) => void
  f.loadComponent.mockImplementationOnce(() => new Promise(r => { resolve = r }))
  const pending = f.actions.openEditor(repo.id)
  expect(f.actions.openingEditor.value).toBe(true)
  expect(window.open).toHaveBeenCalledTimes(1)
  expect(tab.opener).toBeNull()
  expect(tab.document.documentElement.dataset.tenonEditorReservation).toBe('true')
  expect(tab.document.querySelector('main h1')?.textContent).toBeTruthy()
  expect(tab.document.querySelector('main p')).toBeNull()
  expect(tab.document.querySelector('img.mark')?.getAttribute('src')).toContain('/favicon.svg')
  expect(tab.document.querySelector('main[role="status"] progress')).not.toBeNull()
  expect(tab.document.querySelector('style[data-tenon-editor-opening]')).not.toBeNull()
  resolve(Editor)
  await pending
  expect(f.actions.editorComponent.value).toBe(Editor)
  expect(f.actions.takeEditorTab()).toBe(tab)
  expect(f.actions.takeEditorTab()).toBeNull()
  expect(window.open).toHaveBeenCalledTimes(1)
  f.wrapper.unmount()
  expect(tab.close).not.toHaveBeenCalled()
})

it('closes its unclaimed tab if the component loader is cancelled', async () => {
  const tab = popup()
  vi.mocked(window.open).mockReturnValueOnce(tab)
  const f = fixture([entry])
  await flushPromises()
  let resolve!: (editor: typeof Editor) => void
  f.loadComponent.mockImplementationOnce(() => new Promise(r => { resolve=r }))
  const pending=f.actions.openEditor(repo.id)
  f.actions.closeEditor()
  expect(tab.close).toHaveBeenCalledTimes(1)
  resolve(Editor)
  await pending
  expect(f.actions.editorComponent.value).toBeNull()
  expect(window.open).toHaveBeenCalledTimes(1)
  f.wrapper.unmount()
})
