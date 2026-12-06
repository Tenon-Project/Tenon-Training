<script setup lang="ts">
import { useCvatI18n } from '../composables/useCvatI18n.ts'

interface ProgressItem {
  title: string
  description: string
  summary: string
}

const props = defineProps<{
  currentStep: number
  items: ProgressItem[]
}>()
const { t } = useCvatI18n()
</script>

<template>
  <aside class="cvat-progress-panel cvat-progress-panel--horizontal" data-testid="cvat-import-progress" aria-labelledby="cvat-progress-title">
    <header class="cvat-progress-header mb-3">
      <v-icon icon="mdi-map-marker-path" color="primary" />
      <div id="cvat-progress-title" class="text-h6">{{ t('training_cvat.progress.title', '导入进度') }}</div>
    </header>
    <p class="cvat-progress-step-summary" aria-live="polite">
      {{ t('training_cvat.progress.stepSummary', '第 {currentStep} 步，共 {total} 步', { currentStep: props.currentStep, total: props.items.length }) }}
    </p>
    <ol class="cvat-progress-list" :aria-label="t('training_cvat.progress.stepsAria', 'CVAT 数据集导入步骤')">
      <li
        v-for="(item, index) in props.items"
        :key="item.title"
        class="cvat-progress-item"
        :class="{
          'cvat-progress-item--active': props.currentStep === index + 1,
          'cvat-progress-item--complete': props.currentStep > index + 1,
        }"
        :aria-current="props.currentStep === index + 1 ? 'step' : undefined"
      >
        <div class="cvat-progress-marker" aria-hidden="true">
          <v-icon v-if="props.currentStep > index + 1" icon="mdi-check" size="16" />
          <span v-else>{{ index + 1 }}</span>
        </div>
        <div class="cvat-progress-copy">
          <div class="text-subtitle-2 font-weight-medium">{{ item.title }}</div>
          <div v-if="item.summary" class="text-body-2 cvat-progress-summary">{{ item.summary }}</div>
          <div v-else class="text-caption text-medium-emphasis">{{ item.description }}</div>
        </div>
      </li>
    </ol>
  </aside>
</template>

<style scoped>
.cvat-progress-panel {
  padding: 16px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
}

.cvat-progress-header {
  display: flex;
  align-items: center;
  gap: 8px;
}

.cvat-progress-subtitle {
  margin: 6px 0 16px;
}

.cvat-progress-list {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
  overflow-x: auto;
}

.cvat-progress-item {
  display: grid;
  grid-template-columns: 32px minmax(0, 1fr);
  gap: 10px;
  min-width: 0;
  min-height: 72px;
  padding: 10px 8px;
  border-radius: 12px;
}

.cvat-progress-item--active {
  background: rgba(var(--v-theme-primary), 0.08);
}

.cvat-progress-marker {
  display: grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 50%;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.875rem;
  font-weight: 600;
}

.cvat-progress-item--active .cvat-progress-marker,
.cvat-progress-item--complete .cvat-progress-marker {
  border-color: rgb(var(--v-theme-primary));
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
}

.cvat-progress-copy {
  min-width: 0;
}

.cvat-progress-summary {
  overflow: hidden;
  color: rgb(var(--v-theme-primary));
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 1279px) {
  .cvat-progress-list {
    grid-template-columns: repeat(4, minmax(150px, 1fr));
  }

  .cvat-progress-item {
    min-width: 170px;
  }
}

@media (max-width: 599px) {
  .cvat-progress-step-summary {
    margin: 0 0 12px;
    color: rgb(var(--v-theme-on-surface));
    font-size: .875rem;
    font-weight: 600;
  }

  .cvat-progress-list {
    position: relative;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 0;
    overflow: visible;
  }

  .cvat-progress-item {
    position: relative;
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: 26px auto;
    justify-items: center;
    min-width: 0;
    min-height: 68px;
    gap: 6px;
    padding: 6px 4px;
    text-align: center;
  }

  .cvat-progress-item--active {
    background: transparent;
  }

  .cvat-progress-item:not(:last-child)::after {
    position: absolute;
    top: 18px;
    left: calc(50% + 13px);
    width: calc(100% - 26px);
    height: 1px;
    content: '';
    background: rgb(var(--v-theme-outline-variant));
  }

  .cvat-progress-item--complete:not(:last-child)::after {
    background: rgb(var(--v-theme-primary));
  }

  .cvat-progress-marker {
    z-index: 1;
    width: 26px;
    height: 26px;
  }

  .cvat-progress-copy .text-subtitle-2 {
    overflow-wrap: anywhere;
    font-size: 0.75rem;
    line-height: 1.25;
  }

  .cvat-progress-item--active .cvat-progress-copy .text-subtitle-2 {
    color: rgb(var(--v-theme-primary));
  }

  .cvat-progress-summary,
  .cvat-progress-item .text-caption {
    display: none;
  }
}

@media (min-width: 600px) {
  .cvat-progress-step-summary {
    display: none;
  }
}
</style>
