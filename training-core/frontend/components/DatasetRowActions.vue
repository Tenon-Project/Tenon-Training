<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

defineProps<{ canWrite: boolean; canGovern: boolean; busy: boolean; pendingUpload?: boolean }>()
const emit = defineEmits<{ details: []; delete: []; browse: []; compare: []; governance: []; newVersion: []; copy: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <div class="sm-row-actions" @click.stop>
    <v-btn icon="mdi-information-outline" size="small" variant="text"
      :aria-label="t('training_core.datasetList.actions.viewDetail', '查看详情')"
      :title="t('training_core.datasetList.actions.viewDetail', '查看详情')" @click="emit('details')" />
    <v-btn v-if="canWrite" icon="mdi-delete-outline" size="small" variant="text" color="error" :disabled="busy"
      :aria-label="t('training_core.datasetList.actions.delete', '删除')"
      :title="t('training_core.datasetList.actions.delete', '删除')" @click="emit('delete')" />
    <v-menu location="bottom end">
      <template #activator="{ props: menuProps }">
        <v-btn v-bind="menuProps" icon="mdi-dots-vertical" size="small" variant="text"
          :aria-label="t('training_core.datasetList.actions.more', '更多操作')"
          :title="t('training_core.datasetList.actions.more', '更多操作')" />
      </template>
      <v-list density="compact" role="menu" min-width="210">
        <v-list-item role="menuitem" prepend-icon="mdi-folder-open-outline" :title="t('training_core.datasetList.actions.browseFiles', '浏览文件')" @click="emit('browse')" />
        <v-list-item role="menuitem" prepend-icon="mdi-compare" :title="t('training_core.datasetList.actions.compareVersions', '版本对比')" @click="emit('compare')" />
        <v-list-item v-if="canGovern" role="menuitem" prepend-icon="mdi-shield-search" :title="t('training_core.datasetList.actions.governance', '数据治理')" @click="emit('governance')" />
        <v-list-item v-if="canWrite" role="menuitem" prepend-icon="mdi-upload" :title="pendingUpload ? t('training_core.datasetList.actions.resumeUpload', '继续上传') : t('training_core.datasetList.actions.newVersion', '上传新版本')" @click="emit('newVersion')" />
        <v-list-item role="menuitem" prepend-icon="mdi-identifier" :title="t('training_core.datasetList.actions.copyVersionId', '复制最新版本 ID')" @click="emit('copy')" />
      </v-list>
    </v-menu>
  </div>
</template>
