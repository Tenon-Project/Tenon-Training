<template>
  <div class="training-job-lifecycle" :aria-label="label">
    <div v-for="(step, index) in steps" :key="step.state" class="training-job-lifecycle__segment" :aria-current="index === currentIndex ? 'step' : undefined">
      <div class="training-job-lifecycle__marker" :class="markerClass(index)">
        <v-icon :icon="markerIcon(index, step.icon)" size="15" />
      </div>
      <div class="training-job-lifecycle__label" :class="labelClass(index)">{{ step.label }}</div>
      <div v-if="step.detail" class="training-job-lifecycle__detail" :title="step.detail">{{ step.detail }}</div>
      <div v-if="index < steps.length - 1" class="training-job-lifecycle__line" :class="lineClass(index)" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'

interface LifecycleStep {
  state: string
  label: string
  icon: string
  detail?: string
  reached?: boolean
}

const props = defineProps<{
  state: string
  steps: LifecycleStep[]
  label: string
}>()

const stoppedStates = new Set(['cancelled', 'preempted'])
const terminalErrorStates = new Set(['failed'])
const warningStepIndex: Record<string, number> = {
  pending_approval: 0,
  pending_approval_unavailable: 0,
  blocked_no_runner: 1,
}
const stateOrder = ['queued', 'allocating', 'dispatching', 'running', 'completed']
const stateAlias: Record<string, string> = {
  scheduled: 'queued',
  scheduling: 'allocating',
  initializing: 'dispatching',
  finalizing: 'completed',
}

function resolveStoppedStepIndex(): number {
  const hasExplicitReached = props.steps.some(step => step.reached !== undefined)
  if (hasExplicitReached) {
    for (let i = props.steps.length - 1; i >= 0; i -= 1) {
      if (props.steps[i]?.reached) return i
    }
    return 0
  }
  return Math.max(0, props.steps.findIndex(step => step.state === 'running'))
}

const isFailed = computed(() => terminalErrorStates.has(props.state))
const isStopped = computed(() => stoppedStates.has(props.state))
const isWarning = computed(() => Object.prototype.hasOwnProperty.call(warningStepIndex, props.state) || isStopped.value)
const isCompleted = computed(() => props.state === 'completed')
// 终态语义：「完成」节点只表示任务是否成功结束，不表示流程是否走完。
// failed / cancelled 时该节点必须显示为未达成（叉 / 斜线），否则会出现
// 「运行✗ 完成✔」这种自相矛盾的生命周期条。
const isTerminalUnsuccessful = computed(() => isFailed.value || isStopped.value)

const currentIndex = computed(() => {
  if (isFailed.value || isStopped.value) {
    return resolveStoppedStepIndex()
  }
  if (Object.prototype.hasOwnProperty.call(warningStepIndex, props.state)) {
    return warningStepIndex[props.state]
  }
  const normalized = stateAlias[props.state] ?? props.state
  return Math.max(0, stateOrder.indexOf(normalized))
})

/** 最后一格是「完成」，在未成功终态下不应显示为已达成。 */
function isFinalStep(index: number): boolean {
  return index === props.steps.length - 1
}

function markerClass(index: number): string {
  if (isTerminalUnsuccessful.value && isFinalStep(index)) {
    return isFailed.value
      ? 'training-job-lifecycle__marker--error'
      : 'training-job-lifecycle__marker--stopped'
  }
  if (isFailed.value && index === currentIndex.value) return 'training-job-lifecycle__marker--error'
  if (isWarning.value && index === currentIndex.value) return 'training-job-lifecycle__marker--warning'
  if (isCompleted.value && index === currentIndex.value) {
    return 'training-job-lifecycle__marker--active training-job-lifecycle__marker--completed'
  }
  if (index < currentIndex.value) return 'training-job-lifecycle__marker--done'
  if (index === currentIndex.value) return 'training-job-lifecycle__marker--active'
  return 'training-job-lifecycle__marker--pending'
}

function labelClass(index: number): string {
  if (isTerminalUnsuccessful.value && isFinalStep(index)) {
    return isFailed.value
      ? 'training-job-lifecycle__label--error'
      : 'training-job-lifecycle__label--stopped'
  }
  if (isFailed.value && index === currentIndex.value) return 'training-job-lifecycle__label--error'
  if (isWarning.value && index === currentIndex.value) return 'training-job-lifecycle__label--warning'
  if (index === currentIndex.value) return 'training-job-lifecycle__label--active'
  if (index < currentIndex.value) return 'training-job-lifecycle__label--done'
  return ''
}

function lineClass(index: number): string {
  return index < currentIndex.value ? 'training-job-lifecycle__line--done' : ''
}

function markerIcon(index: number, fallback: string): string {
  if (isTerminalUnsuccessful.value && isFinalStep(index)) {
    return isFailed.value ? 'mdi-close' : 'mdi-cancel'
  }
  if (isFailed.value && index === currentIndex.value) return 'mdi-alert-circle-outline'
  if (isStopped.value && index === currentIndex.value) return 'mdi-stop-circle-outline'
  if (isWarning.value && index === currentIndex.value) return 'mdi-clock-alert-outline'
  if (isCompleted.value && index === currentIndex.value) return 'mdi-check'
  if (index < currentIndex.value) return 'mdi-check'
  return fallback
}
</script>

<style scoped>
.training-job-lifecycle {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  width: 100%;
  padding: 4px 4px 0;
}

.training-job-lifecycle__segment {
  position: relative;
  display: grid;
  justify-items: center;
  align-content: start;
  min-width: 0;
  gap: 7px;
}

.training-job-lifecycle__marker {
  position: relative;
  z-index: 1;
  display: grid;
  width: 30px;
  height: 30px;
  place-items: center;
  border: 1px solid rgba(var(--v-border-color), 0.28);
  border-radius: 50%;
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.45);
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-job-lifecycle__marker--done,
.training-job-lifecycle__marker--active {
  border-color: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-primary));
}

.training-job-lifecycle__marker--done {
  background: rgba(var(--v-theme-primary), 0.14);
}

.training-job-lifecycle__marker--active {
  background: rgba(var(--v-theme-primary), 0.16);
  box-shadow: 0 0 0 4px rgba(var(--v-theme-primary), 0.12);
}

.training-job-lifecycle__marker--completed {
  border-color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.16);
  color: rgb(var(--v-theme-success));
  box-shadow: 0 0 0 4px rgba(var(--v-theme-success), 0.12);
}

.training-job-lifecycle__marker--warning {
  border-color: rgb(var(--v-theme-warning));
  background: rgba(var(--v-theme-warning), 0.14);
  color: rgb(var(--v-theme-warning));
  box-shadow: 0 0 0 4px rgba(var(--v-theme-warning), 0.12);
}

.training-job-lifecycle__marker--error {
  border-color: rgb(var(--v-theme-error));
  background: rgba(var(--v-theme-error), 0.14);
  color: rgb(var(--v-theme-error));
  box-shadow: 0 0 0 4px rgba(var(--v-theme-error), 0.12);
}

.training-job-lifecycle__marker--stopped {
  border-color: rgba(var(--v-theme-on-surface), 0.45);
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.training-job-lifecycle__line {
  position: absolute;
  top: 14px;
  left: calc(50% + 19px);
  width: calc(100% - 38px);
  height: 2px;
  border-radius: 999px;
  background: rgba(var(--v-border-color), 0.22);
}

.training-job-lifecycle__line--done {
  background: rgba(var(--v-theme-primary), 0.72);
}

.training-job-lifecycle__label {
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-size: 12px;
  font-weight: 500;
  line-height: 1.3;
  text-align: center;
}

.training-job-lifecycle__label--done {
  color: rgba(var(--v-theme-on-surface), 0.8);
}

.training-job-lifecycle__label--active {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 600;
}

.training-job-lifecycle__label--warning {
  color: rgb(var(--v-theme-warning));
  font-weight: 600;
}

.training-job-lifecycle__label--error {
  color: rgb(var(--v-theme-error));
  font-weight: 600;
}

.training-job-lifecycle__label--stopped {
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-weight: 600;
}

.training-job-lifecycle__detail {
  max-width: 100%;
  color: rgba(var(--v-theme-on-surface), 0.52);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  line-height: 1.25;
  white-space: normal;
  overflow-wrap: anywhere;
  text-align: center;
}

@media (max-width: 600px) {
  .training-job-lifecycle {
    gap: 2px;
  }

  .training-job-lifecycle__marker {
    width: 26px;
    height: 26px;
  }

  .training-job-lifecycle__line {
    top: 12px;
    left: calc(50% + 16px);
    width: calc(100% - 32px);
  }

  .training-job-lifecycle__detail {
    font-size: 10px;
  }
}
</style>
