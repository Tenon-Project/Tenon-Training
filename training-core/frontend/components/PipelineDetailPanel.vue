<template>
  <section class="pipeline-detail sm-detail-panel sm-detail-panel--scrollable" :aria-label="t('training_core.pipelines.detailAriaLabel', '流水线详情')">
    <div class="pipeline-detail__header sm-detail-panel__header">
      <PluginSheetHandle v-if="mobile" :label="t('training_core.sheet.close')" @close="emit('close')" />
      <div class="pipeline-detail__title-wrap">
        <PluginExpandableTitle :title="pipeline?.name || pipelineName" :reset-key="pipeline?.pipeline_id || pipelineName" collapsible :expand-label="t('training_core.sheet.expandTitle')" :collapse-label="t('training_core.sheet.collapseTitle')" />
        <div v-if="pipeline" class="pipeline-detail__meta">
          <v-chip size="small" :color="stateColor(pipelineState)" variant="tonal">{{ stateLabel(pipelineState) }}</v-chip>
          <span>{{ t('training_core.pipelines.versionValue', { value: pipeline.version }) }}</span>
          <span>{{ t('training_core.pipelines.updatedValue', { value: formatDateTime(pipeline.updated_at) }) }}</span>
        </div>
      </div>
      <v-btn icon="mdi-close" variant="text" size="small" :aria-label="t('training_core.common.actions.close')" :title="t('training_core.common.actions.close')" @click="emit('close')" />
    </div>

    <div class="sm-detail-panel__body">
    <v-alert v-if="error" type="error" variant="tonal" class="mb-3">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ error }}</span>
        <v-btn variant="text" color="error" :loading="loading" @click="emit('retry')">{{ t('training_core.pipelines.retry', '重试') }}</v-btn>
      </div>
    </v-alert>

    <div v-if="loading" class="pipeline-detail__loading" role="status">
      <v-progress-circular indeterminate color="primary" size="28" />
      <span>{{ t('training_core.common.loading', '加载中') }}</span>
    </div>

    <template v-else-if="pipeline">
      <p v-if="pipeline.description" class="pipeline-detail__description">{{ pipeline.description }}</p>

      <div class="pipeline-detail__summary-grid">
        <div class="pipeline-detail__summary-card">
          <span>{{ t('training_core.pipelines.version', '版本') }}</span>
          <strong>v{{ pipeline.version }}</strong>
        </div>
        <div class="pipeline-detail__summary-card">
          <span>{{ t('training_core.pipelines.steps', '步骤') }}</span>
          <strong>{{ pipeline.steps.length }}</strong>
        </div>
        <div class="pipeline-detail__summary-card">
          <span>{{ t('training_core.pipelines.triggerMode', '触发方式') }}</span>
          <strong>{{ triggerLabel(pipeline.trigger_mode) }}</strong>
        </div>
        <div class="pipeline-detail__summary-card">
          <span>{{ t('training_core.pipelines.owner', '负责人') }}</span>
          <strong>{{ pipeline.owner_name || t('training_core.pipelines.none', '—') }}</strong>
        </div>
      </div>

      <section class="pipeline-detail__section">
        <div class="pipeline-detail__section-heading">
          <div>
            <h3>{{ t('training_core.pipelines.flowTitle', '流程拓扑') }}</h3>
            <span>{{ t('training_core.pipelines.flowHint', { steps: pipeline.steps.length, edges: pipeline.edges.length }) }}</span>
          </div>
        </div>
        <div v-if="pipeline.steps.length" class="pipeline-detail__flow" role="list">
          <template v-for="(step, index) in pipeline.steps" :key="step.step_id">
            <article class="pipeline-detail__step" role="listitem">
              <div class="pipeline-detail__step-icon"><v-icon icon="mdi-source-branch" size="18" /></div>
              <strong>{{ step.name || step.step_key }}</strong>
              <span>{{ step.step_key }}</span>
              <small>{{ t('training_core.pipelines.retrySummary', { count: step.retry_limit }) }}</small>
            </article>
            <v-icon v-if="index < pipeline.steps.length - 1" class="pipeline-detail__flow-arrow" icon="mdi-arrow-right" size="18" aria-hidden="true" />
          </template>
        </div>
        <div v-else class="pipeline-detail__empty">{{ t('training_core.pipelines.noSteps', '暂无步骤') }}</div>
      </section>

      <section class="pipeline-detail__section">
        <div class="pipeline-detail__section-heading">
          <div>
            <h3>{{ t('training_core.pipelines.inputTitle', '输入配置') }}</h3>
          </div>
        </div>
        <dl class="pipeline-detail__facts">
          <div v-for="row in inputRows" :key="row.label">
            <dt><v-icon :icon="row.icon" size="18" />{{ row.label }}</dt>
            <dd>{{ row.value }}</dd>
          </div>
        </dl>
      </section>

      <section class="pipeline-detail__section">
        <div class="pipeline-detail__section-heading">
          <div>
            <h3>{{ t('training_core.pipelines.recentRuns', '最近运行') }}</h3>
            <span v-if="!runsLoading && !runsError">{{ t('training_core.pipelines.recentRunsHint', { count: runs.length }) }}</span>
          </div>
        </div>
        <v-alert v-if="runsError" type="error" variant="tonal" density="compact">
          <div class="d-flex align-center justify-space-between ga-2 flex-wrap">
            <span>{{ runsError }}</span>
            <v-btn variant="text" color="error" :loading="runsLoading" @click="emit('retry-runs')">{{ t('training_core.pipelines.retry', '重试') }}</v-btn>
          </div>
        </v-alert>
        <div v-else-if="runsLoading" class="pipeline-detail__runs-loading"><v-progress-circular indeterminate size="18" color="primary" /></div>
        <div v-else-if="runs.length" class="pipeline-detail__runs-table">
          <div class="pipeline-detail__run-row pipeline-detail__run-row--heading">
            <span>{{ t('training_core.pipelines.runNumber', '运行') }}</span>
            <span>{{ t('training_core.pipelines.state', '状态') }}</span>
            <span>{{ t('training_core.pipelines.startedAt', '开始时间') }}</span>
            <span>{{ t('training_core.pipelines.duration', '耗时') }}</span>
          </div>
          <div v-for="(run, index) in runs" :key="run.run_id" class="pipeline-detail__run-row">
            <span>{{ t('training_core.pipelines.runNumberValue', { value: runs.length - index }) }}</span>
            <span class="pipeline-detail__run-state"><v-icon :icon="runIcon(run.state)" size="16" :color="runColor(run.state)" />{{ runStateLabel(run.state) }}</span>
            <span>{{ formatDateTime(run.started_at || run.created_at) }}</span>
            <span>{{ durationLabel(run) }}</span>
          </div>
        </div>
        <div v-else class="pipeline-detail__empty">{{ t('training_core.pipelines.noRuns', '暂无运行记录') }}</div>
      </section>

      <div class="pipeline-detail__actions">
        <v-btn v-if="canWrite" variant="outlined" prepend-icon="mdi-pencil-outline" :disabled="actionBusy" @click="emit('edit')">{{ t('training_core.pipelines.edit', '编辑') }}</v-btn>
        <v-btn v-if="canRun" variant="outlined" color="primary" prepend-icon="mdi-play-outline" :loading="actionBusy" :disabled="!pipeline.ready_to_run" @click="emit('run')">{{ t('training_core.pipelines.run', '运行') }}</v-btn>
        <span v-if="!pipeline.ready_to_run" class="pipeline-detail__action-hint">{{ pipeline.is_valid ? t('training_core.pipelines.pendingConfigHint', '请先补齐每个步骤的环境、代码、入口和 GPU 请求') : pipeline.validation_error || t('training_core.pipelines.invalidHint', '流水线未通过 DAG 校验，暂不能运行') }}</span>
      </div>
    </template>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatDateTime } from '../composables/useFormatting.ts'
import type { PipelineDetail, PipelineRunState, PipelineRunSummary } from '../types/pipeline.ts'

const props = withDefaults(defineProps<{
  pipeline: PipelineDetail | null
  pipelineName?: string
  mobile?: boolean
  runs: PipelineRunSummary[]
  loading: boolean
  runsLoading: boolean
  error: string
  runsError: string
  actionBusy: boolean
  canWrite: boolean
  canRun: boolean
  projectId: string
}>(), { pipelineName: '', mobile: false })

const emit = defineEmits<{
  close: []
  retry: []
  'retry-runs': []
  edit: []
  run: []
}>()

const { t } = useTrainingI18n()

const pipelineState = computed(() => {
  if (props.pipeline?.latest_run_state === 'running') return 'running'
  if (!props.pipeline?.is_valid) return 'invalid'
  return props.pipeline.ready_to_run ? 'valid' : 'pending_config'
})

const inputRows = computed(() => {
  const specs = props.pipeline?.steps.map(step => step.job_spec_json) ?? []
  const datasetCount = specs.reduce((count, spec) => {
    const values = spec.dataset_version_ids
    return count + (Array.isArray(values) ? values.length : 0)
  }, 0)
  const environmentCount = specs.filter(spec => typeof spec.env_preset_version_id === 'string' && spec.env_preset_version_id).length
  const codeCount = specs.filter(spec => typeof spec.code_snapshot_id === 'string' && spec.code_snapshot_id).length
  const entrypoints = [...new Set(specs.map(spec => typeof spec.entrypoint === 'string' ? spec.entrypoint.trim() : '').filter(Boolean))]
  const rows = [
    { icon: 'mdi-database-outline', label: t('training_core.pipelines.datasetInput', '数据集版本'), value: datasetCount ? t('training_core.pipelines.referenceCount', { count: datasetCount }) : t('training_core.pipelines.none', '—') },
    { icon: 'mdi-cube-outline', label: t('training_core.pipelines.environmentInput', '训练环境'), value: environmentCount ? t('training_core.pipelines.referenceCount', { count: environmentCount }) : t('training_core.pipelines.none', '—') },
    { icon: 'mdi-source-branch', label: t('training_core.pipelines.codeInput', '代码镜像'), value: codeCount ? t('training_core.pipelines.referenceCount', { count: codeCount }) : t('training_core.pipelines.none', '—') },
    { icon: 'mdi-console-line', label: t('training_core.pipelines.entrypointInput', '启动入口'), value: entrypoints.length ? entrypoints.join(' · ') : t('training_core.pipelines.none', '—') },
  ]
  return rows
})

function stateColor(state: string | undefined): string {
  if (state === 'running') return 'info'
  if (state === 'valid' || state === 'completed') return 'success'
  if (state === 'failed' || state === 'cancelled' || state === 'invalid') return 'error'
  if (state === 'pending_config') return 'warning'
  return 'default'
}

function stateLabel(state: string | undefined): string {
  if (state === 'valid') return t('training_core.pipelines.valid', '有效')
  if (state === 'invalid') return t('training_core.pipelines.invalid', '无效')
  if (state === 'pending_config') return t('training_core.pipelines.pendingConfig', '待配置')
  return runStateLabel(state || '')
}

function triggerLabel(value: string): string {
  return value === 'manual' ? t('training_core.pipelines.manual', '手动') : t('training_core.pipelines.none', '—')
}

function runStateLabel(state: string): string {
  return t(`training_core.pipelines.states.${state}`, t('training_core.pipelines.states.unknown', '未知状态'))
}

function runColor(state: PipelineRunState): string { return stateColor(state) }
function runIcon(state: PipelineRunState): string {
  if (state === 'completed') return 'mdi-check-circle'
  if (state === 'failed' || state === 'cancelled') return 'mdi-close-circle'
  if (state === 'running') return 'mdi-progress-clock'
  return 'mdi-clock-outline'
}

function durationLabel(run: PipelineRunSummary): string {
  if (!run.started_at || !run.finished_at) return t('training_core.pipelines.none', '—')
  const seconds = Math.max(0, Math.round((new Date(run.finished_at).getTime() - new Date(run.started_at).getTime()) / 1000))
  if (!Number.isFinite(seconds)) return t('training_core.pipelines.none', '—')
  if (seconds < 60) return t('training_core.pipelines.seconds', { count: seconds })
  return t('training_core.pipelines.minutes', { count: Math.round(seconds / 60) })
}
</script>

<style scoped>
.pipeline-detail { min-width: 0; color: rgb(var(--v-theme-on-surface)); background: rgb(var(--v-theme-surface)); }
.pipeline-detail :deep(.v-btn) { text-transform: none !important; }
.pipeline-detail__header, .pipeline-detail__meta, .pipeline-detail__section-heading, .pipeline-detail__actions, .pipeline-detail__run-state { display: flex; align-items: center; }
.pipeline-detail__header { justify-content: space-between; gap: 12px; }
.pipeline-detail__title-wrap { min-width: 0; }
.pipeline-detail__eyebrow { display: block; margin-bottom: 4px; color: rgba(var(--v-theme-on-surface), .6); font-size: 12px; }
.pipeline-detail h2 { margin: 0; overflow-wrap: anywhere; font-size: 20px; line-height: 1.25; }
.pipeline-detail__meta { flex-wrap: wrap; gap: 7px 12px; margin-top: 8px; color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; }
.pipeline-detail__description { margin: 0 0 14px; color: rgba(var(--v-theme-on-surface), .76); overflow-wrap: anywhere; }
.pipeline-detail__summary-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px 24px; padding-bottom: 20px; border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.pipeline-detail__summary-card { min-width: 0; }
.pipeline-detail__summary-card span { display: block; margin-bottom: 5px; color: rgba(var(--v-theme-on-surface), .6); font-size: 12px; }
.pipeline-detail__summary-card strong { display: block; overflow-wrap: anywhere; font-size: 14px; }
.pipeline-detail__section { margin-top: 20px; }
.pipeline-detail__section + .pipeline-detail__section { padding-top: 20px; border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.pipeline-detail__section-heading { justify-content: space-between; gap: 10px; margin-bottom: 10px; }
.pipeline-detail__section-heading h3 { margin: 0; font-size: 15px; }
.pipeline-detail__section-heading span { display: block; margin-top: 3px; color: rgba(var(--v-theme-on-surface), .6); font-size: 11px; }
.pipeline-detail__flow { display: flex; align-items: center; gap: 6px; overflow-x: auto; padding: 2px 1px 5px; }
.pipeline-detail__step { flex: 0 0 126px; min-width: 0; padding: 9px; border: 1px solid rgba(var(--v-theme-primary), .32); border-radius: 8px; background: rgba(var(--v-theme-primary), .035); }
.pipeline-detail__step-icon { display: flex; width: 28px; height: 28px; align-items: center; justify-content: center; margin-bottom: 7px; border-radius: 7px; color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .1); }
.pipeline-detail__step strong, .pipeline-detail__step span, .pipeline-detail__step small { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pipeline-detail__step strong { font-size: 13px; }
.pipeline-detail__step span { margin-top: 3px; color: rgba(var(--v-theme-on-surface), .64); font-size: 11px; }
.pipeline-detail__step small { margin-top: 7px; color: rgba(var(--v-theme-on-surface), .62); font-size: 11px; }
.pipeline-detail__flow-arrow { flex: 0 0 auto; color: rgba(var(--v-theme-on-surface), .45); }
.pipeline-detail__facts { margin: 0; }
.pipeline-detail__facts > div { display: grid; grid-template-columns: minmax(130px, .65fr) minmax(0, 1.35fr); gap: 12px; padding: 10px 0; border-bottom: 1px solid rgba(var(--v-border-color), .12); }
.pipeline-detail__facts > div:last-child { border-bottom: 0; }
.pipeline-detail__facts dt, .pipeline-detail__facts dd { min-width: 0; margin: 0; overflow-wrap: anywhere; }
.pipeline-detail__facts dt { display: flex; align-items: center; gap: 7px; color: rgba(var(--v-theme-on-surface), .72); font-size: 12px; }
.pipeline-detail__facts dd { color: rgb(var(--v-theme-on-surface)); font-size: 12px; }
.pipeline-detail__runs-table { min-width: 0; }
.pipeline-detail__run-row { display: grid; grid-template-columns: 54px 1fr minmax(120px, 1.25fr) 64px; gap: 8px; align-items: center; min-width: 0; padding: 8px 10px; border-bottom: 1px solid rgba(var(--v-border-color), .12); font-size: 12px; }
.pipeline-detail__run-row:last-child { border-bottom: 0; }
.pipeline-detail__run-row > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pipeline-detail__run-row--heading { color: rgba(var(--v-theme-on-surface), .58); background: rgba(var(--v-theme-on-surface), .035); font-size: 11px; }
.pipeline-detail__run-state { gap: 4px; }
.pipeline-detail__empty, .pipeline-detail__loading, .pipeline-detail__runs-loading { display: flex; min-height: 74px; align-items: center; justify-content: center; gap: 8px; color: rgba(var(--v-theme-on-surface), .6); font-size: 12px; text-align: center; }
.pipeline-detail__actions { flex-wrap: wrap; gap: 8px; margin-top: 20px; padding-top: 20px; border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); }
.pipeline-detail__action-hint { flex: 1 1 180px; color: rgba(var(--v-theme-on-surface), .6); font-size: 11px; }

@media (max-width: 599px) {
  .pipeline-detail__facts > div { grid-template-columns: minmax(106px, .8fr) minmax(0, 1.2fr); }
  .pipeline-detail__run-row { grid-template-columns: 42px 1fr minmax(105px, 1.2fr) 50px; padding-inline: 7px; font-size: 11px; }
  .pipeline-detail__actions .v-btn { flex: 1 1 140px; }
}
</style>
