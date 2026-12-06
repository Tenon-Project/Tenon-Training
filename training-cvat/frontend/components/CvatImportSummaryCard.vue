<script setup lang="ts">
import type { CvatConnectionSummary, CvatImportReviewSummary, CvatResourceSummary, CvatTemplateSummary } from '../cvatImportTypes.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

const props = defineProps<{
  summary: CvatImportReviewSummary
  connection: CvatConnectionSummary | null
  resource: CvatResourceSummary | null
  template: CvatTemplateSummary | null
  connectionValidated: boolean
  resourceSelected: boolean
  templateSelected: boolean
  healthVersion?: string
  datasetName?: string
  version?: string
}>()

const { t } = useCvatI18n()

const checks = [
  { key: 'connection', label: 'training_cvat.wizard.summary.checks.connection' },
  { key: 'resource', label: 'training_cvat.wizard.summary.checks.resource' },
  { key: 'template', label: 'training_cvat.wizard.summary.checks.template' },
] as const

function checkPassed(key: (typeof checks)[number]['key']): boolean {
  if (key === 'connection') return props.connectionValidated
  if (key === 'resource') return props.resourceSelected
  return props.templateSelected
}
</script>

<template>
  <v-card variant="outlined" class="cvat-import-summary-card" data-testid="cvat-import-summary-card">
    <v-card-item>
      <v-card-title class="text-subtitle-1">{{ t('training_cvat.wizard.summary.title', '导入摘要') }}</v-card-title>
    </v-card-item>

    <v-card-text>
      <dl class="cvat-import-summary-card__list">
        <div>
          <dt>{{ t('training_cvat.wizard.summary.fields.connection', 'CVAT 连接') }}</dt>
          <dd>{{ props.summary.connection }}</dd>
        </div>
        <div>
          <dt>{{ t('training_cvat.wizard.summary.fields.source', '数据来源') }}</dt>
          <dd>{{ props.summary.resourceKind }} · {{ props.summary.resource }}</dd>
        </div>
        <div>
          <dt>{{ t('training_cvat.wizard.summary.fields.template', '训练模板') }}</dt>
          <dd>{{ props.summary.template }}</dd>
        </div>
        <div>
          <dt>{{ t('training_cvat.wizard.summary.fields.target', '目标数据集') }}</dt>
          <dd>{{ props.datasetName || t('training_cvat.common.notSelected', '未选择') }}<span v-if="props.version"> · {{ props.version }}</span></dd>
        </div>
      </dl>

      <v-divider class="my-4" />

      <div class="text-caption text-medium-emphasis mb-2">
        {{ t('training_cvat.wizard.summary.checkTitle', '提交前检查') }}
      </div>
      <ul class="cvat-import-summary-card__checks">
        <li v-for="check in checks" :key="check.key">
          <v-icon :icon="checkPassed(check.key) ? 'mdi-check-circle' : 'mdi-circle-outline'" :color="checkPassed(check.key) ? 'success' : 'secondary'" size="18" />
          <span>{{ t(check.label, check.key) }}</span>
        </li>
      </ul>

      <v-chip v-if="props.connectionValidated && props.healthVersion" class="mt-4" size="small" variant="tonal" color="success">
        {{ t('training_cvat.wizard.summary.connectionVersion', 'CVAT {version} 已验证', { version: props.healthVersion }) }}
      </v-chip>
    </v-card-text>
  </v-card>
</template>

<style scoped>
.cvat-import-summary-card {
  background: rgb(var(--v-theme-surface));
}

.cvat-import-summary-card__list {
  display: grid;
  gap: 14px;
  margin: 0;
}

.cvat-import-summary-card__list > div {
  display: grid;
  gap: 3px;
  min-width: 0;
}

.cvat-import-summary-card dt {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.75rem;
}

.cvat-import-summary-card dd {
  margin: 0;
  overflow-wrap: anywhere;
  font-weight: 500;
}

.cvat-import-summary-card__checks {
  display: grid;
  gap: 10px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.cvat-import-summary-card__checks li {
  display: flex;
  align-items: center;
  gap: 8px;
}
</style>
