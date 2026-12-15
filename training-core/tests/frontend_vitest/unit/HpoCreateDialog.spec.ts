import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import HpoCreateDialog from '../../../frontend/components/HpoCreateDialog.vue'
import zhCN from '../../../frontend/i18n/zh-CN.json'

const project = '90fd3c0f-a3cb-41da-b07c-25e0e06629bb'
const experiment = '94802e79-a693-4351-9603-b4a8975eaca1'
const pass = { template: '<div><slot /></div>' }
function harness(canWrite = true) {
  return mount(HpoCreateDialog, { props: { modelValue: true, projectId: project, experiments: [{ id: experiment, name: '图像分类' }],
    experimentsLoading: false, experimentsError: '', creating: false, error: '', canWrite, canReadEnvironment: true, resetVersion: 0 }, global: { provide: { pluginSDK: { i18n: (key: string) => key === 'training_core.common.actions.retry' ? zhCN.training_core.common.actions.retry : key } }, stubs: {
    HpoTemplateResources: { emits: ['selection', 'available'], mounted() { this.$emit('selection', { environment: '6e4b9ec0-9a2d-435c-bcff-3b086f14c0e9' }); this.$emit('available', true) }, template: '<div />' },
    VDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' }, VCard: pass, VCardTitle: pass, VCardText: pass, VCardActions: pass, VSpacer: pass, VAlert: pass, VTable: { template: '<table><slot /></table>' },
    VTextField: { props: ['modelValue', 'label', 'type'], emits: ['update:modelValue'], template: '<input :aria-label="label" :value="modelValue" @input="$emit(\'update:modelValue\', type === \'number\' ? Number($event.target.value) : $event.target.value)" />' },
    VSelect: { props: ['modelValue', 'label', 'items'], emits: ['update:modelValue'], template: '<select :aria-label="label" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option v-for="item in items" :value="typeof item === \'object\' ? item.value : item">{{ typeof item === \'object\' ? item.title : item }}</option></select>' },
    VBtn: { props: ['disabled'], emits: ['click'], template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>' },
  } } })
}
async function valid(wrapper: ReturnType<typeof harness>) {
  await wrapper.get('input[aria-label="Study 名称"]').setValue('学习率实验')
  await wrapper.get('select[aria-label="实验"]').setValue(experiment)
}
function confirm(wrapper: ReturnType<typeof harness>) { return wrapper.findAll('button').find(item => item.text() === '确认')! }

describe('HPO结构化创建表单', () => {
  it('keeps runtime defaults optional and sends an explicit GPU pair and working directory', async () => {
    const wrapper = harness()
    await valid(wrapper)
    const inputs = wrapper.findAll('details input')
    await inputs[0].setValue('workspace/train')
    await inputs[2].setValue('Tesla P4')
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    await inputs[1].setValue('nvidia')
    await confirm(wrapper).trigger('click')
    expect(wrapper.emitted('submit')?.[0]?.[0]).toMatchObject({
      job_template: { working_dir: 'workspace/train', gpu_request: { vendor: 'nvidia', model: 'Tesla P4' } },
    })
  })
  it('实验失败可在当前表单重试，参数草稿保留且加载时禁用重试', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.setProps({ experimentsError: '实验列表加载失败，请重试', experiments: [] })
    const retry = () => wrapper.findAll('button').find(item => item.text() === '重试')!
    await retry().trigger('click')
    expect(wrapper.emitted('retry-experiments')).toHaveLength(1)
    expect(wrapper.get('input[aria-label="Study 名称"]').element.value).toBe('学习率实验')
    expect(wrapper.get('input[aria-label="参数名"]').element.value).toBe('learning_rate')
    await wrapper.setProps({ experimentsLoading: true })
    expect(retry().attributes('disabled')).toBeDefined()
    await retry().trigger('click')
    expect(wrapper.emitted('retry-experiments')).toHaveLength(1)
    wrapper.unmount()
  })
  it('离散候选值按输入提交，移除参数不留下搜索空间项，最后一行不能删除', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.findAll('button').find(item => item.text() === '添加参数')!.trigger('click')
    await wrapper.findAll('input[aria-label="参数名"]')[1].setValue('optimizer')
    await wrapper.findAll('select[aria-label="类型"]')[1].setValue('categorical')
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    await wrapper.get('input[aria-label="范围或候选值"]').setValue('adam, sgd, adamw')
    await confirm(wrapper).trigger('click')
    expect((wrapper.emitted('submit')![0][0] as { search_space: Record<string, unknown> }).search_space.optimizer).toEqual({ type: 'categorical', vals: ['adam', 'sgd', 'adamw'] })
    await wrapper.findAll('button[aria-label="移除参数"]')[1].trigger('click')
    await confirm(wrapper).trigger('click')
    expect(Object.keys((wrapper.emitted('submit')![1][0] as { search_space: object }).search_space)).toEqual(['learning_rate'])
    expect(wrapper.get('button[aria-label="移除参数"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('重复参数名不能静默覆盖搜索空间，修正后可提交', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.findAll('button').find(item => item.text() === '添加参数')!.trigger('click')
    const names = wrapper.findAll('input[aria-label="参数名"]')
    await names[1].setValue(' learning_rate ')
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    await confirm(wrapper).trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()
    await names[1].setValue('momentum')
    expect(confirm(wrapper).attributes('disabled')).toBeUndefined()
    await confirm(wrapper).trigger('click')
    expect(Object.keys((wrapper.emitted('submit')![0][0] as { search_space: object }).search_space)).toEqual(['learning_rate', 'momentum'])
    wrapper.unmount()
  })
  it.each(['0', '1.5', '501'])('Trial非法值%s不能提交', async value => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.get('input[aria-label="最大 Trial 数"]').setValue(value)
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('并发超过Trial或20上限不能提交', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.get('input[aria-label="最大并发"]').setValue('11')
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    await wrapper.get('input[aria-label="最大并发"]').setValue('21')
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    await wrapper.get('input[aria-label="最大并发"]').setValue('1')
    expect(confirm(wrapper).attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })
  it('ASHA整数范围与后台一致，负指数log范围仍合法', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.get('select[aria-label="搜索策略"]').setValue('asha')
    await wrapper.get('input[aria-label="Divisor"]').setValue('1')
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    await wrapper.get('input[aria-label="Divisor"]').setValue('4')
    await wrapper.get('select[aria-label="类型"]').setValue('log')
    await wrapper.get('input[aria-label="最小值"]').setValue('-5')
    await wrapper.get('input[aria-label="最大值"]').setValue('-2')
    expect(confirm(wrapper).attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })
  it('切回随机时隐藏ASHA错误不进入提交，返回ASHA仍保留其草稿', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.get('select[aria-label="搜索策略"]').setValue('asha')
    await wrapper.get('input[aria-label="Divisor"]').setValue('1')
    await wrapper.get('select[aria-label="搜索策略"]').setValue('random')
    await confirm(wrapper).trigger('click')
    expect((wrapper.emitted('submit')![0][0] as { asha_divisor: number }).asha_divisor).toBe(4)
    await wrapper.get('select[aria-label="搜索策略"]').setValue('asha')
    expect(wrapper.get('input[aria-label="Divisor"]').element.value).toBe('1')
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('已有字段生成类型化payload，不包含额外内部参数', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await confirm(wrapper).trigger('click')
    expect(wrapper.emitted('submit')?.[0][0]).toEqual({ experiment_id: experiment, name: '学习率实验', strategy: 'random', objective_metric: 'loss', direction: 'minimize',
      max_trials: 10, max_concurrent_trials: 1, search_space: { learning_rate: { type: 'double', minval: 0.0001, maxval: 0.1 } },
      job_template: { entrypoint: 'python train.py', env_preset_version_id: '6e4b9ec0-9a2d-435c-bcff-3b086f14c0e9', gpu_request: { count: 1, kind: 'gpu' } }, asha_num_rungs: 3, asha_divisor: 4, asha_rung_interval: 100 })
    wrapper.unmount()
  })
  it('只读身份或未知实验不能提交', async () => {
    const wrapper = harness(false)
    await valid(wrapper)
    await confirm(wrapper).trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()
    await wrapper.setProps({ canWrite: true, experiments: [] })
    expect(confirm(wrapper).attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
  it('取消重开保留草稿，成功reset或项目切换清除旧实验', async () => {
    const wrapper = harness()
    await valid(wrapper)
    await wrapper.findAll('button').find(item => item.text() === '取消')!.trigger('click')
    await wrapper.setProps({ modelValue: false }); await wrapper.setProps({ modelValue: true })
    expect(wrapper.get('input[aria-label="Study 名称"]').element.value).toBe('学习率实验')
    await wrapper.setProps({ resetVersion: 1 }); await flushPromises()
    expect(wrapper.get('input[aria-label="Study 名称"]').element.value).toBe('')
    await valid(wrapper); await wrapper.setProps({ projectId: experiment })
    expect(wrapper.get('select[aria-label="实验"]').element.value).toBe('')
    wrapper.unmount()
  })
  it('在途确认和取消禁用，不能重复提交或关闭', async () => {
    const wrapper = harness()
    await valid(wrapper); await wrapper.setProps({ creating: true })
    await confirm(wrapper).trigger('click')
    await wrapper.findAll('button').find(item => item.text() === '取消')!.trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })
})
