<template>
  <section class="pipeline-validation-panel" :aria-label="t('training_core.pipelines.editor.validationAria')">
    <div class="pipeline-validation-panel__header">
      <div>
        <h2>{{ t('training_core.pipelines.editor.validationTitle') }}</h2>
      </div>
      <v-btn
        v-if="canValidate"
        size="small"
        variant="text"
        prepend-icon="mdi-refresh"
        :loading="loading"
        @click="emit('validate')"
      >{{ t('training_core.pipelines.editor.validateAgain') }}</v-btn>
    </div>

    <div class="pipeline-validation-panel__summary">
      <div class="pipeline-validation-panel__summary-card" :class="{ 'pipeline-validation-panel__summary-card--pending': pending, 'pipeline-validation-panel__summary-card--warning': !pending && warnings.length }">
        <v-icon :icon="pending ? 'mdi-timer-sand' : warnings.length ? 'mdi-alert-outline' : 'mdi-check-circle-outline'" :color="pending ? undefined : warnings.length ? 'warning' : 'success'" size="25" />
        <div>
          <strong>{{ pending ? t('training_core.common.empty') : warnings.length }}</strong>
          <span>{{ t('training_core.pipelines.editor.warningCount') }}</span>
        </div>
      </div>
      <div class="pipeline-validation-panel__summary-card" :class="{ 'pipeline-validation-panel__summary-card--pending': pending, 'pipeline-validation-panel__summary-card--error': !pending && errors.length }">
        <v-icon :icon="pending ? 'mdi-timer-sand' : errors.length ? 'mdi-close-circle-outline' : 'mdi-check-circle-outline'" :color="pending ? undefined : errors.length ? 'error' : 'success'" size="25" />
        <div>
          <strong>{{ pending ? t('training_core.common.empty') : errors.length }}</strong>
          <span>{{ t('training_core.pipelines.editor.errorCount') }}</span>
        </div>
      </div>
    </div>

    <div v-if="pending" class="pipeline-validation-panel__pending" role="status">
      <v-icon icon="mdi-timer-sand" size="18" aria-hidden="true" />
      <span>{{ loading ? t('training_core.pipelines.editor.validationInProgress') : t('training_core.pipelines.editor.notChecked') }}</span>
    </div>
    <div v-else-if="errors.length || warnings.length" class="pipeline-validation-panel__list">
      <div v-for="message in errors" :key="`error-${message}`" class="pipeline-validation-panel__item pipeline-validation-panel__item--error">
        <v-icon icon="mdi-close-circle" color="error" size="18" aria-hidden="true" />
        <span>{{ message }}</span>
      </div>
      <div v-for="message in warnings" :key="`warning-${message}`" class="pipeline-validation-panel__item pipeline-validation-panel__item--warning">
        <v-icon icon="mdi-alert" color="warning" size="18" aria-hidden="true" />
        <span>{{ message }}</span>
      </div>
    </div>
    <div v-else class="pipeline-validation-panel__success">
      <v-icon icon="mdi-check-circle" color="success" size="18" aria-hidden="true" />
      <span>{{ isValid ? t('training_core.pipelines.editor.noIssues') : t('training_core.pipelines.editor.notChecked') }}</span>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{
  errors: string[]
  warnings: string[]
  isValid: boolean
  loading: boolean
  canValidate: boolean
}>()

const emit = defineEmits<{ validate: [] }>()
const { t } = useTrainingI18n()
const pending = computed(() => props.loading || (!props.isValid && !props.errors.length && !props.warnings.length))
</script>

<style scoped>
.pipeline-validation-panel {
  display: grid;
  gap: 14px;
  padding: 18px;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-theme-on-surface), var(--sm-card-border-opacity));
  border-radius: 12px;
}

.pipeline-validation-panel__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.pipeline-validation-panel__header h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.95rem;
}

.pipeline-validation-panel__header p {
  margin: 4px 0 0;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.75rem;
}

.pipeline-validation-panel__summary {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.pipeline-validation-panel__summary-card {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 13px;
  background: rgba(var(--v-theme-success), 0.07);
  border: 1px solid rgba(var(--v-theme-success), 0.22);
  border-radius: 9px;
}

.pipeline-validation-panel__summary-card--warning {
  background: rgba(var(--v-theme-warning), 0.08);
  border-color: rgba(var(--v-theme-warning), 0.24);
}

.pipeline-validation-panel__summary-card--error {
  background: rgba(var(--v-theme-error), 0.08);
  border-color: rgba(var(--v-theme-error), 0.24);
}
.pipeline-validation-panel__summary-card--pending {
  background: rgba(var(--v-theme-on-surface), 0.04);
  border-color: rgba(var(--v-theme-on-surface), var(--sm-card-border-opacity));
}

.pipeline-validation-panel__summary-card div {
  display: grid;
  gap: 2px;
}

.pipeline-validation-panel__summary-card strong {
  color: rgb(var(--v-theme-on-surface));
  font-size: 1.05rem;
}

.pipeline-validation-panel__summary-card span {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.74rem;
}

.pipeline-validation-panel__list {
  display: grid;
  gap: 8px;
}

.pipeline-validation-panel__item,
.pipeline-validation-panel__success,
.pipeline-validation-panel__pending {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 10px 12px;
  color: rgb(var(--v-theme-on-surface));
  border-radius: 8px;
  font-size: 0.76rem;
  line-height: 1.45;
}

.pipeline-validation-panel__item--error {
  background: rgba(var(--v-theme-error), 0.07);
}

.pipeline-validation-panel__item--warning {
  background: rgba(var(--v-theme-warning), 0.08);
}

.pipeline-validation-panel__success {
  background: rgba(var(--v-theme-success), 0.07);
}
.pipeline-validation-panel__pending { background: rgba(var(--v-theme-on-surface), 0.04); }

@media (max-width: 600px) {
  .pipeline-validation-panel__header {
    flex-direction: column;
  }

  .pipeline-validation-panel__summary {
    grid-template-columns: 1fr;
  }
}
</style>
