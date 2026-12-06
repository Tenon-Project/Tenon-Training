import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it } from 'vitest'
import { queryPage, useEnvPresetNavigation } from '../../frontend/composables/useEnvPresetNavigation.ts'
import { useEnvPresetVersionNavigation } from '../../frontend/composables/useEnvPresetVersionNavigation.ts'
import type { EnvPresetListItem } from '../../frontend/types/envPresetList.ts'
import type { EnvPresetVersionItem } from '../../frontend/types/envPresetVersions.ts'

const preset: EnvPresetListItem = { id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', project_id: 'project-a', name: 'preset', archived: false }
const version: EnvPresetVersionItem = { id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', project_id: 'project-a', preset_id: preset.id, version: 2, kind: 'docker' }
async function routerAt(query: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/presets', component: defineComponent({ render: () => h('div') }) }] })
  await router.push('/presets' + query); await router.isReady()
  return router
}
async function presetHarness(query: string, project = 'project-a', initiallyReady = true) {
  const router = await routerAt(query)
  const selectedId = ref(''), open = ref(false), unavailable = ref(false), ready = ref(initiallyReady)
  let navigation!: ReturnType<typeof useEnvPresetNavigation>
  const wrapper = mount(defineComponent({ setup() {
    navigation = useEnvPresetNavigation({ items: ref([preset]), projectId: ref(project), page: ref(1), ready, selectedId, open, unavailable })
    return () => h('div')
  } }), { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router, selectedId, open, unavailable, ready, navigation }
}
describe('环境预设层级链接权限边界', () => {
  it('相同深链在面板关闭后仍可重新打开', async () => {
    const state = await presetHarness('?presetId=' + preset.id + '&presetPage=1')
    state.open.value = false
    await state.navigation.select(preset)
    expect(state.open.value).toBe(true)
    expect(state.selectedId.value).toBe(preset.id)
    state.wrapper.unmount()
  })

  it('等待受权目录成功读取，再恢复预设', async () => {
    const state = await presetHarness('?presetId=' + preset.id, 'project-a', false)
    expect(state.open.value).toBe(false); expect(state.unavailable.value).toBe(false)
    state.ready.value = true; await flushPromises()
    expect(state.selectedId.value).toBe(preset.id); expect(state.open.value).toBe(true)
    state.wrapper.unmount()
  })
  it.each(['?presetId=outside', '?presetId=' + preset.id + '&presetId=' + preset.id])('拒绝目录外或重复预设参数 %s', async query => {
    const state = await presetHarness(query)
    expect(state.open.value).toBe(false); expect(state.unavailable.value).toBe(true)
    state.wrapper.unmount()
  })
  it('拒绝另一项目的同名ID，关闭保留筛选并可历史恢复', async () => {
    const denied = await presetHarness('?presetId=' + preset.id, 'project-b')
    expect(denied.open.value).toBe(false); denied.wrapper.unmount()
    const state = await presetHarness('?search=CUDA&presetId=' + preset.id + '&versionId=' + version.id)
    await state.navigation.close(); await flushPromises()
    expect(state.router.currentRoute.value.query).toEqual({ search: 'CUDA' })
    state.router.back(); await flushPromises()
    expect(state.open.value).toBe(true)
    state.wrapper.unmount()
  })
  it('版本只恢复当前项目/预设受权页中的记录，不生成假预选', async () => {
    const router = await routerAt('?versionId=outside')
    const selectedId = ref(version.id), loading = ref(false)
    let navigation!: ReturnType<typeof useEnvPresetVersionNavigation>
    const wrapper = mount(defineComponent({ setup() {
      navigation = useEnvPresetVersionNavigation({ items: ref([version]), selectedId, loading, failed: ref(false), projectId: ref('project-a'), presetId: ref(preset.id), page: ref(2) })
      return () => h('div')
    } }), { global: { plugins: [router] } })
    expect(selectedId.value).toBe(''); expect(navigation.unavailable.value).toBe(true)
    await navigation.select({ ...version, preset_id: 'foreign' }); await flushPromises()
    expect(router.currentRoute.value.query.versionId).toBe('outside')
    await navigation.select(version); await flushPromises()
    expect(selectedId.value).toBe(version.id)
    expect(router.currentRoute.value.query.versionPage).toBe('2')
    await navigation.latest(); await flushPromises()
    expect(router.currentRoute.value.query.versionId).toBeUndefined()
    expect(navigation.unavailable.value).toBe(false)
    wrapper.unmount()
  })
  it('分页仅接受有界正整数单值', () => {
    expect(queryPage('2')).toBe(2)
    for (const value of ['-1', '0', '1.5', '1000000', ['2', '3'], null]) expect(queryPage(value)).toBe(1)
  })
})
