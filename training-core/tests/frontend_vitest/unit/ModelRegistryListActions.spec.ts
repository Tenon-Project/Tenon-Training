import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { describe, expect, it } from 'vitest'
import ModelRegistryList from '../../../frontend/components/ModelRegistryList.vue'
import ModelRegistryRowActions from '../../../frontend/components/ModelRegistryRowActions.vue'
import type { RegisteredModel } from '../../../frontend/types/modelRegistry.ts'
import zh from '../../../frontend/i18n/zh-CN.json'

const model: RegisteredModel = {
  id: 'model-1', project_id: 'project-1', name: 'resnet50-cats-dogs',
  description: '图像分类 · 基线模型', visibility: 'project', archived: false,
  created_at: '2026-10-12T08:00:00Z', updated_at: '2026-10-12T08:00:00Z',
}

function translate(key: string): string {
  let value: unknown = zh
  for (const part of key.split('.')) value = value && typeof value === 'object' ? (value as Record<string, unknown>)[part] : undefined
  return typeof value === 'string' ? value : key
}

async function render(canAdmin = false, loading = false) {
  const wrapper = mount(defineComponent({ render: () => h(components.VApp, null, {
    default: () => h(ModelRegistryList, { items: [model], loading, loadError: '', canAdmin, selectedId: null }),
  }) }), { global: { plugins: [createVuetify({ components })], provide: { pluginSDK: { i18n: translate } } } })
  await flushPromises()
  return { wrapper, list: wrapper.getComponent(ModelRegistryList) }
}

describe('模型列表与卡片操作', () => {
  it('只读者在桌面和手机都只有详情，没有删除或空更多菜单', async () => {
    const { wrapper, list } = await render()
    const actions = wrapper.findAllComponents(ModelRegistryRowActions)
    expect(actions.length).toBeGreaterThanOrEqual(2)
    for (const action of actions) {
      expect(action.findAll('button')).toHaveLength(1)
      expect(action.find('[aria-label="删除模型"]').exists()).toBe(false)
    }
    const mobile = wrapper.get('.model-registry-list__mobile-card')
    await mobile.get('[aria-label="打开模型详情"]').trigger('click')
    expect(list.emitted('select')).toEqual([[model]])
    wrapper.unmount()
  })

  it('管理员手机删除仅发原删除事件，不触发卡片详情', async () => {
    const { wrapper, list } = await render(true)
    for (const action of wrapper.findAllComponents(ModelRegistryRowActions)) expect(action.findAll('button')).toHaveLength(2)
    await wrapper.get('.model-registry-list__mobile-card').get('[aria-label="删除模型"]').trigger('click')
    expect(list.emitted('delete')).toEqual([[model]])
    expect(list.emitted('select')).toBeUndefined()
    wrapper.unmount()
  })

  it('清空 Vuetify 搜索的 null 值恢复列表，不抛错或保持筛选空态', async () => {
    const { wrapper } = await render(true)
    const search = wrapper.getComponent(components.VTextField)
    search.vm.$emit('update:modelValue', 'not-a-model')
    await flushPromises()
    expect(wrapper.find('.model-registry-list__mobile-card').exists()).toBe(false)
    search.vm.$emit('update:modelValue', null)
    await flushPromises()
    expect(wrapper.findAll('.model-registry-list__mobile-card')).toHaveLength(1)
    expect(wrapper.text()).toContain(model.name)
    wrapper.unmount()
  })

  it('重新读取时旧行操作禁用，不发送详情或删除事件', async () => {
    const { wrapper, list } = await render(true, true)
    const mobile = wrapper.get('.model-registry-list__mobile-card')
    await mobile.get('[aria-label="删除模型"]').trigger('click')
    await mobile.get('[aria-label="打开模型详情"]').trigger('click')
    expect(list.emitted('delete')).toBeUndefined()
    expect(list.emitted('select')).toBeUndefined()
    wrapper.unmount()
  })
})
