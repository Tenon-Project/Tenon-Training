<script setup lang="ts">
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

defineProps<{ canArchive: boolean; busy: boolean }>()
const emit = defineEmits<{ details: []; archive: [] }>()
const { t } = useTrainingI18n()
</script>

<template>
  <div class="sm-row-actions sm-row-actions--start" @click.stop>
    <v-btn icon="mdi-information-outline" size="small" variant="text" :disabled="busy"
      :aria-label="t('training_core.experimentDetail.jobs.actions.open', '查看详情')"
      :title="t('training_core.experimentDetail.jobs.actions.open', '查看详情')" @click="!busy && emit('details')" />
    <v-menu v-if="canArchive" location="bottom end">
      <template #activator="{ props: menuProps }">
        <v-btn v-bind="menuProps" icon="mdi-dots-vertical" size="small" variant="text" :disabled="busy"
          :aria-label="t('training_core.jobDetail.actions.more', '更多操作')" :title="t('training_core.jobDetail.actions.more', '更多操作')" />
      </template>
      <v-list density="compact" role="menu">
        <v-list-item role="menuitem" prepend-icon="mdi-archive-outline" :disabled="busy"
          :title="t('training_core.experimentDetail.jobs.actions.archive', '从列表移除')" @click="!busy && emit('archive')" />
      </v-list>
    </v-menu>
  </div>
</template>
