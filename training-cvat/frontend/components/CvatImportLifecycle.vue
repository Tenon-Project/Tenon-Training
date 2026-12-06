<script setup lang="ts">
import type { CvatImportRunSummary } from '../cvatImportTypes.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

const props = defineProps<{ run: CvatImportRunSummary }>()
const { t } = useCvatI18n()

const stages = [
  { status: 'queued', icon: 'mdi-clock-outline' },
  { status: 'exporting', icon: 'mdi-cloud-upload-outline' },
  { status: 'waiting_cvat', icon: 'mdi-progress-clock' },
  { status: 'importing', icon: 'mdi-database-arrow-down-outline' },
  { status: 'validating', icon: 'mdi-shield-check-outline' },
] as const

const terminalSuccess = () => props.run.status === 'completed'

function stateFor(index: number, status: string): 'done' | 'active' | 'pending' | 'failed' {
  if (terminalSuccess()) return 'done'
  if (status === 'failed' || status === 'cancelled') return 'pending'
  if (index < stages.findIndex(stage => stage.status === status)) return 'done'
  if (stages[index]?.status === status) return 'active'
  return 'pending'
}

function label(status: string): string {
  return t(`training_cvat.lifecycle.${status}.title`, status)
}

function description(status: string): string {
  return t(`training_cvat.lifecycle.${status}.description`, '')
}
</script>

<template>
  <section class="cvat-import-lifecycle" :aria-label="t('training_cvat.lifecycle.ariaLabel', '导入生命周期')">
    <ol class="cvat-import-lifecycle__list">
      <li v-for="(stage, index) in stages" :key="stage.status" class="cvat-import-lifecycle__item" :class="`cvat-import-lifecycle__item--${stateFor(index, props.run.status)}`">
        <div class="cvat-import-lifecycle__marker">
          <v-icon v-if="stateFor(index, props.run.status) === 'done'" icon="mdi-check" size="16" />
          <v-icon v-else :icon="stage.icon" size="17" />
        </div>
        <div class="cvat-import-lifecycle__copy">
          <strong>{{ label(stage.status) }}</strong>
          <span>{{ description(stage.status) }}</span>
        </div>
      </li>
    </ol>
    <v-alert v-if="props.run.status === 'failed' || props.run.status === 'cancelled'" type="warning" variant="tonal" density="compact" class="mt-4">
      {{ props.run.status === 'cancelled' ? t('training_cvat.lifecycle.cancelled', '导入已取消，后续步骤未执行。') : t('training_cvat.lifecycle.failed', '导入在后台处理过程中停止，具体原因见下方错误信息。') }}
    </v-alert>
  </section>
</template>

<style scoped>
.cvat-import-lifecycle__list {
  display: grid;
  gap: 0;
  margin: 0;
  padding: 0;
  list-style: none;
}

.cvat-import-lifecycle__item {
  position: relative;
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr);
  column-gap: 12px;
  min-width: 0;
  min-height: 64px;
  padding: 0 0 16px;
  text-align: start;
}

.cvat-import-lifecycle__item:not(:last-child)::after {
  position: absolute;
  top: 36px;
  bottom: 0;
  left: 17px;
  width: 2px;
  height: auto;
  background: rgba(var(--v-border-color), 0.26);
  content: '';
}

.cvat-import-lifecycle__marker {
  position: relative;
  z-index: 1;
  display: grid;
  place-items: center;
  width: 36px;
  height: 36px;
  margin: 0;
  border: 1px solid rgba(var(--v-border-color), 0.5);
  border-radius: 50%;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface-variant));
}

.cvat-import-lifecycle__item--done .cvat-import-lifecycle__marker,
.cvat-import-lifecycle__item--active .cvat-import-lifecycle__marker {
  border-color: rgb(var(--v-theme-primary));
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
}

.cvat-import-lifecycle__item--done:not(:last-child)::after {
  background: rgb(var(--v-theme-primary));
}

.cvat-import-lifecycle__copy {
  display: grid;
  gap: 3px;
  min-width: 0;
  padding: 5px 0 0;
}

.cvat-import-lifecycle__copy strong,
.cvat-import-lifecycle__copy span {
  overflow-wrap: anywhere;
}

.cvat-import-lifecycle__copy strong {
  font-size: 0.875rem;
}

.cvat-import-lifecycle__copy span {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.72rem;
}

</style>
