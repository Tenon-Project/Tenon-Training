<template>
  <div class="dataset-tabular">
    <div class="dataset-tabular__bar">
      <div class="dataset-tabular__meta">
        <span class="dataset-tabular__badge">{{ preview.kind.toUpperCase() }}</span>
        <span>{{ t('training_core.datasetFileViewer.tabular.summary', '{rows} 行 · {cols} 列', { rows: preview.totalRows, cols: preview.headers.length }) }}</span>
      </div>
      <span v-if="preview.truncatedRows || preview.truncatedCols" class="dataset-tabular__note">
        {{ t('training_core.datasetFileViewer.tabular.truncated', '仅展示前 {rows} 行、前 {cols} 列样例', { rows: preview.rows.length, cols: preview.headers.length }) }}
      </span>
    </div>

    <div class="dataset-tabular__scroll">
      <table class="dataset-tabular__table">
        <thead>
          <tr>
            <th class="dataset-tabular__row-idx">#</th>
            <th v-for="(header, ci) in preview.headers" :key="ci">{{ header }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, ri) in preview.rows" :key="ri">
            <td class="dataset-tabular__row-idx">{{ ri + 1 }}</td>
            <td v-for="(cell, ci) in row" :key="ci" :title="cell">{{ cell || '—' }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import type { DatasetTabularPreview } from '../utils/datasetTabular.ts'

defineProps<{
  preview: DatasetTabularPreview
}>()

const { t } = useTrainingI18n()
</script>

<style scoped>
.dataset-tabular {
  min-width: 0;
}

.dataset-tabular__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 14px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: rgba(var(--v-theme-surface-variant), 0.18);
  font-size: 12px;
}

.dataset-tabular__meta {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: rgba(var(--v-theme-on-surface), 0.78);
}

.dataset-tabular__badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(var(--v-theme-success), 0.14);
  color: rgb(var(--v-theme-success));
  font-size: 11px;
  font-weight: 700;
}

.dataset-tabular__note {
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-tabular__scroll {
  max-height: 460px;
  overflow: auto;
}

.dataset-tabular__table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}

.dataset-tabular__table th,
.dataset-tabular__table td {
  padding: 7px 12px;
  text-align: left;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.1));
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.08));
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dataset-tabular__table th {
  position: sticky;
  top: 0;
  z-index: 1;
  font-weight: 600;
  background: rgb(var(--v-theme-surface));
  box-shadow: inset 0 -1px 0 rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
}

.dataset-tabular__row-idx {
  width: 44px;
  color: rgba(var(--v-theme-on-surface), 0.5);
  text-align: right !important;
  font-variant-numeric: tabular-nums;
}
</style>
