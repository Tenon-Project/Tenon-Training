import { mount } from '@vue/test-utils'
import { computed, defineComponent, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { describe, expect, it } from 'vitest'
import { useTrainingDetailSelection } from '../../frontend/composables/useTrainingDetailSelection'

async function setup(url = '/list', ids = ['run-1', 'run-2']) {
  const available = ref(ids)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/list', component: defineComponent({ template: '<div />' }) }],
  })
  await router.push(url)
  await router.isReady()
  let selection!: ReturnType<typeof useTrainingDetailSelection>
  const wrapper = mount(defineComponent({
    setup() {
      selection = useTrainingDetailSelection('runId', computed(() => available.value))
      return selection
    },
    template: '<div>{{ selectedId }}</div>',
  }), { global: { plugins: [router] } })
  return { available, router, selection, wrapper }
}

function navigation(router: ReturnType<typeof createRouter>, action: () => void): Promise<void> {
  return new Promise(resolve => {
    const remove = router.afterEach(() => { remove(); resolve() })
    action()
  })
}

describe('Training detail selection route', () => {
  it('restores a selected resource only after the authorized list has loaded', async () => {
    const { available, selection, wrapper } = await setup('/list?runId=run-2', [])
    expect(selection.selectedId.value).toBe('')
    available.value = ['run-1', 'run-2']
    expect(selection.selectedId.value).toBe('run-2')
    wrapper.unmount()
  })

  it('preserves filters and anchors through selection, close, back and forward', async () => {
    const { router, selection, wrapper } = await setup('/list?tab=runs#metrics')
    await selection.select('run-2')
    expect(router.currentRoute.value.query).toEqual({ tab: 'runs', runId: 'run-2' })
    expect(router.currentRoute.value.hash).toBe('#metrics')
    await selection.close()
    expect(selection.selectedId.value).toBe('')
    await navigation(router, () => router.back())
    expect(selection.selectedId.value).toBe('run-2')
    await navigation(router, () => router.forward())
    expect(selection.selectedId.value).toBe('')
    wrapper.unmount()
  })

  it('deduplicates repeated clicks so back returns to the closed list', async () => {
    const { router, selection, wrapper } = await setup()
    await selection.select('run-1')
    await selection.select('run-1')
    await navigation(router, () => router.back())
    expect(selection.selectedId.value).toBe('')
    wrapper.unmount()
  })

  it.each(['/list?runId=foreign-run', '/list?runId=run-1&runId=run-2', '/list?runId'])('rejects unlisted and ambiguous deep links: %s', async url => {
    const { selection, wrapper } = await setup(url)
    expect(selection.selectedId.value).toBe('')
    wrapper.unmount()
  })

  it('does not navigate to a foreign resource and revokes selection when access disappears', async () => {
    const { available, router, selection, wrapper } = await setup()
    await selection.select('foreign-run')
    expect(router.currentRoute.value.query).toEqual({})
    await selection.select('run-1')
    available.value = []
    expect(selection.selectedId.value).toBe('')
    wrapper.unmount()
  })
})
