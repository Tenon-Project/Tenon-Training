import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'
import TrainingModelRegistry from '../../../frontend/TrainingModelRegistry.vue'

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: {} }),
  useRouter: () => ({
    push: vi.fn().mockResolvedValue(undefined),
    replace: vi.fn().mockResolvedValue(undefined),
  }),
}))

import {
  classifyTransitionResponse,
  parseModelCard,
  parseModelVersions,
  parseOptionalModelCard,
  parseOptionalModelSignature,
  parseRegisteredModels,
} from '../../../frontend/composables/modelRegistryParsers.ts'

const model = {
  id: 'model-1',
  project_id: 'project-1',
  name: '视觉验收模型',
  description: 'P14 parser fixture',
  owner_user_id: 1,
  visibility: 'project' as const,
  archived: false,
  created_at: '2026-08-24T08:00:00Z',
  updated_at: '2026-08-24T08:00:00Z',
}

const version = {
  id: 'version-1',
  registered_model_id: 'model-1',
  project_id: 'project-1',
  version: 1,
  stage: 'none',
  status: 'draft',
  description: '初始版本',
  object_key: '',
  lineage: {},
  created_by_user_id: 1,
  created_at: '2026-08-24T08:01:00Z',
  updated_at: '2026-08-24T08:01:00Z',
}

const promotion = {
  id: 'promotion-1',
  version_id: 'version-1',
  registered_model_id: 'model-1',
  from_stage: 'staging',
  to_stage: 'prod',
  state: 'pending',
  reason: '',
  created_at: '2026-08-24T08:02:00Z',
  updated_at: '2026-08-24T08:02:00Z',
}

const stubs = {
  VAlert: { template: '<aside class="alert"><slot /></aside>' },
  VBtn: {
    inheritAttrs: false,
    props: ['loading'],
    emits: ['click'],
    template: '<button type="button" v-bind="$attrs" :disabled="loading" @click="$emit(\'click\')"><slot /></button>',
  },
  VChip: { inheritAttrs: false, props: ['loading'], template: '<span v-bind="$attrs"><slot /></span>' },
  VCard: { inheritAttrs: false, template: '<section v-bind="$attrs"><slot /></section>' },
  VCardActions: { inheritAttrs: false, template: '<footer v-bind="$attrs"><slot /></footer>' },
  VCardText: { inheritAttrs: false, template: '<div v-bind="$attrs"><slot /></div>' },
  VCardTitle: { inheritAttrs: false, template: '<header v-bind="$attrs"><slot /></header>' },
  VCol: { template: '<div><slot /></div>' },
  VContainer: { template: '<main><slot /></main>' },
  VDataTable: {
    props: ['items', 'loading'],
    template: `
      <div class="data-table" v-bind="$attrs" data-test="promo-table">
        <div v-for="row in items" :key="row ? row.id : ''" class="data-table-row">
          <slot name="item" :item="row" />
        </div>
        <div v-if="items.length === 0"><slot name="no-data" /></div>
      </div>
    `,
  },
  VDialog: {
    props: ['modelValue'],
    template: '<div v-if="modelValue" class="dialog"><slot /></div>',
  },
  VIcon: { template: '<i><slot /></i>' },
  VNavigationDrawer: { template: '<aside><slot /></aside>' },
  VProgressLinear: { template: '<div class="progress" />' },
  VRadio: { template: '<label><slot /></label>' },
  VRadioGroup: { template: '<div><slot /></div>' },
  VRow: { template: '<div><slot /></div>' },
  VDivider: { template: '<hr />' },
  VSpacer: { template: '<span />' },
  VSelect: { template: '<select><slot /></select>' },
  VTextField: { template: '<input />' },
  VTextarea: { template: '<textarea />' },
  ModelRegistryList: {
    inheritAttrs: false,
    props: ['items', 'loadError'],
    emits: ['select', 'delete', 'retry'],
    template: `
      <section v-bind="$attrs" data-test="model-list">
        <div v-if="loadError" data-test="list-error">{{ loadError }}</div>
        <button v-if="items.length" data-test="select-model" @click="$emit('select', items[0])">open</button>
      </section>
    `,
  },
  ModelRegistryDetailPanel: {
    props: ['model', 'versions', 'selectedVersion', 'canWrite', 'canAdmin'],
    emits: ['select-version', 'transition-stage', 'create-version'],
    template: `
      <section data-test="model-detail">
        <div v-if="selectedVersion" data-test="selected-version">v{{ selectedVersion.version }}</div>
        <button v-if="selectedVersion" data-test="request-promotion" @click="$emit('transition-stage', selectedVersion, 'prod')">prod</button>
      </section>
    `,
  },
}

function mountRegistry(get: ReturnType<typeof vi.fn>) {
  return mount(TrainingModelRegistry, {
    props: { projectId: 'project-1' },
    global: {
      provide: {
        httpClient: { get, post: vi.fn() },
        // 基础页面读路径需 project.read（组件按权限预检决定是否发起项目详情请求）；
        // 写/管理权限保持 false，验证只读降级路径。
        pluginFrontendHost: {
          notify: vi.fn(),
          hasPermission: vi.fn((permission: string | string[]) =>
            (Array.isArray(permission) ? permission : [permission]).includes('plugin.training-core.project.read')),
        },
        pluginSDK: {
          i18n: (key: string) => ({
            'training_core.modelRegistry.errors.loadFailed': '无法加载模型注册表，请稍后重试',
            'training_core.modelRegistry.messages.promotionSubmitted': '晋级请求已提交审批',
            'training_core.modelRegistry.messages.promotionApproved': '晋级已批准，模型阶段已更新',
            'training_core.modelRegistry.messages.promotionRejected': '该晋级请求已被拒绝',
            'training_core.modelRegistry.confirmPromotionTitle': '提交模型晋级请求',
            'training_core.modelRegistry.confirmRejectTitle': '拒绝模型晋级',
            'training_core.modelRegistry.promotionConflictTitle': '晋级请求已结束',
            'training_core.modelRegistry.promotionResubmit': '重新提交晋级请求',
            'training_core.modelRegistry.stageOptions.none': '草稿',
            'training_core.modelRegistry.stageOptions.dev': '开发',
            'training_core.modelRegistry.stageOptions.staging': '预发布',
            'training_core.modelRegistry.stageOptions.prod': '生产',
            'training_core.modelRegistry.stageOptions.archived': '已归档',
            'training_core.modelRegistry.stageOptions.unknown': '未知阶段',
          }[key] || key),
        },
      },
      stubs,
    },
  })
}

describe('modelRegistryParsers', () => {
  it('requires direct typed arrays and does not accept list wrappers', () => {
    expect(parseRegisteredModels([model])).toHaveLength(1)
    expect(parseRegisteredModels([{ ...model, latest_version_number: 2 }])[0].latest_version_number).toBe(2)
    expect(() => parseRegisteredModels([{ ...model, latest_version_number: 0 }])).toThrow()
    expect(() => parseRegisteredModels({ list: [model] })).toThrow()
    expect(() => parseModelVersions([{ ...version, stage: 'unknown' }])).toThrow()
  })

  it('classifies transition responses so a rejected idempotent replay is not reported as submitted', () => {
    expect(classifyTransitionResponse({ ...version })).toBe('stage-updated')
    expect(classifyTransitionResponse({ ...promotion })).toBe('promotion-submitted')
    expect(classifyTransitionResponse({ ...promotion, state: 'approved' })).toBe('stage-updated')
    expect(classifyTransitionResponse({ ...promotion, state: 'expired' })).toBe('promotion-expired')
    expect(classifyTransitionResponse({ ...promotion, state: 'unavailable' })).toBe('promotion-unavailable')
    expect(classifyTransitionResponse({ ...promotion, state: 'rejected' })).toBe('promotion-already-rejected')
    expect(() => classifyTransitionResponse({ id: 'promotion-1' })).toThrow()
  })

  it('treats the documented empty signature/card object as no content', () => {
    expect(parseOptionalModelSignature({})).toBeNull()
    expect(parseOptionalModelCard({})).toBeNull()
    expect(parseModelCard({ body_md: '', risks: [], intended_use: {}, limitations: [] })).toEqual({
      body_md: '', risks: [], intended_use: {}, limitations: [],
    })
  })
})

describe('TrainingModelRegistry', () => {
  it('keeps dense desktop fields readable instead of compressing stage chips or dates', () => {
    const list = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/ModelRegistryList.vue'), 'utf8')
    const detail = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/ModelRegistryDetailPanel.vue'), 'utf8')

    expect(list).toContain('model-registry-list__stage-cell')
    expect(list).toContain('min-width: 88px')
    expect(list).toContain('text-transform: none !important')
    expect(detail).toContain(':title="formatVersionDate(version.created_at)"')
    expect(detail).toContain('overflow-wrap: anywhere')
    expect(detail).toContain('letter-spacing: normal !important')
  })

  it('never passes the model description off as the task type', () => {
    const list = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/ModelRegistryList.vue'), 'utf8')

    // 注册模型契约没有任务类型字段；只有描述带 `·` 分隔约定时才把首段当任务类型，否则显示占位
    expect(list).toContain("if (!description.includes('·')) return t('training_core.common.unset')")
    expect(list).toContain('const description = (model.description || \'\').trim()')
    expect(list).not.toContain('const [task] = model.description.split')
  })

  it('uses the M15 modal instead of a fixed desktop detail column', () => {
    const page = fs.readFileSync(path.resolve(__dirname, '../../../frontend/TrainingModelRegistry.vue'), 'utf8')

    expect(page).toContain('v-dialog v-model="detailDialogOpen"')
    expect(page).toContain(':fullscreen="fullScreenDetailDialog"')
    expect(page).not.toContain('training-model-registry__workspace--with-detail')
    expect(page).not.toContain('training-model-registry__detail-pane')
  })

  it('does not expose an internal owner id when the display name is absent', () => {
    const list = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/ModelRegistryList.vue'), 'utf8')
    const detail = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/ModelRegistryDetailPanel.vue'), 'utf8')

    expect(list).not.toContain('`#${model.owner_user_id}`')
    expect(detail).not.toContain('`#${props.model.owner_user_id}`')
    expect(list).toContain("t('training_core.common.unset')")
    expect(detail).toContain("t('training_core.common.unset')")
  })

  it('shows a retryable load error instead of an empty registry for an invalid response', async () => {
    const get = vi.fn().mockResolvedValueOnce({ name: '测试项目' }).mockResolvedValueOnce(null).mockResolvedValueOnce([])
    const wrapper = mountRegistry(get)

    await flushPromises()

    expect(wrapper.find('[data-test="list-error"]').text()).toContain('无法加载模型注册表，请稍后重试')
    expect(wrapper.find('[data-test="model-list"]').text()).not.toContain('暂无注册模型')
  })

  it('opens a real version and accepts empty signature/card responses without a false error', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([version])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce(version)
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce({})
    const wrapper = mountRegistry(get)

    await flushPromises()
    await wrapper.find('[data-test="select-model"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="selected-version"]').text()).toContain('v1')
    expect(wrapper.find('[data-test="retry-version-detail"]').exists()).toBe(false)
  })

  it('keeps the version pane in an error state until the user retries the real request', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([version])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce({})
    const wrapper = mountRegistry(get)

    await flushPromises()
    await wrapper.find('[data-test="select-model"]').trigger('click')
    await flushPromises()

    // 版本列表加载失败：没有选中版本，只展示版本列表错误
    expect(wrapper.find('[data-test="retry-model-details"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="retry-version-detail"]').exists()).toBe(false)
    await wrapper.find('[data-test="retry-model-details"]').trigger('click')
    await flushPromises()
    // 版本列表重试成功后自动选中首个版本并加载详情：
    // 列表错误消失，详情加载失败则详情错误保留并可重试
    expect(wrapper.find('[data-test="retry-model-details"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="retry-version-detail"]').exists()).toBe(true)
  })
})

describe('promotion lifecycle UI', () => {
  function httpError(status: number, message: string) {
    const error = new Error(message) as Error & { response: { status: number; data: unknown } }
    error.response = { status, data: { status: 0, code: 'training.conflict', message } }
    return error
  }

  function mountPromotion(get: ReturnType<typeof vi.fn>, post: ReturnType<typeof vi.fn>) {
    return mount(TrainingModelRegistry, {
      props: { projectId: 'project-1' },
      global: {
        provide: {
          httpClient: { get, post },
          pluginFrontendHost: {
            notify: vi.fn(),
            confirm: vi.fn().mockResolvedValue(true),
            hasPermission: vi.fn((permission: string | string[]) =>
              ['plugin.training-core.project.read', 'plugin.training-core.model.write', 'plugin.training-core.model.admin']
                .includes(typeof permission === 'string' ? permission : '')),
          },
          pluginSDK: {
            i18n: (key: string) => ({
              'training_core.modelRegistry.messages.promotionSubmitted': '晋级请求已提交审批',
              'training_core.modelRegistry.messages.promotionApproved': '晋级已批准，模型阶段已更新',
              'training_core.modelRegistry.messages.promotionRejected': '该晋级请求已被拒绝',
              'training_core.modelRegistry.confirmPromotionTitle': '提交模型晋级请求',
              'training_core.modelRegistry.confirmRejectTitle': '拒绝模型晋级',
              'training_core.modelRegistry.promotionConflictTitle': '晋级请求已结束',
              'training_core.modelRegistry.promotionResubmit': '重新提交晋级请求',
            'training_core.modelRegistry.stageOptions.none': '草稿',
            'training_core.modelRegistry.stageOptions.dev': '开发',
            'training_core.modelRegistry.stageOptions.staging': '预发布',
            'training_core.modelRegistry.stageOptions.prod': '生产',
            'training_core.modelRegistry.stageOptions.archived': '已归档',
            'training_core.modelRegistry.stageOptions.unknown': '未知阶段',
            }[key] || key),
          },
        },
        stubs,
      },
    })
  }

  it('opens a local confirmation dialog with a fresh approval token on submit', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([version])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce(version)
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce([])
    const post = vi.fn().mockResolvedValue({ status: 1, data: { ...promotion } })
    const wrapper = mountPromotion(get, post)
    await flushPromises()
    await wrapper.find('[data-test="select-model"]').trigger('click')
    await flushPromises()

    const requestPromotion = wrapper.find('[data-test="request-promotion"]')
    expect(requestPromotion.exists()).toBe(true)
    await requestPromotion.trigger('click')
    await flushPromises()

    const submit = wrapper.find('[data-test="promotion-dialog-submit"]')
    expect(submit.exists()).toBe(true)
    await submit.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    const [url, body] = post.mock.calls[0]
    expect(url).toContain('transition-stage')
    expect(body).toMatchObject({ to_stage: 'prod' })
    expect(typeof body.approval_token).toBe('string')
    expect(String(body.approval_token).length).toBeGreaterThan(0)
    expect(wrapper.find('[data-test="promotion-dialog-submit"]').exists()).toBe(false)
  })

  it('keeps the dialog open on 409 and resubmits with a different approval token', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([version])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce(version)
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([version])
      .mockResolvedValueOnce([])
    const post = vi.fn()
      .mockRejectedValueOnce(httpError(409, '该转换的既有晋级请求已被拒绝，请确认后重新提交'))
      .mockResolvedValueOnce({ status: 1, data: { ...promotion } })
    const wrapper = mountPromotion(get, post)
    await flushPromises()
    await wrapper.find('[data-test="select-model"]').trigger('click')
    await flushPromises()
    await wrapper.find('[data-test="request-promotion"]').trigger('click')
    await flushPromises()

    await wrapper.find('[data-test="promotion-dialog-submit"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="promotion-dialog-title"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('晋级请求已结束')
    expect(wrapper.text()).toContain('该转换的既有晋级请求已被拒绝')

    const firstToken = post.mock.calls[0][1].approval_token
    expect(firstToken).toBeTruthy()
    expect(wrapper.find('[data-test="promotion-dialog-title"]').exists()).toBe(true)

    // 409 后对话框保留并换用新的 approval_token 提交成功
    await wrapper.find('[data-test="promotion-dialog-submit"]').trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(2)
    const secondToken = post.mock.calls[1][1].approval_token
    expect(secondToken).not.toBe(firstToken)
    expect(wrapper.find('[data-test="promotion-dialog-title"]').exists()).toBe(false)
  })

  it('rejects a pending promotion through a local reason dialog and refreshes lists', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([promotion])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([model])
    const post = vi.fn().mockResolvedValue({ status: 1, data: { ...promotion, state: 'rejected' } })
    const wrapper = mountPromotion(get, post)
    await flushPromises()

    expect(wrapper.find('.training-model-registry__promotions').exists()).toBe(true)
    await wrapper.find('[data-test="reject-promotion"]').trigger('click')
    await flushPromises()
    const submit = wrapper.find('[data-test="reject-promotion-dialog-submit"]')
    expect(submit.exists()).toBe(true)
    await submit.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    const [url, body] = post.mock.calls[0]
    expect(url).toContain('reject')
    expect(body).toHaveProperty('reason')
    expect(body).toHaveProperty('expected_updated_at')
    expect(wrapper.find('[data-test="reject-promotion-dialog-submit"]').exists()).toBe(false)
    // 项目详情 + 初始模型列表 + 初始晋级列表（mount）
    // + 驳回后晋级列表 + 驳回后主列表（未选中模型，跳过版本/别名请求）
    expect(get.mock.calls.length).toBe(5)
  })

  it('keeps the reject dialog open when the reject request fails', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([promotion])
    const post = vi.fn().mockRejectedValueOnce(new Error('network'))
    const wrapper = mountPromotion(get, post)
    await flushPromises()

    await wrapper.find('[data-test="reject-promotion"]').trigger('click')
    await flushPromises()

    await wrapper.find('[data-test="reject-promotion-dialog-submit"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="reject-promotion-dialog-submit"]').exists()).toBe(true)
  })

  it.each(['approve', 'reject'])('reports a recorded %s vote as pending instead of failed', async (action) => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([promotion])
      .mockResolvedValueOnce([promotion])
    const post = vi.fn().mockRejectedValue({ response: { status: 409, data: { code: 'training.model.approval_pending' } } })
    const wrapper = mountPromotion(get, post)
    await flushPromises()
    await wrapper.find(`[data-test="${action}-promotion"]`).trigger('click')
    await flushPromises()
    if (action === 'reject') {
      await wrapper.find('[data-test="reject-promotion-dialog-submit"]').trigger('click')
      await flushPromises()
    }
    const host = wrapper.vm.$.appContext.provides.pluginFrontendHost
    expect(host.notify).toHaveBeenCalledExactlyOnceWith('training_core.modelRegistry.messages.reviewRecorded', 'info')
    expect(get).toHaveBeenCalledTimes(4)
    expect(wrapper.find('[data-test="reject-promotion-dialog-submit"]').exists()).toBe(false)
  })

  it.each([
    ['training.model.approval_conflict', 'approvalConflict'],
    ['training.model.approval_unavailable', 'approvalUnavailable'],
  ])('localizes %s without an extra transport error notification', async (code, key) => {
    const get = vi.fn().mockResolvedValueOnce({ name: '测试项目' }).mockResolvedValueOnce([model]).mockResolvedValueOnce([promotion])
    const post = vi.fn().mockRejectedValue({ response: { status: 409, data: { code, message: code } } })
    const wrapper = mountPromotion(get, post)
    await flushPromises()
    await wrapper.find('[data-test="approve-promotion"]').trigger('click')
    await flushPromises()
    const host = wrapper.vm.$.appContext.provides.pluginFrontendHost
    expect(host.notify).toHaveBeenCalledExactlyOnceWith(`training_core.modelRegistry.errors.${key}`, 'error')
  })

  it('retries only the confirmed request with a one-time code', async () => {
    const get = vi.fn().mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model]).mockResolvedValueOnce([promotion])
      .mockResolvedValueOnce([]).mockResolvedValueOnce([model])
    const post = vi.fn().mockRejectedValueOnce({
      response: { status: 403, data: { code: 'training.model.step_up_required' } },
    }).mockResolvedValueOnce({ ...promotion, state: 'approved' })
    const wrapper = mountPromotion(get, post)
    await flushPromises()
    await wrapper.find('[data-test="approve-promotion"]').trigger('click')
    await flushPromises()
    expect(post.mock.calls[0][1]).not.toHaveProperty('step_up_token')
    const field = wrapper.getComponent('input[autocomplete="one-time-code"]')
    field.vm.$emit('update:modelValue', '123456')
    await flushPromises()
    await wrapper.get('[data-test="promotion-step-up-submit"]').trigger('click')
    await flushPromises()
    expect(post.mock.calls[1][0]).toBe(post.mock.calls[0][0])
    expect(post.mock.calls[1][1]).toEqual({
      expected_updated_at: promotion.updated_at, step_up_method: 'totp', step_up_token: '123456',
    })
    expect(wrapper.find('[data-test="promotion-step-up-submit"]').exists()).toBe(false)
  })

  it('refreshes the main registry list after approving so the latest stage chip updates', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ name: '测试项目' })
      .mockResolvedValueOnce([model])
      .mockResolvedValueOnce([promotion])
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([model])
    const post = vi.fn().mockResolvedValue({ status: 1, data: { ...promotion, state: 'approved' } })
    const wrapper = mountPromotion(get, post)
    await flushPromises()

    const approve = wrapper.find('[data-test="approve-promotion"]')
    expect(approve.exists()).toBe(true)
    await approve.trigger('click')
    await flushPromises()

    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toContain('approve')
    // 项目详情 + 初始模型列表 + 初始晋级列表（mount）
    // + 批准后晋级列表 + 批准后的主列表（未选中模型，跳过版本/别名请求）
    expect(get.mock.calls.length).toBe(5)
    expect(get.mock.calls[4][0]).toContain('/models')
  })
})
