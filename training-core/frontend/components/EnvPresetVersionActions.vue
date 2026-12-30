<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
defineProps<{
  canWrite: boolean
  canDelete: boolean
  deleteHint?: string
  canBuild: boolean
  buildDisabled: boolean
  busy: boolean
  canViewLog: boolean
}>()
const emit = defineEmits<{ delete: []; copy: []; build: []; viewLog: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <div v-if="canWrite || canDelete || canViewLog" class="sm-row-actions" @click.stop>
    <v-btn v-if="canDelete" icon="mdi-delete-outline" size="small" variant="text" color="error" :disabled="busy"
      :aria-label="t('training_core.envPresetVersions.actions.delete', '删除版本')" :title="deleteHint || t('training_core.envPresetVersions.actions.delete', '删除版本')" @click="emit('delete')" />
    <v-menu v-if="canWrite || canViewLog" location="bottom end">
      <template #activator="{ props: menuProps }">
        <v-btn v-bind="menuProps" icon="mdi-dots-vertical" size="small" variant="text" :disabled="busy"
          :aria-label="t('training_core.envPresetVersions.actions.more', '更多版本操作')" :title="t('training_core.envPresetVersions.actions.more', '更多版本操作')" />
      </template>
      <v-list density="compact" role="menu">
        <v-list-item role="menuitem" prepend-icon="mdi-content-copy" :disabled="busy" :aria-disabled="busy" :title="t('training_core.envPresetVersions.actions.copy', '复制此版本')" data-test="env-preset-copy-version" @click="!busy && emit('copy')" />
        <v-list-item v-if="canBuild" role="menuitem" prepend-icon="mdi-package-variant-closed" :disabled="busy || buildDisabled" :aria-disabled="busy || buildDisabled"
          :title="t('training_core.envPresetVersions.actions.buildWheelhouse', '预热 PyPI 依赖')" @click="!busy && !buildDisabled && emit('build')" />
        <v-list-item v-if="canViewLog" role="menuitem" prepend-icon="mdi-console-line" :title="t('training_core.envPresetVersions.actions.viewBuildLog', '依赖预热日志')"
          data-test="env-preset-view-build-log" @click="emit('viewLog')" />
      </v-list>
    </v-menu>
  </div>
</template>
