<template>
  <section class="pipeline-editor-canvas" :aria-label="t('training_core.pipelines.editor.canvasAria')">
    <header class="pipeline-editor-canvas__header">
      <div class="pipeline-editor-canvas__heading">
        <h2>{{ t('training_core.pipelines.editor.canvasTitle') }}</h2>
        <span class="text-caption text-medium-emphasis">
          {{ t('training_core.pipelines.flowHint', { steps: orderedSteps.length, edges: edges.length }) }}
        </span>
      </div>
      <div class="pipeline-editor-canvas__actions">
        <div class="pipeline-editor-canvas__toolbar" role="toolbar" :aria-label="t('training_core.pipelines.editor.canvasToolbarAria')">
          <v-btn
            icon="mdi-fit-to-screen-outline"
            size="small"
            variant="text"
            :aria-label="t('training_core.pipelines.editor.fitCanvas')"
            :title="t('training_core.pipelines.editor.fitCanvas')"
            @click="fitCanvas"
          />
        </div>
        <v-menu v-if="canWrite" location="bottom end">
          <template #activator="{ props: menuProps }">
            <v-btn v-bind="menuProps" icon="mdi-dots-vertical" size="small" variant="text"
              :aria-label="t('training_core.pipelines.actions.more')" :title="t('training_core.pipelines.actions.more')" />
          </template>
          <v-list density="compact" role="menu">
            <v-list-item role="menuitem" prepend-icon="mdi-vector-line" :title="t('training_core.pipelines.editor.addDependency')"
              :disabled="orderedSteps.length < 2" :aria-disabled="orderedSteps.length < 2" @click="emit('add-edge')" />
            <v-list-item role="menuitem" prepend-icon="mdi-delete-outline" :title="t('training_core.pipelines.removeStep')"
              :disabled="!selectedStepId" :aria-disabled="!selectedStepId" @click="emit('remove-selected')" />
          </v-list>
        </v-menu>
      </div>
    </header>

    <div ref="viewportRef" class="pipeline-editor-canvas__viewport">
      <div class="pipeline-editor-canvas__grid" aria-hidden="true" />

      <div class="pipeline-editor-canvas__content">
        <div v-if="orderedSteps.length" class="pipeline-editor-canvas__flow-shell">
          <div ref="flowRef" class="pipeline-editor-canvas__flow" :style="{ zoom: zoomLevel }">
            <template v-for="(step, index) in orderedSteps" :key="step.step_id">
              <button
                type="button"
                class="pipeline-editor-canvas__node"
                :data-step-id="step.step_id"
                :class="{
                  'pipeline-editor-canvas__node--selected': selectedStepId === step.step_id,
                  'pipeline-editor-canvas__node--warning': !isStepConfigured(step),
                }"
                :aria-label="t('training_core.pipelines.editor.selectNode', { name: step.name || step.step_key })"
                @click="emit('select', step.step_id)"
              >
                <span class="pipeline-editor-canvas__node-icon">
                  <v-icon :icon="stepIcon(step)" size="20" aria-hidden="true" />
                </span>
                <span class="pipeline-editor-canvas__node-copy">
                  <strong>{{ step.name || step.step_key }}</strong>
                  <small>{{ nodeSummary(step) }}</small>
                </span>
                <span class="pipeline-editor-canvas__node-status">
                  <v-icon
                    :icon="isStepConfigured(step) ? 'mdi-check-circle' : 'mdi-alert-circle-outline'"
                    :color="isStepConfigured(step) ? 'success' : 'warning'"
                    size="18"
                    aria-hidden="true"
                  />
                </span>
              </button>
              <span
                v-if="index < orderedSteps.length - 1"
                class="pipeline-editor-canvas__connector"
                :class="{ 'pipeline-editor-canvas__connector--unlinked': !hasDirectEdge(step.step_id, orderedSteps[index + 1].step_id) }"
                aria-hidden="true"
              >
                <span v-if="hasDirectEdge(step.step_id, orderedSteps[index + 1].step_id)" class="pipeline-editor-canvas__connector-line" />
                <v-icon
                  v-if="hasDirectEdge(step.step_id, orderedSteps[index + 1].step_id)"
                  class="pipeline-editor-canvas__arrow"
                  icon="mdi-arrow-right"
                  size="18"
                />
              </span>
            </template>
          </div>
        </div>

        <div v-else class="pipeline-editor-canvas__empty">
          <v-icon icon="mdi-graph-outline" size="42" />
          <strong>{{ t('training_core.pipelines.editor.emptyCanvasTitle') }}</strong>
          <span>{{ t('training_core.pipelines.editor.emptyCanvasHint') }}</span>
        </div>

        <div v-if="branchEdges.length" class="pipeline-editor-canvas__branches">
          <div v-for="edge in branchEdges" :key="edge.edge_id" class="pipeline-editor-canvas__branch">
            <v-icon icon="mdi-source-branch" size="18" color="secondary" aria-hidden="true" />
            <span>{{ stepLabel(edge.from_step_id) }} → {{ stepLabel(edge.to_step_id) }}</span>
          </div>
        </div>

        <div v-if="conditionals.length" class="pipeline-editor-canvas__conditions">
          <div v-for="conditional in conditionals" :key="conditional.conditional_id" class="pipeline-editor-canvas__condition">
            <v-icon icon="mdi-alert-circle-outline" size="18" color="error" aria-hidden="true" />
            <span>{{ stepLabel(conditional.from_step_id) }} → {{ stepLabel(conditional.to_step_id) }}</span>
            <small>{{ conditionalLabel(conditional.condition_type) }}</small>
          </div>
        </div>
      </div>

      <div class="pipeline-editor-canvas__zoom-controls" :aria-label="t('training_core.pipelines.editor.zoomControlsAria')">
        <v-btn
          icon="mdi-plus"
          size="small"
          variant="text"
          :aria-label="t('training_core.pipelines.editor.zoomIn')"
          :title="t('training_core.pipelines.editor.zoomIn')"
          :disabled="zoomLevel >= 1.2"
          @click="changeZoom(0.1)"
        />
        <span class="pipeline-editor-canvas__zoom-value" aria-live="polite">{{ Math.round(zoomLevel * 100) }}%</span>
        <v-btn
          icon="mdi-minus"
          size="small"
          variant="text"
          :aria-label="t('training_core.pipelines.editor.zoomOut')"
          :title="t('training_core.pipelines.editor.zoomOut')"
          :disabled="zoomLevel <= 0.8"
          @click="changeZoom(-0.1)"
        />
      </div>
    </div>

    <p class="pipeline-editor-canvas__hint text-caption text-medium-emphasis">
      {{ canWrite ? t('training_core.pipelines.editor.canvasHint') : t('training_core.pipelines.editor.readOnlyCanvasHint') }}
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { PipelineConditional, PipelineEdge, PipelineStep } from '../types/pipeline.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{
  steps: PipelineStep[]
  edges: PipelineEdge[]
  conditionals: PipelineConditional[]
  selectedStepId: string
  canWrite: boolean
}>()

const emit = defineEmits<{
  select: [stepId: string]
  'add-edge': []
  'remove-selected': []
}>()

const { t } = useTrainingI18n()
const viewportRef = ref<HTMLElement | null>(null)
const flowRef = ref<HTMLElement | null>(null)
const zoomLevel = ref(1)
const orderedSteps = computed(() => [...props.steps].sort((a, b) => a.order_index - b.order_index))
const directEdgeKeys = computed(() => new Set(props.edges.map(edge => `${edge.from_step_id}::${edge.to_step_id}`)))
const branchEdges = computed(() => props.edges.filter(edge => {
  const fromIndex = orderedSteps.value.findIndex(step => step.step_id === edge.from_step_id)
  const toIndex = orderedSteps.value.findIndex(step => step.step_id === edge.to_step_id)
  return toIndex !== fromIndex + 1
}))

function hasDirectEdge(fromStepId: string, toStepId: string): boolean {
  return directEdgeKeys.value.has(`${fromStepId}::${toStepId}`)
}

function isStepConfigured(step: PipelineStep): boolean {
  const jobSpec = step.job_spec_json
  const gpu = jobSpec.gpu_request
  return Boolean(
    typeof jobSpec.env_preset_version_id === 'string'
    && jobSpec.env_preset_version_id
    && typeof jobSpec.code_snapshot_id === 'string'
    && jobSpec.code_snapshot_id
    && typeof jobSpec.entrypoint === 'string'
    && jobSpec.entrypoint
    && gpu
    && typeof gpu === 'object'
    && 'vendor' in gpu
    && typeof gpu.vendor === 'string'
    && gpu.vendor,
  )
}

function stepIcon(step: PipelineStep): string {
  const key = `${step.step_key} ${step.name}`.toLocaleLowerCase()
  if (key.includes('评估') || key.includes('eval')) return 'mdi-chart-line'
  if (key.includes('数据') || key.includes('data')) return 'mdi-database-outline'
  return 'mdi-dumbbell'
}

function nodeSummary(step: PipelineStep): string {
  const jobSpec = step.job_spec_json
  if (typeof jobSpec.entrypoint === 'string' && jobSpec.entrypoint) return jobSpec.entrypoint
  return t('training_core.pipelines.editor.unconfiguredNode')
}

function stepLabel(stepId: string): string {
  const step = orderedSteps.value.find(item => item.step_id === stepId)
  return step?.name || step?.step_key || t('training_core.pipelines.unknownStep')
}

function conditionalLabel(type: PipelineConditional['condition_type']): string {
  const labels: Record<PipelineConditional['condition_type'], string> = {
    expr: t('training_core.pipelines.condExpr'),
    always: t('training_core.pipelines.condAlways'),
    on_success: t('training_core.pipelines.condOnSuccess'),
    on_failure: t('training_core.pipelines.condOnFailure'),
  }
  return labels[type]
}

function centerCanvas(): void {
  const viewport = viewportRef.value
  if (!viewport) return
  viewport.scrollLeft = Math.max(0, (viewport.scrollWidth - viewport.clientWidth) / 2)
  viewport.scrollTop = Math.max(0, (viewport.scrollHeight - viewport.clientHeight) / 2)
}

function isPhoneViewport(): boolean {
  return typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(max-width: 600px)').matches
}

function focusSelectedNode(): void {
  const viewport = viewportRef.value
  const flow = flowRef.value
  if (!viewport || !flow) return
  if (isPhoneViewport()) {
    viewport.scrollLeft = 0
    return
  }
  const selected = [...flow.querySelectorAll<HTMLElement>('[data-step-id]')]
    .find(node => node.dataset.stepId === props.selectedStepId)
  if (!selected) {
    centerCanvas()
    return
  }
  const viewportRect = viewport.getBoundingClientRect()
  const selectedRect = selected.getBoundingClientRect()
  const rightOverflow = selectedRect.right - viewportRect.right + 18
  const leftOverflow = viewportRect.left - selectedRect.left + 18
  if (rightOverflow > 0) viewport.scrollLeft = Math.min(viewport.scrollWidth - viewport.clientWidth, viewport.scrollLeft + rightOverflow)
  else if (leftOverflow > 0) viewport.scrollLeft = Math.max(0, viewport.scrollLeft - leftOverflow)
}

function fitCanvas(): void {
  zoomLevel.value = 1
  requestAnimationFrame(focusSelectedNode)
}

function changeZoom(delta: number): void {
  zoomLevel.value = Math.min(1.2, Math.max(0.8, Number((zoomLevel.value + delta).toFixed(1))))
  requestAnimationFrame(focusSelectedNode)
}

watch([() => orderedSteps.value.length, () => props.selectedStepId], () => {
  requestAnimationFrame(focusSelectedNode)
})
</script>

<style scoped>
.pipeline-editor-canvas {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 0;
  padding: 0;
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-theme-on-surface), var(--sm-card-border-opacity));
  border-radius: 12px;
}

.pipeline-editor-canvas__header,
.pipeline-editor-canvas__actions,
.pipeline-editor-canvas__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.pipeline-editor-canvas__header {
  min-width: 0;
  padding: 12px 14px;
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.1);
}

.pipeline-editor-canvas__heading {
  display: grid;
  min-width: 0;
  gap: 3px;
}

.pipeline-editor-canvas__heading h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.9rem;
  font-weight: 700;
}

.pipeline-editor-canvas__actions {
  flex-wrap: wrap;
  justify-content: flex-end;
}

.pipeline-editor-canvas__actions :deep(.v-btn),
.pipeline-editor-canvas__toolbar :deep(.v-btn),
.pipeline-editor-canvas__zoom-controls :deep(.v-btn) {
  text-transform: none;
}

.pipeline-editor-canvas__zoom-controls {
  padding: 3px;
  background: rgba(var(--v-theme-surface), 0.94);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: 9px;
  box-shadow: 0 3px 12px rgba(var(--v-theme-on-surface), 0.08);
}

.pipeline-editor-canvas__viewport {
  position: relative;
  height: min(520px, calc(100vh - 360px));
  min-height: 460px;
  overflow: auto;
  isolation: isolate;
  border: 0;
  border-radius: inherit;
  background-color: rgb(var(--v-theme-surface));
  background-image: radial-gradient(rgba(var(--v-theme-on-surface), 0.18) 1px, transparent 1px);
  background-size: 16px 16px;
}

.pipeline-editor-canvas__grid {
  position: absolute;
  inset: 0;
  z-index: 0;
  width: 100%;
  min-width: 100%;
  min-height: 100%;
  pointer-events: none;
  background-image: radial-gradient(rgba(var(--v-theme-on-surface), 0.18) 1px, transparent 1px);
  background-size: 16px 16px;
}

.pipeline-editor-canvas__content {
  position: relative;
  z-index: 1;
  display: flex;
  width: max-content;
  min-width: 100%;
  min-height: 100%;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
  padding: 40px 20px 48px;
}

.pipeline-editor-canvas__flow-shell {
  display: flex;
  width: max-content;
  min-width: 100%;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
}

.pipeline-editor-canvas__flow {
  display: flex;
  width: max-content;
  max-width: none;
  align-items: center;
  gap: 0;
  margin: 0 auto;
}

.pipeline-editor-canvas__node {
  display: grid;
  position: relative;
  grid-template-columns: 30px minmax(0, 1fr);
  gap: 7px;
  align-items: start;
  width: 112px;
  flex: 0 0 112px;
  min-height: 92px;
  min-width: 0;
  padding: 10px 9px 28px;
  color: rgb(var(--v-theme-on-surface));
  text-align: left;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-theme-primary), 0.45);
  border-radius: 10px;
  box-shadow: 0 3px 10px rgba(var(--v-theme-on-surface), 0.06);
  cursor: pointer;
  overflow: hidden;
}

.pipeline-editor-canvas__node:hover,
.pipeline-editor-canvas__node:focus-visible {
  border-color: rgb(var(--v-theme-primary));
  outline: none;
}

.pipeline-editor-canvas__node--selected {
  border: 2px solid rgb(var(--v-theme-primary));
  box-shadow: 0 0 0 3px rgba(var(--v-theme-primary), 0.14);
}

.pipeline-editor-canvas__node--warning {
  border-color: rgba(var(--v-theme-warning), 0.62);
}

.pipeline-editor-canvas__node--selected.pipeline-editor-canvas__node--warning {
  border-color: rgb(var(--v-theme-primary));
}

.pipeline-editor-canvas__node-icon {
  display: grid;
  width: 30px;
  height: 30px;
  place-items: center;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
  border-radius: 8px;
}

.pipeline-editor-canvas__node-copy {
  display: grid;
  min-width: 0;
  gap: 4px;
}

.pipeline-editor-canvas__node-copy strong,
.pipeline-editor-canvas__node-copy small {
  display: -webkit-box;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: normal;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.pipeline-editor-canvas__node-copy strong {
  font-size: 0.8rem;
  line-height: 1.25;
}

.pipeline-editor-canvas__node-copy small {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.7rem;
  line-height: 1.25;
}

.pipeline-editor-canvas__node-status {
  position: absolute;
  right: 7px;
  bottom: 6px;
  display: grid;
  line-height: 1;
}

.pipeline-editor-canvas__connector {
  display: inline-flex;
  box-sizing: border-box;
  width: 32px;
  height: 28px;
  flex: 0 0 32px;
  align-items: center;
  justify-content: center;
  gap: 0;
  color: rgb(var(--v-theme-primary));
}

.pipeline-editor-canvas__connector--unlinked {
  width: 18px;
  flex-basis: 18px;
}

.pipeline-editor-canvas__connector-line {
  width: 14px;
  flex: 0 0 14px;
  height: 1px;
  background: currentColor;
  opacity: 0.65;
}

.pipeline-editor-canvas__arrow {
  width: 18px;
  height: 18px;
  flex: 0 0 18px;
  margin: 0;
  color: rgb(var(--v-theme-primary));
}

.pipeline-editor-canvas__empty {
  display: grid;
  width: 100%;
  min-height: 260px;
  flex: 1 1 auto;
  place-content: center;
  justify-items: center;
  gap: 10px;
  padding: 30px;
  color: rgb(var(--v-theme-on-surface-variant));
  text-align: center;
}

.pipeline-editor-canvas__empty strong {
  color: rgb(var(--v-theme-on-surface));
}

.pipeline-editor-canvas__branches,
.pipeline-editor-canvas__conditions {
  display: flex;
  width: 100%;
  flex: 0 0 auto;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
  margin-top: 34px;
}

.pipeline-editor-canvas__conditions {
  margin-top: 8px;
}

.pipeline-editor-canvas__branch,
.pipeline-editor-canvas__condition {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: min(100%, 420px);
  padding: 7px 9px;
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-primary), 0.08);
  border: 1px solid rgba(var(--v-theme-primary), 0.2);
  border-radius: 7px;
  font-size: 0.72rem;
}

.pipeline-editor-canvas__condition {
  background: rgba(var(--v-theme-error), 0.07);
  border-color: rgba(var(--v-theme-error), 0.24);
}

.pipeline-editor-canvas__branch span,
.pipeline-editor-canvas__condition span {
  min-width: 0;
  overflow-wrap: anywhere;
  white-space: normal;
}

.pipeline-editor-canvas__condition small {
  color: rgb(var(--v-theme-on-surface-variant));
}

.pipeline-editor-canvas__zoom-controls {
  position: absolute;
  z-index: 4;
  right: 12px;
  bottom: 12px;
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

.pipeline-editor-canvas__zoom-value {
  min-width: 42px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.68rem;
  text-align: center;
}

.pipeline-editor-canvas__hint {
  margin: 0;
  padding: 0 14px 12px;
  line-height: 1.45;
}

@media (min-width: 1200px) {
  .pipeline-editor-canvas__node {
    width: 128px;
    flex-basis: 128px;
    min-height: 104px;
    grid-template-columns: minmax(0, 1fr);
    gap: 8px;
    padding: 12px 32px 12px 12px;
  }

  .pipeline-editor-canvas__node-icon {
    width: 26px;
    height: 26px;
  }

  .pipeline-editor-canvas__node-status {
    top: 10px;
    right: 10px;
    bottom: auto;
  }

  .pipeline-editor-canvas__connector {
    width: 28px;
    flex-basis: 28px;
  }

  .pipeline-editor-canvas__connector--unlinked {
    width: 16px;
    flex-basis: 16px;
  }

  .pipeline-editor-canvas__connector-line {
    width: 10px;
    flex-basis: 10px;
  }

  .pipeline-editor-canvas__viewport {
    height: min(640px, calc(100vh - 300px));
    min-height: 560px;
  }
}

@media (max-width: 1199px) and (min-width: 601px) {
  .pipeline-editor-canvas__viewport {
    height: min(760px, calc(100vh - 210px));
    min-height: 560px;
  }

  .pipeline-editor-canvas__content {
    width: 100%;
    min-width: 100%;
    padding: 40px 24px 48px;
  }

  .pipeline-editor-canvas__flow-shell {
    width: 100%;
    min-width: 100%;
    justify-content: center;
  }

  .pipeline-editor-canvas__flow {
    width: min(100%, 340px);
    flex-direction: column;
  }

  .pipeline-editor-canvas__node {
    width: 100%;
    flex-basis: auto;
  }

  .pipeline-editor-canvas__connector,
  .pipeline-editor-canvas__connector--unlinked {
    width: 24px;
    height: 38px;
    flex: 0 0 38px;
    flex-direction: column;
  }

  .pipeline-editor-canvas__connector-line {
    width: 1px;
    height: 16px;
  }

  .pipeline-editor-canvas__arrow {
    transform: rotate(90deg);
  }
}

@media (max-width: 600px) {
  .pipeline-editor-canvas__header {
    align-items: center;
    gap: 6px;
    padding: 10px;
  }

  .pipeline-editor-canvas__actions {
    flex-wrap: nowrap;
    justify-content: flex-end;
    gap: 3px;
  }

  .pipeline-editor-canvas__actions :deep(.v-btn) {
    min-width: 0;
    padding-inline: 6px;
  }

  .pipeline-editor-canvas__viewport {
    height: clamp(220px, 30svh, 280px);
    min-height: 0;
  }

  .pipeline-editor-canvas__content {
    width: max-content;
    min-width: max-content;
    align-items: flex-start;
    justify-content: flex-start;
    padding: 24px 18px 64px;
  }

  .pipeline-editor-canvas__empty {
    min-height: 160px;
  }

  .pipeline-editor-canvas__flow-shell {
    width: max-content;
    min-width: 0;
    justify-content: flex-start;
  }

  .pipeline-editor-canvas__flow {
    flex-direction: row;
    margin: 0;
  }

  .pipeline-editor-canvas__branches,
  .pipeline-editor-canvas__conditions {
    justify-content: flex-start;
    margin-top: 28px;
  }

  .pipeline-editor-canvas__node {
    width: 112px;
    flex-basis: 112px;
  }

  .pipeline-editor-canvas__connector {
    width: 28px;
    flex-basis: 28px;
    height: 28px;
    flex-direction: row;
  }

  .pipeline-editor-canvas__connector--unlinked {
    width: 18px;
    flex-basis: 18px;
  }

  .pipeline-editor-canvas__connector-line {
    width: 10px;
    flex-basis: 10px;
    height: 1px;
  }

  .pipeline-editor-canvas__arrow {
    transform: none;
  }

  .pipeline-editor-canvas__zoom-controls {
    right: 8px;
    bottom: 8px;
  }
}
</style>
