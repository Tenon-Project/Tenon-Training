<template>
  <v-card variant="flat" class="node-detail-jobs">
    <v-card-text>
      <header class="node-detail-jobs__header">
        <div>
          <span class="text-subtitle-2">{{ t('training_core.nodeDetailJobs.title', '运行中的训练任务') }}</span>
          <span class="text-caption text-medium-emphasis ms-2">{{ t('training_core.nodeDetailJobs.count', '{count} 个', { count: jobs.length }) }}</span>
        </div>
        <v-btn variant="text" size="small" prepend-icon="mdi-refresh" @click="reload">{{ t('training_core.nodeDetailJobs.actions.refresh', '刷新') }}</v-btn>
      </header>

      <div v-if="loading" class="text-center py-6 text-body-2 text-medium-emphasis">{{ t('training_core.nodeDetailJobs.loading', '加载中...') }}</div>
      <div v-else-if="jobs.length === 0" class="node-detail-jobs__empty">
        <StateIllustration name="no-training-jobs" :width="126" />
        <p class="text-body-2 text-medium-emphasis mt-1 mb-0">{{ t('training_core.nodeDetailJobs.empty', '该节点上没有运行中的训练任务') }}</p>
      </div>
      <v-data-table
        v-else
        :items="jobs"
        :headers="headers"
        density="compact"
        item-value="id"
        @click:row="onJobRowClick"
      >
        <template #[`item.id`]="{ index }">
          <span class="text-caption">{{ t('training_core.nodeDetailJobs.labels.job', '训练任务 {number}', { number: index + 1 }) }}</span>
        </template>
        <template #[`item.state`]="{ item }"><JobStateBadge :state="item.state" /></template>
        <template #[`item.started_at`]="{ item }">{{ formatTime(item.started_at) }}</template>
      </v-data-table>
    </v-card-text>
  </v-card>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { ref, watch } from 'vue'
import JobStateBadge from '../components/JobStateBadge.vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

interface NodeDetailHostNode {
  uuid?: string | null
}

interface NodeJobListItem {
  id: string
  state: string
  submitted_by_user_id?: number | null
  started_at?: string | null
}

interface ListResponse<TItem> {
  list?: TItem[]
}

interface DataTableHeader {
  title: string
  key: string
}

const props = defineProps<{ node: NodeDetailHostNode | null }>()
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const emptyText = '-'
function onJobRowClick(_event: unknown, row: { item: NodeJobListItem }): void {
  goJobDetail(row.item)
}
const jobs = ref<NodeJobListItem[]>([])
const loading = ref(false)

const headers = [
  { title: t('training_core.nodeDetailJobs.headers.job', '训练任务'), key: 'id' },
  { title: t('training_core.nodeDetailJobs.headers.state', '状态'), key: 'state' },
  { title: t('training_core.nodeDetailJobs.headers.submittedBy', '提交人'), key: 'submitted_by_user_id' },
  { title: t('training_core.nodeDetailJobs.headers.startedAt', '开始时间'), key: 'started_at' },
] satisfies DataTableHeader[]

function formatTime(value: string | null | undefined): string {
  if (!value) return emptyText
  try {
    const date = new Date(value)
    if (isNaN(date.getTime())) return value
    return date.toLocaleString(undefined, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
  } catch { return String(value) }
}

async function reload(): Promise<void> {
  const uuid = props.node?.uuid
  if (!uuid) { jobs.value = []; return }
  loading.value = true
  try {
    const resp = await apiCall<ListResponse<NodeJobListItem>>(
      c => c.get<ListResponse<NodeJobListItem>>(trainingEndpoints.jobs.list({ node_uuid: uuid, active: true })),
      { silent: true },
    )
    jobs.value = resp?.list ?? []
  } catch { jobs.value = [] }
  finally { loading.value = false }
}

function goJobDetail(item: NodeJobListItem): void {
  if (item.id) {
    window.location.href = `/plugins/training-core/jobs/${item.id}`
  }
}

watch(() => props.node?.uuid, () => { void reload() }, { immediate: true })
</script>

<style scoped>
.node-detail-jobs__header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

.node-detail-jobs__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 32px 20px;
  text-align: center;
}

code {
  background: rgba(var(--v-theme-surface-variant), 0.4);
  padding: 2px 6px;
  border-radius: 4px;
  font-family: 'JetBrains Mono', 'Menlo', monospace;
}
</style>
