<script setup lang="ts">
import type { CvatTemplateSummary } from '../cvatImportTypes.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

const props = defineProps<{
  templates: CvatTemplateSummary[]
}>()

const emit = defineEmits<{
  back: []
  next: []
}>()

const templateId = defineModel<string>({ default: '' })
const { t } = useCvatI18n()
</script>

<template>
  <section class="cvat-step-panel" aria-labelledby="cvat-template-step-title">
    <header class="cvat-step-header text-wrap">
      <v-avatar color="primary" size="36" variant="tonal">3</v-avatar>
      <div>
        <div id="cvat-template-step-title" class="text-h6">{{ t('training_cvat.templateStep.title', '选择训练模板') }}</div>
      </div>
    </header>

    <div class="cvat-step-body">
      <v-radio-group v-model="templateId" class="mt-0">
        <v-sheet
          v-for="template in props.templates"
          :key="template.id"
          class="cvat-template-card pa-4 mb-3"
          :class="{ 'cvat-template-card--selected': templateId === template.id }"
          rounded="lg"
          border
        >
          <v-radio :value="template.id" color="primary">
            <template #label>
              <div class="text-subtitle-1 font-weight-medium">{{ template.display_name }}</div>
            </template>
          </v-radio>
          <div class="d-flex flex-wrap ga-2 ms-8 mt-2">
            <v-chip size="small" prepend-icon="mdi-image-multiple-outline" variant="tonal">
              {{ template.include_images ? t('training_cvat.templateStep.imagesAndAnnotations', '包含图像与标注') : t('training_cvat.templateStep.annotationsOnly', '仅导入标注') }}
            </v-chip>
            <v-chip
              v-if="template.environment_requirement"
              size="small"
              prepend-icon="mdi-package-variant-closed"
              variant="outlined"
            >
              {{ t('training_cvat.templateStep.environmentRequired', '需要 {requirement}', { requirement: template.environment_requirement }) }}
            </v-chip>
          </div>
        </v-sheet>
      </v-radio-group>
    </div>

    <div class="cvat-step-divider" />
    <footer class="cvat-step-actions">
      <v-btn variant="text" prepend-icon="mdi-arrow-left" @click="emit('back')">{{ t('training_cvat.templateStep.actions.back', '返回数据选择') }}</v-btn>
      <v-spacer />
      <v-btn color="primary" append-icon="mdi-arrow-right" :disabled="!templateId" @click="emit('next')">
        {{ t('training_cvat.templateStep.actions.next', '下一步：确认导入') }}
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

.cvat-template-card {
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.cvat-template-card--selected {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.06);
}

.cvat-template-card:not(.cvat-template-card--selected) {
  background: rgb(var(--v-theme-surface));
}

@media (max-width: 599px) {
  .cvat-step-actions {
    align-items: stretch;
  }

  .cvat-step-actions :deep(.v-spacer) {
    display: none;
  }

  .cvat-step-actions :deep(.v-btn) {
    width: 100%;
  }
}

@media (prefers-reduced-motion: reduce) {
  .cvat-template-card {
    transition: none;
  }
}
</style>
