<script setup lang="ts">
import type { CvatImportReviewSummary } from '../cvatImportTypes.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

const props = defineProps<{
  summary: CvatImportReviewSummary
  canSubmit: boolean
  submitting: boolean
  nameReadonly?: boolean
}>()

const emit = defineEmits<{
  back: []
  submit: []
}>()

const datasetName = defineModel<string>('datasetName', { required: true })
const version = defineModel<string>('version', { required: true })
const { t } = useCvatI18n()
</script>

<template>
  <section class="cvat-step-panel" aria-labelledby="cvat-review-step-title">
    <header class="cvat-step-header text-wrap">
      <v-avatar color="primary" size="36" variant="tonal">4</v-avatar>
      <div>
        <div id="cvat-review-step-title" class="text-h6">{{ t('training_cvat.reviewStep.title', '确认数据集名称并开始导入') }}</div>
      </div>
    </header>

    <div class="cvat-step-body">
      <v-row>
        <v-col cols="12" md="8">
          <v-text-field
            v-model="datasetName"
            :readonly="nameReadonly"
            data-testid="cvat-dataset-name"
            :label="t('training_cvat.reviewStep.datasetName', '数据集名称')"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            maxlength="200"
          />
        </v-col>
        <v-col cols="12" md="4">
          <v-text-field
            v-model="version"
            data-testid="cvat-dataset-version"
            :label="t('training_cvat.reviewStep.version', '版本标识')"
            :placeholder="t('training_cvat.reviewStep.versionHint', '例如 v1、2026-07-13')"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            required
            maxlength="100"
          />
        </v-col>
      </v-row>

      <v-sheet class="cvat-review-summary pa-4 mt-4" rounded="lg">
        <h3 class="text-subtitle-1 mb-3">{{ t('training_cvat.reviewStep.summaryTitle', '导入内容确认') }}</h3>
        <dl class="cvat-review-list">
          <div><dt>{{ t('training_cvat.reviewStep.fields.connection', 'CVAT 连接') }}</dt><dd>{{ props.summary.connection }}</dd></div>
          <div><dt>{{ t('training_cvat.reviewStep.fields.source', '数据来源') }}</dt><dd>{{ props.summary.resourceKind }} · {{ props.summary.resource }}</dd></div>
          <div><dt>{{ t('training_cvat.reviewStep.fields.template', '训练模板') }}</dt><dd>{{ props.summary.template }}</dd></div>
          <div><dt>{{ t('training_cvat.reviewStep.fields.version', '创建版本') }}</dt><dd>{{ datasetName || t('training_cvat.common.notProvided', '未填写') }} / {{ version || t('training_cvat.common.notProvided', '未填写') }}</dd></div>
        </dl>
      </v-sheet>
    </div>

    <div class="cvat-step-divider" />
    <footer class="cvat-step-actions flex-wrap ga-2">
      <v-btn variant="text" prepend-icon="mdi-arrow-left" @click="emit('back')">{{ t('training_cvat.reviewStep.actions.back', '返回模板选择') }}</v-btn>
      <v-spacer />
      <v-btn
        data-testid="cvat-submit-import"
        color="primary"
        size="large"
        prepend-icon="mdi-database-import"
        :loading="props.submitting"
        :disabled="!props.canSubmit"
        @click="emit('submit')"
      >
        {{ t('training_cvat.reviewStep.actions.submit', '确认并开始导入') }}
      </v-btn>
    </footer>
  </section>
</template>

<style scoped>
.cvat-step-panel {
  overflow: visible;
  background: transparent;
}

.cvat-step-header {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 0 12px;
}

.cvat-step-body {
  padding: 0 0 16px;
}

.cvat-step-divider {
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}

.cvat-step-actions {
  display: flex;
  align-items: center;
  padding: 16px 0 0;
}

.cvat-review-list {
  display: grid;
  gap: 12px;
  margin: 0;
}

.cvat-review-summary {
  background: rgba(var(--v-theme-on-surface), 0.03);
}

.cvat-review-list > div {
  display: grid;
  grid-template-columns: minmax(88px, 0.3fr) minmax(0, 1fr);
  gap: 16px;
}

.cvat-review-list dt {
  color: rgb(var(--v-theme-on-surface-variant));
}

.cvat-review-list dd {
  min-width: 0;
  margin: 0;
  overflow-wrap: anywhere;
  font-weight: 500;
}

@media (max-width: 599px) {
  .cvat-review-list > div {
    grid-template-columns: 1fr;
    gap: 2px;
  }

  .cvat-step-actions {
    align-items: stretch;
  }

  .cvat-step-actions :deep(.v-spacer) {
    display: none;
  }

  .cvat-step-actions :deep(.v-btn),
  .cvat-step-actions .text-caption {
    width: 100%;
  }

  .cvat-step-actions .text-caption {
    margin-inline-end: 0 !important;
  }
}
</style>
