<script setup lang="ts">
import type { CvatImportRunSummary } from '../cvatImportTypes.ts'
import { cvatDateTimeLabel, cvatSourceLabel, cvatTemplateLabel } from '../composables/cvatImportPresentation.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

const props = withDefaults(defineProps<{
  run: CvatImportRunSummary
  compact?: boolean
}>(), { compact: false })

const { t } = useCvatI18n()

function valueOrDash(value?: string | null): string {
  return value && value.trim() ? value : t('training_cvat.common.notAvailable', '—')
}
</script>

<template>
  <dl class="cvat-run-facts" :class="{ 'cvat-run-facts--compact': props.compact }">
    <div>
      <dt>{{ t('training_cvat.detail.fields.source', '数据来源') }}</dt>
      <dd>{{ cvatSourceLabel(props.run.source_kind, props.run.source_name_snapshot, t) }}</dd>
    </div>
    <div>
      <dt>{{ t('training_cvat.detail.fields.template', '训练模板') }}</dt>
      <dd>{{ cvatTemplateLabel(props.run.template_id, t) }}</dd>
    </div>
    <div>
      <dt>{{ t('training_cvat.detail.fields.version', '目标版本') }}</dt>
      <dd>{{ valueOrDash(props.run.requested_version) }}</dd>
    </div>
    <div>
      <dt>{{ t('training_cvat.detail.fields.format', '导出格式') }}</dt>
      <dd>{{ valueOrDash(props.run.format_name_snapshot) }}</dd>
    </div>
    <div>
      <dt>{{ t('training_cvat.detail.fields.images', '内容范围') }}</dt>
      <dd>{{ props.run.include_images === false ? t('training_cvat.detail.values.annotationsOnly', '仅标注') : t('training_cvat.detail.values.imagesAndAnnotations', '图像与标注') }}</dd>
    </div>
    <div>
      <dt>{{ t('training_cvat.detail.fields.createdAt', '创建时间') }}</dt>
      <dd>{{ cvatDateTimeLabel(props.run.created_at || '', t) }}</dd>
    </div>
    <div v-if="props.run.updated_at">
      <dt>{{ t('training_cvat.detail.fields.updatedAt', '更新时间') }}</dt>
      <dd>{{ cvatDateTimeLabel(props.run.updated_at, t) }}</dd>
    </div>
    <div v-if="props.run.completed_at">
      <dt>{{ t('training_cvat.detail.fields.completedAt', '完成时间') }}</dt>
      <dd>{{ cvatDateTimeLabel(props.run.completed_at, t) }}</dd>
    </div>
  </dl>
</template>

<style scoped>
.cvat-run-facts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 18px;
  margin: 0;
}

.cvat-run-facts > div {
  min-width: 0;
}

.cvat-run-facts dt {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.75rem;
  margin-bottom: 3px;
}

.cvat-run-facts dd {
  margin: 0;
  overflow-wrap: anywhere;
  font-weight: 500;
}

.cvat-run-facts--compact {
  gap: 11px 14px;
}

@media (max-width: 599px) {
  .cvat-run-facts {
    grid-template-columns: 1fr;
  }
}
</style>
