<template>
  <div class="job-result-table" role="region" :aria-label="label" tabindex="0">
    <v-table density="compact" class="job-result-table__surface sm-list-table sm-list-table--pinned-actions"><slot /></v-table>
  </div>
</template>

<script setup lang="ts">
defineProps<{ label: string }>()
</script>

<style scoped>
.job-result-table {
  min-width: 0;
  overflow-x: auto;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
}
.job-result-table:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}
.job-result-table :deep(.v-table.job-result-table__surface),
.job-result-table :deep(.v-table.job-result-table__surface > .v-table__wrapper) { overflow: visible; }
.job-result-table :deep(table) {
  width: 100%;
  min-width: 50rem;
  table-layout: fixed;
  border-collapse: collapse;
}
.job-result-table :deep(thead th) {
  white-space: nowrap;
  padding: 10px 16px !important;
  height: 40px !important;
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.7);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 28%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.16) !important;
}
.job-result-table :deep(tbody td) {
  padding: 11px 16px !important;
  font-size: 0.875rem;
  overflow-wrap: anywhere;
  vertical-align: middle;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.1) !important;
}
.job-result-table :deep(tbody tr:last-child td) {
  border-bottom: none !important;
}
.job-result-table :deep(tbody tr:hover td) {
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 14%, transparent);
}
.job-result-table :deep(.job-result-table__mono) {
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 0.8125rem;
  font-variant-numeric: tabular-nums;
}
.job-result-table :deep(.job-result-table__muted) {
  color: rgba(var(--v-theme-on-surface), 0.5);
}
.job-result-table :deep(.job-result-table__code) {
  display: inline-block;
  padding: 2px 6px;
  border-radius: 4px;
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 38%, transparent);
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 0.75rem;
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.86);
}
.job-result-table :deep(.job-result-table__actions) {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}
.job-result-table :deep(.job-result-table__actions > *) { flex: 0 0 auto; }
</style>
