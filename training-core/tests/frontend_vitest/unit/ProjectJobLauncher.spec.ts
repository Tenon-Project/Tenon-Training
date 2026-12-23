import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createMemoryHistory } from 'vue-router'
import { it, expect, vi } from 'vitest'
import ProjectJobLauncher from '../../../frontend/components/ProjectJobLauncher.vue'

const projectId = '10000000-0000-4000-8000-000000000001'
const rows = [2, 3].map(n => ({ id: projectId.slice(0, -1) + n, name: '实验' + n, project_id: projectId }))
const slot = { template: '<div><slot /></div>' }
async function setup(list = rows, denied = '') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: slot }] })
  await router.push('/')
  const get = vi.fn(async (_url: string) => ({ status: 1, data: { list, total: list.length, currentPage: 1, pageSize: 10, maxPage: list.length ? 1 : 0 } }))
  const wrapper = mount(ProjectJobLauncher, {
    props: { projectId, canCreate: true },
    global: { plugins: [router], provide: { httpClient: { get }, pluginFrontendHost: { hasPermission: (key: string) => key !== denied } },
      stubs: { VBtn: { template: '<button><slot /></button>' }, VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
        VCard: slot, VCardTitle: slot, VCardText: slot, VCardActions: slot, VSpacer: true, VProgressLinear: true, VPagination: true, VList: slot,
        VListItem: { props: ['title'], template: '<button class="choice">{{ title }}</button>' } } },
  })
  if (!denied) { await wrapper.get('button').trigger('click'); await flushPromises() }
  return { wrapper, router, get }
}

it('先选实验，再打开该实验的训练任务表单', async () => {
  const { wrapper, router, get } = await setup()
  expect(get.mock.calls[0][0]).toContain('/projects/' + projectId + '/experiments')
  expect(router.currentRoute.value.path).toBe('/')
  await wrapper.findAll('.choice')[1].trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.path).toBe('/plugins/training-core/experiments/' + rows[1].id + '/jobs/submit')
  wrapper.unmount()
})
it('空项目可新建实验', async () => {
  const { wrapper } = await setup([])
  await wrapper.findAll('button')[1].trigger('click')
  expect(wrapper.emitted('create')).toHaveLength(1)
  wrapper.unmount()
})
it('拒绝显示其他项目的实验', async () => {
  const { wrapper } = await setup([{ ...rows[0], project_id: rows[1].id }])
  expect(wrapper.find('.choice').exists()).toBe(false)
  wrapper.unmount()
})
it.each(['experiment.read', 'job.submit'])('缺少 %s 不显示提交入口', async permission => {
  const { wrapper, get } = await setup(rows, 'plugin.training-core.' + permission)
  expect(wrapper.find('button').exists()).toBe(false)
  expect(get).not.toHaveBeenCalled()
  wrapper.unmount()
})
