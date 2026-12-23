import { flushPromises, mount } from '@vue/test-utils'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import { defineComponent, ref } from 'vue'
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'

const pushedRoutes: unknown[] = []

vi.mock('vue-router', () => ({
  useRoute: () => ({
    params: { projectId: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' },
    query: {},
  }),
  useRouter: () => ({
    push: vi.fn(async (target: unknown) => { pushedRoutes.push(target) }),
    replace: vi.fn(async () => undefined),
  }),
}))

vi.mock('@plugin/composables/useTrainingI18n.ts', () => ({
  useTrainingI18n: () => ({ t: (_key: string, fallback?: string) => fallback ?? _key }),
}))

vi.mock('@plugin/composables/useTrainingApi.ts', () => ({
  useTrainingApi: () => ({
    apiCall: async () => null,
    confirm: async () => true,
    showSuccess: () => undefined,
    showError: () => undefined,
    showWarning: () => undefined,
    hasPermission: () => true,
  }),
}))

vi.mock('@plugin/composables/useEnvPresetCatalog.ts', () => ({
  useEnvPresetCatalog: () => ({
    presets: ref([]),
    loading: ref(false),
    loadError: ref(''),
    readFailed: ref(false),
    projectName: ref('yolo-e2e'),
    maxPage: ref(1),
    load: vi.fn(async () => undefined),
    readGeneration: () => 1,
  }),
}))

vi.mock('@plugin/composables/useEnvPresetNavigation.ts', () => ({
  queryPage: () => 1,
  useEnvPresetNavigation: () => ({
    selectPreset: vi.fn(),
  }),
}))

vi.mock('@plugin/composables/useEnvPresetDelete.ts', () => ({
  useEnvPresetDelete: () => ({
    deletingPresetId: ref(''),
    onDeletePreset: vi.fn(),
  }),
}))

import ArtifactOutputsEditor from '@plugin/components/ArtifactOutputsEditor.vue'
import ExperimentDetailHeader from '@plugin/components/ExperimentDetailHeader.vue'
import JobSubmitSummary from '@plugin/components/JobSubmitSummary.vue'
import KeyValueEditor from '@plugin/components/KeyValueEditor.vue'
import ProjectActivityTable from '@plugin/components/ProjectActivityTable.vue'
import ProjectDetailHero from '@plugin/components/ProjectDetailHero.vue'
import TrainingEnvPresetList from '@plugin/TrainingEnvPresetList.vue'
import { parseExperimentDetail } from '@plugin/composables/experimentDetailParsers.ts'

beforeAll(() => vi.stubGlobal('visualViewport', undefined))
afterAll(() => vi.unstubAllGlobals())

const vuetify = createVuetify({ components })

describe('ProjectDetailHero and ExperimentDetailHeader UI polish', () => {
  it('renders clickable root breadcrumb and compact rounded-lg primary action on ProjectDetailHero', async () => {
    const wrapper = mount(ProjectDetailHero, {
      props: {
        project: { name: 'yolo-e2e', description: 'YOLO CPU E2E 验收' },
        ownerLabel: 'E2E 管理员',
        createdAt: '2026/11/23 10:30',
        members: [],
        memberCount: 1,
        memberReadState: 'available',
        statusLabel: '可用',
        statusColor: 'success',
        canManageProject: true,
        loading: false,
        sectionLabel: '代码',
      },
      global: { plugins: [vuetify] },
    })

    const crumb = wrapper.get('button.project-detail-hero__crumb-link')
    await crumb.trigger('click')
    expect(wrapper.emitted('back')).toHaveLength(1)

    expect(wrapper.find('.project-detail-hero__submit-btn').exists()).toBe(false)
    expect(wrapper.find('button[aria-label="刷新"]').classes()).toContain('rounded-lg')
    wrapper.unmount()
  })

  it('keeps ExperimentDetailHeader submit button rounded-lg with neutral icon actions', () => {
    const exp = parseExperimentDetail({
      id: 'f0050000-0000-4000-8000-000000000001',
      project_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
      name: 'yolo-e2e-exp1',
      description: 'Experiment run',
      created_by_id: 1,
    }, 'f0050000-0000-4000-8000-000000000001')

    const wrapper = mount(ExperimentDetailHeader, {
      props: {
        experiment: exp,
        loading: false,
        failed: false,
        deleting: false,
        canReadJobs: true,
        canSubmit: true,
        canDelete: true,
        createdAt: '2026/11/23 10:30',
        sources: [],
        status: { color: 'success', icon: 'mdi-check-circle-outline', label: '已完成' },
      },
      global: { plugins: [vuetify] },
    })

    const submit = wrapper.get('[data-help-id="training.experiment.submit-job"]')
    expect(submit.classes()).toContain('rounded-lg')
    expect(wrapper.findAll('.experiment-detail-header__icon-btn').length).toBeGreaterThanOrEqual(2)
    wrapper.unmount()
  })
})

describe('ProjectActivityTable and TrainingEnvPresetList UI polish', () => {
  it('renders mono job titles and clickable standalone EnvPreset breadcrumbs', async () => {
    pushedRoutes.length = 0
    const activity = mount(ProjectActivityTable, {
      props: {
        kind: 'jobs',
        items: [
          { id: 'job-1', name: 'python train.py', state: 'running', experiment_id: 'exp-1', experiment_name: 'exp-one', submitted_at: '2026-11-23T02:30:00Z' },
        ],
        readState: 'available',
        loading: false,
        time: value => value || '—',
        total: 1,
        page: 1,
        pageSize: 10,
        sortBy: '',
        descending: false,
      },
      global: { plugins: [vuetify] },
    })
    expect(activity.find('.project-activity-table__name--mono').text()).toBe('python train.py')
    expect(activity.find('.project-activity-table__experiment').exists()).toBe(false)
    await activity.setProps({ experimentReadable: true })
    expect(activity.find('.project-activity-table__experiment').text()).toBe('exp-one')
    expect(activity.find('button[aria-label="定位实验"]').exists()).toBe(true)
    await activity.get('button[aria-label="定位实验"]').trigger('click')
    expect(activity.emitted('locateExperiment')).toEqual([['exp-1']])
    activity.unmount()

    const envPresets = mount(TrainingEnvPresetList, {
      props: { embedded: false },
      global: {
        plugins: [vuetify],
        stubs: {
          EnvPresetDetailPanel: defineComponent({ template: '<div />' }),
          EnvPresetEditDialog: defineComponent({ template: '<div />' }),
          EnvPresetRowActions: defineComponent({ template: '<div />' }),
        },
      },
    })
    await flushPromises()
    const crumbs = envPresets.findAll('button.training-envpresets__crumb-link')
    expect(crumbs).toHaveLength(2)
    await crumbs[0].trigger('click')
    await crumbs[1].trigger('click')
    expect(pushedRoutes).toEqual([
      '/plugins/training-core/projects',
      '/plugins/training-core/projects/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
    ])
    envPresets.unmount()
  })
})

describe('JobSubmitSummary, ArtifactOutputsEditor, and KeyValueEditor UI polish', () => {
  it('renders rounded-lg primary submit button and neutral tonal add buttons without pill links', () => {
    const summary = mount(JobSubmitSummary, {
      props: {
        projectLabel: 'yolo-e2e',
        experimentLabel: 'yolo-e2e-exp1',
        environmentLabel: 'yolo-venv-e2e · v1',
        snapshotLabel: '9da8626e',
        datasetLabel: '可选',
        gpuCount: 0,
        resourceKind: 'cpu',
        cpuNodes: 1,
        vendor: '',
        minMemoryGb: 0,
        freeGpus: 0,
        totalGpus: 0,
        runtimeLabel: '1 小时',
        priorityLabel: '普通',
        secretCount: 0,
        ready: true,
      },
      global: { plugins: [vuetify] },
    })
    const confirmBtn = summary.get('[data-help-id="training.job.submit.confirm"]')
    expect(confirmBtn.classes()).toContain('rounded-lg')
    expect(confirmBtn.classes()).toContain('v-btn--variant-flat')
    summary.unmount()

    const outputs = mount(ArtifactOutputsEditor, {
      props: {
        modelValue: [{ name: 'weights', source_path: 'runs/train/weights', type: 'model', required: false }],
      },
      global: { plugins: [vuetify] },
    })
    const buttons = outputs.findAll('button')
    expect(buttons[0].classes()).toContain('rounded-lg')
    expect(buttons[1].classes()).toContain('rounded-lg')
    expect(buttons[1].classes()).toContain('v-btn--variant-tonal')
    expect(buttons[1].classes()).not.toContain('text-primary')
    outputs.unmount()

    const kv = mount(KeyValueEditor, {
      props: {
        modelValue: [['--epochs', '10']],
        keyLabel: '参数',
        valueLabel: '值',
        keyPlaceholder: '--batch-size',
        valuePlaceholder: '32',
        addLabel: '添加参数',
        removeLabel: '删除参数',
        emptyText: '未配置',
      },
      global: { plugins: [vuetify] },
    })
    const kvButtons = kv.findAll('button')
    expect(kvButtons[0].classes()).toContain('rounded-lg')
    expect(kvButtons[1].classes()).toContain('rounded-lg')
    expect(kvButtons[1].classes()).toContain('v-btn--variant-tonal')
    kv.unmount()
  })
})
