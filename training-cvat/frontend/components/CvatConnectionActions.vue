<script setup lang="ts">
import { useCvatI18n } from '../composables/useCvatI18n.ts'

defineProps<{
  name: string
  connectionId: string
  enabled: boolean
  canWrite: boolean
  canAdmin: boolean
  testing: boolean
  testBusy: boolean
  importHref: string
}>()
const emit = defineEmits<{ details: []; test: []; rotate: []; delete: [] }>()
const { t } = useCvatI18n()
</script>

<template>
  <div class="cvat-connection-actions sm-row-actions">
    <v-btn icon="mdi-information-outline" size="small" variant="text"
      :aria-label="t('training_cvat.connections.actions.details', '查看详情')"
      :title="t('training_cvat.connections.actions.details', '查看详情')" @click="emit('details')" />
    <v-btn v-if="canAdmin" icon="mdi-delete-outline" size="small" variant="text" color="error"
      :aria-label="t('training_cvat.connections.actions.deleteAria', '删除连接 {name}', { name })"
      :title="t('training_cvat.connections.actions.deleteAria', '删除连接 {name}', { name })" @click="emit('delete')" />
    <v-menu v-if="canWrite || canAdmin">
      <template #activator="{ props: menuProps }">
        <v-btn v-bind="menuProps" icon="mdi-dots-vertical" size="small" variant="text"
          :aria-label="t('training_cvat.connections.actions.more', '更多操作')"
          :title="t('training_cvat.connections.actions.more', '更多操作')" />
      </template>
      <v-list density="compact" role="menu">
        <v-list-item v-if="canWrite" role="menuitem" :prepend-icon="testing ? 'mdi-loading' : 'mdi-connection'"
          :disabled="!enabled || testBusy" @click="emit('test')">
          <v-list-item-title>{{ t('training_cvat.connections.actions.test', '测试连接') }}</v-list-item-title>
        </v-list-item>
        <v-list-item v-if="canWrite" role="menuitem" prepend-icon="mdi-database-import" :to="importHref"
          :data-testid="`cvat-start-import-${connectionId}`" :disabled="!enabled">
          <v-list-item-title>{{ t('training_cvat.connections.actions.importFromConnection', '从此连接导入数据') }}</v-list-item-title>
        </v-list-item>
        <v-list-item v-if="canAdmin" role="menuitem" prepend-icon="mdi-key-change" @click="emit('rotate')">
          <v-list-item-title>{{ t('training_cvat.connections.actions.rotateToken', '轮换 Token') }}</v-list-item-title>
        </v-list-item>
      </v-list>
    </v-menu>
  </div>
</template>
