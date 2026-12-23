<script setup lang="ts">
import { computed, ref, toRef } from 'vue'
import { useRouter } from 'vue-router'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useProjectActivityPage } from '../composables/useProjectActivityPage.ts'
import { parseProjectExperiment } from '../composables/projectActivityPages.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'

const props = defineProps<{ projectId: string; canCreate: boolean }>()
const emit = defineEmits<{ create: [] }>()
const router = useRouter()
const { t } = useTrainingI18n()
const { hasPermission } = useTrainingApi()
const permitted = computed(() => hasPermission('plugin.training-core.experiment.read') && hasPermission('plugin.training-core.job.submit'))
const open = ref(false)
const { items, page, total, pageSize, loading, readState, load, reset } = useProjectActivityPage({
  projectId: toRef(props, 'projectId'), permitted, parseItem: parseProjectExperiment,
  endpoint: (id, page, pageSize) => trainingEndpoints.projects.experiments(id, { page, pageSize }),
})
const pages = computed(() => Math.ceil((total.value || 0) / pageSize.value))

function toggle(value: boolean) {
  open.value = value
  if (value) void load(1)
  else reset()
}

function select(id: string) {
  if (!open.value || !permitted.value || loading.value || readState.value !== 'available' || !items.value.some(item => item.id === id)) return
  toggle(false)
  void router.push(`/plugins/training-core/experiments/${id}/jobs/submit`)
}
</script>

<template>
  <v-btn v-if="permitted" size="small" color="primary" variant="flat" prepend-icon="mdi-play-circle-outline" @click="toggle(true)">
    {{ t('training_core.experimentDetail.actions.submitJob', '提交训练任务') }}
  </v-btn>
  <v-dialog :model-value="open" max-width="520" aria-labelledby="job-experiment-title" @update:model-value="toggle">
    <v-card>
      <v-card-title id="job-experiment-title">{{ t('training_core.pipelines.runExperimentPlaceholder', '选择实验') }}</v-card-title>
      <v-card-text>
        <v-progress-linear v-if="loading" indeterminate />
        <p v-else-if="readState === 'forbidden'">{{ t('training_core.projectDetail.overview.latestExperiment.noPermission', '暂无实验读取权限') }}</p>
        <div v-else-if="readState === 'error'">
          {{ t('training_core.projectDetail.overview.latestExperiment.loadFailed', '暂时无法加载实验') }}
          <v-btn variant="text" @click="load()">{{ t('training_core.common.actions.retry', '重试') }}</v-btn>
        </div>
        <p v-else-if="!items.length">{{ t('training_core.projectDetail.overview.latestExperiment.empty', '暂无实验') }}</p>
        <v-list v-else>
          <v-list-item v-for="item in items" :key="item.id" :title="item.name" :subtitle="item.description || undefined"
            append-icon="mdi-chevron-right" @click="select(item.id)" />
        </v-list>
        <v-pagination v-if="pages > 1" :model-value="page" :length="pages" :disabled="loading" :total-visible="5" @update:model-value="load($event)" />
      </v-card-text>
      <v-card-actions>
        <v-btn v-if="canCreate && !loading && total === 0" @click="toggle(false); emit('create')">{{ t('training_core.projectDetail.experiments.actions.create', '新建实验') }}</v-btn>
        <v-spacer />
        <v-btn @click="toggle(false)">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>
