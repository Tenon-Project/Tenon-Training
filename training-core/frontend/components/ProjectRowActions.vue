<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

defineProps<{ projectId: string; canManage: boolean; busy: boolean; deletionActive?: boolean }>()
const emit = defineEmits<{ open: []; delete: []; progress: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <div class="sm-row-actions project-row-actions" @click.stop>
    <v-btn icon="mdi-information-outline" size="small" variant="text" color="default" rounded="lg"
      :data-test="`training-project-open-${projectId}`"
      :aria-label="t('training_core.projects.actions.open', '查看详情')"
      :title="t('training_core.projects.actions.open', '查看详情')" @click="emit('open')" />
    <v-btn v-if="deletionActive" icon="mdi-progress-clock" size="small" variant="text" color="warning" rounded="lg"
      :data-test="`training-project-progress-${projectId}`"
      :aria-label="t('training_core.projectDelete.progress.view', '查看进度')"
      :title="t('training_core.projectDelete.progress.view', '查看进度')" @click="emit('progress')" />
    <v-btn v-else-if="canManage" icon="mdi-delete-outline" size="small" variant="text" rounded="lg" class="training-danger-icon" :disabled="busy"
      :data-test="`training-project-delete-${projectId}`"
      :aria-label="t('training_core.projects.actions.delete', '删除项目')"
      :title="t('training_core.projects.actions.delete', '删除项目')" @click="emit('delete')" />
  </div>
</template>

<style scoped>
.project-row-actions { flex-shrink: 0; }
</style>
