<template>
  <section class="project-panel-placeholder" :role="error ? 'alert' : 'status'" :aria-busy="!error" aria-live="polite">
    <template v-if="error">
      <p>{{ t('training_core.projectDetail.messages.loadFailed', '项目加载失败') }}</p>
      <v-btn variant="text" color="primary" @click="reload">{{ t('training_core.common.actions.retry', '重试') }}</v-btn>
    </template>
    <template v-else>
      <span>{{ t('training_core.common.loading', '加载中...') }}</span>
      <v-skeleton-loader type="list-item-two-line, list-item-two-line, list-item-two-line" />
    </template>
  </section>
</template>

<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

defineProps<{ error?: Error }>()
const { t } = useTrainingI18n()
function reload(): void { window.location.reload() }
</script>

<style scoped>
.project-panel-placeholder {
  min-height: 320px;
  padding: 24px;
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.65);
}
.project-panel-placeholder :deep(.v-skeleton-loader) { margin-top: 16px; }
</style>
