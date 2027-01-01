<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

withDefaults(defineProps<{ canWrite: boolean; canDelete: boolean; busy: boolean; expanded?: boolean; showDetails?: boolean }>(), { showDetails: true })
const emit = defineEmits<{ details: []; delete: []; newVersion: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <div class="sm-row-actions" @click.stop>
    <v-btn v-if="showDetails !== false" icon="mdi-information-outline" size="small" variant="text" color="default" rounded="lg" :disabled="busy"
      :aria-label="expanded ? t('training_core.envPresetList.actions.collapseDetails', '收起详情') : t('training_core.envPresetList.actions.expandDetails', '展开详情')"
      :title="expanded ? t('training_core.envPresetList.actions.collapseDetails', '收起详情') : t('training_core.envPresetList.actions.expandDetails', '展开详情')"
      @click="emit('details')" />
    <v-btn v-if="canDelete" icon="mdi-delete-outline" size="small" variant="text" rounded="lg" class="training-danger-icon" :disabled="busy"
      :aria-label="t('training_core.envPresetList.actions.delete', '删除')" :title="t('training_core.envPresetList.actions.delete', '删除')" @click="emit('delete')" />
    <v-menu v-if="canWrite" location="bottom end">
      <template #activator="{ props: menuProps }">
        <v-btn v-bind="menuProps" icon="mdi-dots-vertical" size="small" variant="text" color="default" rounded="lg" :disabled="busy"
          :aria-label="t('training_core.envPresetList.actions.more', '更多预设操作')" :title="t('training_core.envPresetList.actions.more', '更多预设操作')" />
      </template>
      <v-list density="compact" role="menu">
        <v-list-item role="menuitem" prepend-icon="mdi-plus" :disabled="busy" :title="t('training_core.envPresetList.actions.newVersion', '新版本')" @click="emit('newVersion')" />
      </v-list>
    </v-menu>
  </div>
</template>
