<template>
  <div class="dataset-tags d-flex align-center ga-2 flex-wrap">
    <v-chip
      v-for="tag in tags"
      :key="tag.id || tag.name"
      size="small"
      color="secondary"
      variant="tonal"
      prepend-icon="mdi-tag"
    >{{ tag.name }}</v-chip>
    <span v-if="!tags.length" class="text-caption text-medium-emphasis">{{ t('training_core.datasetTags.empty', '暂无标签') }}</span>
  </div>
</template>

<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

interface DatasetTagItem {
  id?: string | number | null
  name: string
}

defineProps<{
  tags: DatasetTagItem[]
}>()

const { t } = useTrainingI18n()
</script>
