import fs from 'node:fs'
import path from 'node:path'
import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import PipelineEditorCanvas from '../../../frontend/components/PipelineEditorCanvas.vue'
import {
  parsePipelineDetail,
  parsePipelineList,
  parsePipelineLineage,
  parsePipelineRunDetail,
  parsePipelineRunTrigger,
  parsePipelineRuns,
  parsePipelineValidation,
} from '../../../frontend/composables/pipelineParsers.ts'
import { buildPipelineRunLifecycleItems, selectActivePipelineJobId } from '../../../frontend/composables/pipelineRunPresentation.ts'
import {
  parsePipelineCapacity,
  parsePipelineCodeSnapshotList,
  parsePipelineDatasetList,
  parsePipelineDatasetVersionList,
  parsePipelinePresetList,
  parsePipelinePresetVersionList,
  parsePipelineSecretList,
} from '../../../frontend/composables/pipelineReferenceParsers.ts'

const listItem = {
  pipeline_id: 'pipeline-1',
  project_id: 'project-1',
  name: 'vision-training',
  description: 'Train and evaluate a vision model',
  version: 2,
  is_valid: true,
  validation_error: null,
  ready_to_run: false,
  created_at: '2026-08-26T08:00:00Z',
  updated_at: '2026-08-26T08:30:00Z',
  step_count: 2,
  trigger_mode: 'manual',
  latest_run_state: 'completed',
  latest_run_at: '2026-08-26T08:25:00Z',
  owner_name: 'Codex Admin',
}

const detail = {
  ...listItem,
  steps: [
    {
      step_id: 'step-1',
      step_key: 'train',
      name: 'Train',
      description: '',
      job_spec_json: { entrypoint: 'python train.py', dataset_version_ids: ['dataset-version-1'] },
      retry_limit: 1,
      order_index: 0,
    },
    {
      step_id: 'step-2',
      step_key: 'evaluate',
      name: 'Evaluate',
      description: '',
      job_spec_json: { code_snapshot_id: 'snapshot-1' },
      retry_limit: 0,
      order_index: 1,
    },
  ],
  edges: [{ edge_id: 'edge-1', from_step_id: 'step-1', to_step_id: 'step-2' }],
}

describe('Training pipeline frontend contract', () => {
  it('preserves canvas edit permissions and selection constraints in the action menu', async () => {
    const wrapper = mount(PipelineEditorCanvas, {
      props: { steps: detail.steps.slice(0, 1), edges: [], conditionals: [], selectedStepId: '', canWrite: false },
      global: {
        provide: { pluginSDK: { i18n: (key: string) => key } },
        stubs: {
          VBtn: { template: '<button><slot /></button>' },
          VIcon: true,
          VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
          VList: { template: '<div><slot /></div>' },
          VListItem: { props: ['title', 'disabled'], emits: ['click'], template: '<button :aria-label="title" :disabled="disabled" @click="$emit(\'click\')">{{ title }}</button>' },
        },
      },
    })
    expect(wrapper.find('[aria-label="training_core.pipelines.actions.more"]').exists()).toBe(false)
    await wrapper.setProps({ canWrite: true })
    const add = wrapper.get('[aria-label="training_core.pipelines.editor.addDependency"]')
    const remove = wrapper.get('[aria-label="training_core.pipelines.removeStep"]')
    expect(add.attributes('disabled')).toBeDefined()
    expect(remove.attributes('disabled')).toBeDefined()
    await wrapper.setProps({ steps: detail.steps, selectedStepId: 'step-1' })
    await add.trigger('click')
    await remove.trigger('click')
    expect(wrapper.emitted('add-edge')).toEqual([[]])
    expect(wrapper.emitted('remove-selected')).toEqual([[]])
    wrapper.unmount()
  })

  it('keeps the desktop canvas tall enough and the arrow slot within its connector', () => {
    const source = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/PipelineEditorCanvas.vue'), 'utf8')
    expect(source).toContain('height: min(640px, calc(100vh - 300px));')
    expect(source).toContain('pipeline-editor-canvas__content')
    expect(source).toContain('pipeline-editor-canvas__branches')
    expect(source).toContain('function isPhoneViewport')
    expect(source).toContain("window.matchMedia('(max-width: 600px)')")
    expect(source).not.toContain('if (viewport.clientWidth <= 600)')
    expect(source).toContain('overflow-wrap: anywhere;')
    expect(source).toContain('.pipeline-editor-canvas__connector-line {\n    width: 10px;')
    expect(source).toContain('flex: 0 0 18px;')
    expect(source).toContain('gap: 0;')
    expect(source).toContain('width: 10px;\n    flex-basis: 10px;\n    height: 1px;')
    expect(source).toContain('icon="mdi-source-branch" size="18" color="secondary"')
    expect(source).not.toContain('color="deep-purple"')
  })

  it('keeps the editor workspace and canvas free of horizontal overflow at 1280px', () => {
    const workspace = fs.readFileSync(path.resolve(__dirname, '../../../frontend/TrainingPipelineEditor.vue'), 'utf8')
    // 三档列模板均不得带硬性像素下界（曾导致 1280 视口水平溢出 70px）。
    expect(workspace).toContain('grid-template-columns: 172px minmax(0, 1fr) 304px;')
    expect(workspace).toContain('grid-template-columns: 172px minmax(0, 1fr) minmax(300px, 0.95fr);')
    expect(workspace).toContain('grid-template-columns: 168px minmax(0, 1fr);')
    expect(workspace).not.toContain('minmax(470px, 1fr)')
    expect(workspace).not.toContain('minmax(330px, 1fr)')

    const canvas = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/PipelineEditorCanvas.vue'), 'utf8')
    // 桌面画布内容垂直居中且不再保留 152px 顶部大留白。
    expect(canvas).toContain('padding: 40px 20px 48px;')
    expect(canvas).not.toContain('padding: 152px 20px 72px;')
    // ≥1200 节点卡为 128px 竖排布局（横排 96px 小卡过挤）。
    expect(canvas).toContain('width: 128px;\n    flex-basis: 128px;')
    expect(canvas).toContain('grid-template-columns: minmax(0, 1fr);')
    expect(canvas).not.toContain('width: 96px;\n    flex-basis: 96px;')
  })

  it('keeps long mobile step references readable instead of ellipsizing them', () => {
    const source = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/PipelineStepConfigPanel.vue'), 'utf8')
    expect(source).toContain('.pipeline-step-config__mobile-summary-value')
    expect(source).toContain('overflow-wrap: anywhere;')
    expect(source).toContain('white-space: normal;')
    expect(source).not.toContain('text-overflow: ellipsis;\n    white-space: nowrap;')
  })

  it('keeps mobile pipeline lifecycle labels and timestamps fully readable', () => {
    const source = fs.readFileSync(path.resolve(__dirname, '../../../frontend/TrainingPipelineRunDetail.vue'), 'utf8')
    expect(source).toContain('<time')
    expect(source).toContain(':datetime="item.time"')
    expect(source).toContain('.training-pipeline-run-detail__lifecycle-label')
    expect(source).toContain('overflow: visible; overflow-wrap: anywhere; text-overflow: clip; white-space: normal;')
    expect(source).toContain('title="formatLifecycleTime(item.time)"')
  })

  it('uses theme tokens for the conditional node library color', () => {
    const source = fs.readFileSync(path.resolve(__dirname, '../../../frontend/components/PipelineNodeLibrary.vue'), 'utf8')
    expect(source).toContain("color: 'secondary'")
    expect(source).not.toContain("color: 'deep-purple'")
  })

  it('keeps run lineage failures distinct from an empty artifacts state', () => {
    const source = fs.readFileSync(path.resolve(__dirname, '../../../frontend/TrainingPipelineRunDetail.vue'), 'utf8')
    expect(source).toContain('lineageError')
    expect(source).toContain('lineageLoading')
    expect(source).toContain('retryLineage')
    expect(source).toContain('training_core.pipelines.runPage.lineageLoadFailed')
    expect(source).toContain("if (response === null) throw new Error('lineage')")
    expect(source).toContain('overflow-wrap: anywhere; text-overflow: clip; white-space: normal; word-break: break-word;')
  })

  it('renders a connector only for an actual adjacent dependency edge', () => {
    const stubs = {
      VBtn: { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' },
      VIcon: { props: ['icon'], template: '<i class="v-icon" :data-icon="icon" />' },
      VMenu: { template: '<div><slot name="activator" :props="{}" /><slot /></div>' },
      VList: { template: '<div><slot /></div>' },
      VListItem: { props: ['title', 'disabled'], template: '<button :disabled="disabled">{{ title }}</button>' },
    }
    const props = {
      steps: [
        { step_id: 'step-1', step_key: 'train', name: 'Train', description: '', job_spec_json: {}, retry_limit: 0, order_index: 0 },
        { step_id: 'step-2', step_key: 'evaluate', name: 'Evaluate', description: '', job_spec_json: {}, retry_limit: 0, order_index: 1 },
      ],
      conditionals: [],
      selectedStepId: 'step-2',
      canWrite: true,
    }

    const unlinked = mount(PipelineEditorCanvas, {
      props: { ...props, edges: [] },
      global: { provide: { pluginSDK: { i18n: (key: string) => key } }, stubs },
    })
    expect(unlinked.findAll('.pipeline-editor-canvas__connector')).toHaveLength(1)
    expect(unlinked.findAll('.pipeline-editor-canvas__connector .v-icon')).toHaveLength(0)
    expect(unlinked.find('.pipeline-editor-canvas__connector').classes()).toContain('pipeline-editor-canvas__connector--unlinked')

    const linked = mount(PipelineEditorCanvas, {
      props: {
        ...props,
        edges: [{ edge_id: 'edge-1', from_step_id: 'step-1', to_step_id: 'step-2' }],
      },
      global: { provide: { pluginSDK: { i18n: (key: string) => key } }, stubs },
    })
    expect(linked.findAll('.pipeline-editor-canvas__connector .v-icon')).toHaveLength(1)
    expect(linked.findAll('.pipeline-editor-canvas__connector-line')).toHaveLength(1)
    expect(linked.find('[role="toolbar"]').exists()).toBe(true)
    expect(linked.find('.pipeline-editor-canvas__grid').exists()).toBe(true)
    expect(linked.find('.pipeline-editor-canvas__zoom-value').text()).toBe('100%')
  })

  it('parses real list, detail, and run envelopes', () => {
    expect(parsePipelineList({ list: [listItem], maxPage: 1, currentPage: 1 })).toEqual([listItem])
    expect(parsePipelineDetail(detail).steps).toHaveLength(2)
    expect(parsePipelineDetail(detail).edges).toHaveLength(1)
    expect(parsePipelineRuns([{
      run_id: 'run-1', pipeline_id: 'pipeline-1', project_id: 'project-1',
      experiment_id: null, state: 'completed', started_at: '2026-08-26T08:20:00Z',
      finished_at: '2026-08-26T08:25:00Z', created_at: '2026-08-26T08:20:00Z',
    }])).toHaveLength(1)
  })

  it('parses the run trigger envelope including dispatched entry jobs', () => {
    expect(parsePipelineRunTrigger({
      run_id: 'run-1',
      pipeline_id: 'pipeline-1',
      state: 'running',
      entry_steps: ['step-1'],
      total_steps: 2,
      dispatched_jobs: ['job-1'],
    })).toEqual({
      run_id: 'run-1',
      pipeline_id: 'pipeline-1',
      state: 'running',
      entry_steps: ['step-1'],
      total_steps: 2,
      dispatched_jobs: ['job-1'],
    })
    expect(parsePipelineRunTrigger({
      run_id: 'run-1',
      pipeline_id: 'pipeline-1',
      state: 'running',
      entry_steps: [],
      total_steps: 0,
    }).dispatched_jobs).toEqual([])
  })

  it('rejects malformed run trigger envelopes', () => {
    expect(() => parsePipelineRunTrigger({
      run_id: 'run-1',
      pipeline_id: 'pipeline-1',
      state: 'running',
      entry_steps: ['step-1'],
      total_steps: 2,
      dispatched_jobs: ['job-1'],
      unexpected: 'value',
    })).toThrow('流水线运行创建响应包含未知字段')
    expect(() => parsePipelineRunTrigger({
      run_id: 'run-1',
      pipeline_id: 'pipeline-1',
      state: 'running',
      entry_steps: ['step-1'],
      total_steps: 2,
      dispatched_jobs: [42],
    })).toThrow('流水线入口派发任务无效')
  })

  it('rejects unknown fields instead of rendering an untrusted false-empty state', () => {
    expect(() => parsePipelineList({ list: [{ ...listItem, unexpected: 'value' }] })).toThrow()
    expect(() => parsePipelineDetail({ ...detail, extra: true })).toThrow()
    expect(() => parsePipelineRuns({ list: [{
      run_id: 'run-1', pipeline_id: 'pipeline-1', project_id: 'project-1',
      experiment_id: null, state: 'completed', started_at: null, finished_at: null,
      created_at: null, internal_job_id: 'job-1',
    }] })).toThrow()
    expect(() => parsePipelineDetail({
      ...detail,
      steps: [{ ...detail.steps[0], job_spec_json: { unexpected: true } }],
    })).toThrow()
  })

  it('parses server validation issues and keeps incomplete GPU drafts editable', () => {
    expect(parsePipelineDetail({
      ...detail,
      steps: [{
        ...detail.steps[0],
        job_spec_json: { gpu_request: { count: 1, vendor: '' } },
      }],
    }).steps[0].job_spec_json.gpu_request).toMatchObject({ count: 1, vendor: '' })
    expect(parsePipelineValidation({
      pipeline_id: 'pipeline-1',
      is_valid: true,
      ready_to_run: false,
      errors: [],
      warnings: [{ code: 'step_incomplete', step_key: 'train', fields: ['environment'] }],
      step_count: 2,
      edge_count: 1,
    }).warnings[0].code).toBe('step_incomplete')
  })

  it('parses the run detail projection and rejects untrusted fields', () => {
    const run = parsePipelineRunDetail({
      run_id: 'run-1',
      pipeline_id: 'pipeline-1',
      project_id: 'project-1',
      pipeline_name: 'vision-training',
      pipeline_version: 2,
      experiment_id: null,
      state: 'running',
      started_at: '2026-08-26T08:20:00Z',
      finished_at: null,
      created_at: '2026-08-26T08:20:00Z',
      updated_at: '2026-08-26T08:20:01Z',
      triggered_by: 'Codex Admin',
      trigger_mode: 'manual',
      error_message: '',
      duration_seconds: 12,
      inputs: {
        environments: [{ label: 'PyTorch CUDA 12.4 v3', step_name: 'Train' }],
        datasets: [{ label: 'animals v3', step_name: 'Train' }],
        code_snapshots: [{ label: 'Ready · main', step_name: 'Train' }],
        secrets: [{ label: 'hf-token-readonly', step_name: 'Train' }],
        entrypoints: ['python train.py'],
        gpu_requests: [{ count: 1, vendor: 'NVIDIA', min_memory_gb: 24, step_name: 'Train' }],
      },
      steps: [{
        step_run_id: 'step-run-1',
        step_id: 'step-1',
        step_key: 'train',
        step_name: 'Train',
        job_id: null,
        state: 'running',
        retry_attempt: 0,
        retry_limit: 1,
        started_at: '2026-08-26T08:20:00Z',
        finished_at: null,
        error_message: '',
        duration_seconds: 12,
      }],
    })
    expect(run.inputs?.datasets[0].label).toBe('animals v3')
    expect(run.steps[0].duration_seconds).toBe(12)
    expect(parsePipelineRunDetail({ ...run, pipeline_version: null,
      steps: run.steps.map(step => ({ ...step, retry_limit: null })),
    }).steps[0].retry_limit).toBeNull()
    for (const retry_limit of [undefined, false, '0']) {
      expect(() => parsePipelineRunDetail({ ...run,
        steps: run.steps.map(step => ({ ...step, retry_limit })),
      })).toThrow()
    }
    expect(() => parsePipelineRunDetail({
      ...run,
      unexpected: true,
    })).toThrow()

    const lineage = parsePipelineLineage({
      pipeline_id: 'pipeline-1',
      project_id: 'project-1',
      pipeline_name: 'vision-training',
      nodes: [{ id: 'step-1', type: 'step', step_key: 'train', name: 'Train' }],
      edges: [],
      run_states: {
        'step-1': { state: 'running', job_id: null, retry_attempt: 0 },
      },
      artifacts: [{
        step_id: 'step-1',
        artifact_id: 'artifact-1',
        artifact_type: 'checkpoint',
        name: 'model.pt',
        size_bytes: 1024,
        object_key: 'runs/run-1/model.pt',
      }],
    })
    expect(lineage.artifacts[0].name).toBe('model.pt')
    expect(lineage.artifacts[0].size_bytes).toBe(1024)
    expect(lineage.artifacts[0].object_key).toContain('model.pt')

    expect(parsePipelineRunTrigger({
      run_id: 'run-2',
      pipeline_id: 'pipeline-1',
      state: 'running',
      entry_steps: ['step-1'],
      total_steps: 1,
    }).total_steps).toBe(1)
  })

  it('projects the lifecycle from real step states and follows the active job', () => {
    const steps = [
      { step_run_id: 'step-run-1', step_id: 'step-1', step_key: 'dataset', step_name: '数据版本', job_id: null, state: 'completed', retry_attempt: 0, retry_limit: 0, started_at: '2026-08-26T09:13:00Z', finished_at: '2026-08-26T09:13:05Z', error_message: '', duration_seconds: 5 },
      { step_run_id: 'step-run-2', step_id: 'step-2', step_key: 'check', step_name: '数据检查', job_id: null, state: 'completed', retry_attempt: 0, retry_limit: 0, started_at: '2026-08-26T09:13:05Z', finished_at: '2026-08-26T09:13:26Z', error_message: '', duration_seconds: 21 },
      { step_run_id: 'step-run-3', step_id: 'step-3', step_key: 'train', step_name: '训练', job_id: 'job-train', state: 'running', retry_attempt: 0, retry_limit: 1, started_at: '2026-08-26T09:13:27Z', finished_at: null, error_message: '', duration_seconds: 12 },
      { step_run_id: 'step-run-4', step_id: 'step-4', step_key: 'evaluate', step_name: '评估', job_id: 'job-evaluate', state: 'pending', retry_attempt: 0, retry_limit: 0, started_at: null, finished_at: null, error_message: '', duration_seconds: null },
    ] as const
    const lifecycle = buildPipelineRunLifecycleItems(steps, [{ key: 'fallback', label: 'fallback', state: 'pending' }])
    expect(lifecycle.map(item => [item.label, item.state])).toEqual([
      ['数据版本', 'completed'],
      ['数据检查', 'completed'],
      ['训练', 'running'],
      ['评估', 'pending'],
    ])
    expect(lifecycle[0].time).toBe('2026-08-26T09:13:05Z')
    expect(selectActivePipelineJobId(steps)).toBe('job-train')
    expect(selectActivePipelineJobId(steps.map(step => ({ ...step, state: 'completed' as const })))).toBe('job-train')
    expect(buildPipelineRunLifecycleItems([], [{ key: 'fallback', label: 'fallback', state: 'pending' }])).toEqual([{ key: 'fallback', label: 'fallback', state: 'pending', time: null }])
  })

  it('parses the real reference contracts used by the editor', () => {
    const preset = parsePipelinePresetList({
      list: [{
        id: 'preset-1', project_id: 'project-1', name: 'PyTorch CUDA 12.4', archived: false,
        kind: 'docker', latest_version: 3, latest_version_at: null, created_at: null,
        version_count: 1, job_count: 1, latest_cuda_version: '12.4', latest_python_version: '3.11',
        latest_docker_image: 'pytorch:2.4', latest_framework: null, latest_image_source_type: null,
        latest_image_name: null, latest_image_tag: null, latest_description: null,
        latest_environment_variable_names: [],
      }],
      maxPage: 1, currentPage: 1, project_name: 'project-1',
    })[0]
    expect(parsePipelinePresetVersionList({
      list: [{
        id: 'preset-v3', preset_id: 'preset-1', project_id: 'project-1', version: 3,
        kind: 'docker', spec_json: { image: 'pytorch:2.4' }, created_by_id: 1,
        created_at: null,
      }],
      maxPage: 1, currentPage: 1,
    }, preset)[0].label).toContain('v3')

    const dataset = parsePipelineDatasetList({
      list: [{
        id: 'dataset-1', project_id: 'project-1', name: 'animals', archived: false,
        created_at: null, updated_at: null, default_branch_name: 'main',
        latest_version_id: 'dataset-v3', latest_version: 'v3', version_count: 1,
        latest_file_count: 0, latest_size_bytes: 0, referenced_job_count: 0,
        governance: { schema: 'unavailable', profile: 'unavailable', quality: 'unconfigured' },
      }],
      maxPage: 1, currentPage: 1,
    })[0]
    expect(parsePipelineDatasetVersionList({
      list: [{
        id: 'dataset-v3', dataset_id: 'dataset-1', branch_id: '', version: 'v3',
        content_hash: 'c', manifest_object_key: 'm', total_size_bytes: 1,
        project_id: 'project-1', source_uri: 's', parent_version_id: '',
        created_by_id: 1, created_by_name: 'admin', created_at: null, file_count: 0, sample_count: null,
      }],
      maxPage: 1, currentPage: 1,
    }, dataset)[0].label).toBe('animals / v3')

    expect(parsePipelineCodeSnapshotList({
      list: [{
        id: 'snapshot-1', project_id: 'project-1', repository_id: 'repo-1',
        upload_package_id: null, source_kind: 'git', commit_sha: 'sha-1',
        commit_subject: '', commit_author: '', committed_at: null,
        content_hash: 'hash-1', object_key: 'object-1', size_bytes: 12,
        branch: 'main', ref: 'main', archive_format: 'tar.gz', status: 'ready',
        created_at: null, error_message: '',
      }],
      maxPage: 1, currentPage: 1,
    })).toEqual([{ id: 'snapshot-1', label: 'Git / main' }])

    expect(parsePipelineSecretList({
      list: [{
        id: 'secret-1', project_id: 'project-1', name: 'hf-token-readonly',
        description: 'Read-only Hugging Face token', host_secret_ref: 'secret://x',
        masked_value: '••', metadata: {}, expires_at: null, revoked_at: null,
        last_used_at: null, created_by_id: 1, updated_by_id: 1, created_at: null,
        updated_at: null, version: 0,
      }],
      maxPage: 1, currentPage: 1,
    })).toEqual([{ id: 'hf-token-readonly', label: 'hf-token-readonly' }])

    expect(parsePipelineCapacity({
      total_gpus_by_vendor: {}, free_gpus_by_vendor: {}, total_gpus: 0,
      free_gpus_total: 0, max_free_gpus_per_node: 0, by_node: [],
    })).toMatchObject({ total_gpus: 0, free_gpus_total: 0, by_node: [] })
  })
})
