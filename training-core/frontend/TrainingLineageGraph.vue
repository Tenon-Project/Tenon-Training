<template>
  <v-container fluid class="training-lineage-graph pa-0">
    <div class="d-flex align-center ga-3 mb-4">
      <v-btn icon="mdi-arrow-left" variant="text" @click="goBack()" />
      <div>
        <h2 class="text-h6 mb-0">{{ t('training_core.datasetGovernance.lineage.title', '数据血缘') }}</h2>
        <div class="text-caption text-medium-emphasis">{{ t('training_core.datasetGovernance.lineage.projectContext', '当前项目范围') }}</div>
      </div>
      <v-spacer />
      <v-select
        v-model="lineageScope"
        :items="scopeOptions"
        item-title="title"
        item-value="value"
        :label="t('training_core.datasetGovernance.lineage.scope', '范围')"
        variant="outlined"
        density="compact"
        style="max-width: 180px"
        @update:model-value="loadGraph"
      />
      <div
        v-if="lineageScope !== 'project'"
        class="lineage-source-context text-caption text-medium-emphasis"
      >
        <v-chip v-if="sourceId" size="small" variant="tonal" color="primary">
          {{ t('training_core.datasetGovernance.lineage.sourceBound', '已从详情页选择 {source}', { source: sourceContextLabel }) }}
        </v-chip>
        <span v-else>{{ t('training_core.datasetGovernance.lineage.sourceRequired', '请从对应的数据集或模型详情页打开数据血缘') }}</span>
      </div>
      <v-select
        v-model="selectedDepth"
        :items="[1, 2, 3, 5]"
        :label="t('training_core.datasetGovernance.lineage.depth', '查询深度')"
        :disabled="lineageScope === 'project'"
        :title="lineageScope === 'project' ? t('training_core.datasetGovernance.lineage.depthProjectHint', '项目图展示全量血缘，查询深度仅对指定起始节点的范围生效') : undefined"
        variant="outlined"
        density="compact"
        style="max-width: 120px"
        @update:model-value="loadGraph"
      />
      <v-btn icon="mdi-refresh" variant="text" :loading="loading" @click="loadGraph" />
    </div>

    <v-skeleton-loader v-if="loading" type="card, table-row-divider@4" class="my-4" />
    <v-alert v-else-if="loadError" type="error" variant="tonal" class="mb-4" role="alert">
      <div class="d-flex flex-wrap align-center justify-space-between ga-3">
        <span>{{ loadError }}</span>
        <v-btn variant="text" size="small" :disabled="loading" @click="loadGraph">
          {{ t('training_core.datasetGovernance.lineage.actions.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>
    <div v-else-if="nodes.length === 0" class="sm-panel lineage-empty text-center pa-8">
      <StateIllustration name="no-data-lineage" />
      <p class="text-h6">{{ t('training_core.datasetGovernance.lineage.empty.title', '无血缘') }}</p>
      <p class="text-body-2 text-medium-emphasis">{{ t('training_core.datasetGovernance.lineage.empty.text', '血缘将在 Tracking 数据写入后自动物化') }}</p>
    </div>
    <template v-else>
      <v-card variant="outlined" class="mb-4">
        <v-card-title class="d-flex align-center">
          <v-icon class="me-2" icon="mdi-graph-outline" />
          {{ t('training_core.datasetGovernance.lineage.nodes', '节点') }} ({{ nodes.length }}) /
          {{ t('training_core.datasetGovernance.lineage.edges', '关系') }} ({{ edges.length }})
        </v-card-title>
        <v-divider />
        <v-card-text>
          <div class="lineage-graph">
            <div v-for="node in nodes" :key="`${node.type}:${node.id}`" class="lineage-node">
              <v-chip :color="nodeColor(node.type)" size="small" variant="outlined">
                <v-icon :icon="nodeIcon(node.type)" size="x-small" class="me-1" />
                {{ nodeLabel(node.type) }}
              </v-chip>
              <div class="text-caption text-medium-emphasis text-truncate" style="max-width: 200px">{{ nodeDisplayName(node.type, node.id) }}</div>
            </div>
          </div>
        </v-card-text>
      </v-card>

      <v-card variant="outlined">
        <v-card-title>
          <v-icon class="me-2" icon="mdi-connection" />
          {{ t('training_core.datasetGovernance.lineage.edges', '关系') }}
        </v-card-title>
        <v-divider />
        <v-data-table :headers="edgeHeaders" :items="edges" density="compact" items-per-page="50">
          <template #[`item.edge_type`]="{ value }">
            <v-chip size="small" variant="tonal">{{ edgeLabel(value) }}</v-chip>
          </template>
          <template #[`item.source_id`]="{ item }">
            {{ nodeDisplayName(item.source_type, item.source_id) }}
          </template>
          <template #[`item.target_id`]="{ item }">
            {{ nodeDisplayName(item.target_type, item.target_id) }}
          </template>
          <template #[`item.metadata_json`]="{ item }">
            <code class="text-caption">{{ metadataSummary(item.metadata_json) }}</code>
          </template>
          <template #[`item.created_at`]="{ item }">
            <span class="text-caption text-medium-emphasis">{{ formatDateTime(item.created_at) }}</span>
          </template>
        </v-data-table>
      </v-card>
    </template>
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { formatDateTime } from './composables/useFormatting.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'

type LineageScope = 'project' | 'dataset_version' | 'model_version'

interface LineageNode {
  type: string
  id: string
}

interface LineageEdge {
  id: string
  project_id: string
  source_type: string
  source_id: string
  target_type: string
  target_id: string
  edge_type: string
  metadata_json: Record<string, unknown>
  created_at: string
}

interface LineageGraph {
  nodes: LineageNode[]
  edges: LineageEdge[]
  depth: number
}

const route = useRoute()
const router = useRouter()
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const projectId = computed(() => trainingRouteParam(route, 'projectId'))
const { goBack } = useTrainingPageBack({
  fallback: () => projectId.value
    ? `/plugins/training-core/projects/${projectId.value}`
    : '/plugins/training-core/projects',
})
const lineageScope = ref<LineageScope>(String(route.query.scope || 'project') as LineageScope)
const sourceId = ref(String(route.query.sourceId || ''))
const selectedDepth = ref(3)

const nodes = ref<LineageNode[]>([])
const edges = ref<LineageEdge[]>([])
const loading = ref(false)
const loadError = ref('')

const scopeOptions = computed(() => [
  { title: t('training_core.datasetGovernance.lineage.projectScope', '项目图'), value: 'project' },
  { title: t('training_core.datasetGovernance.lineage.datasetVersionScope', '数据集版本'), value: 'dataset_version' },
  { title: t('training_core.datasetGovernance.lineage.modelVersionScope', '模型版本'), value: 'model_version' },
])

const sourceContextLabel = computed(() => {
  if (lineageScope.value === 'model_version') {
    return t('training_core.datasetGovernance.lineage.modelVersionScope', '模型版本')
  }
  return t('training_core.datasetGovernance.lineage.datasetVersionScope', '数据集版本')
})

const edgeHeaders = computed(() => [
  { title: t('training_core.datasetGovernance.lineage.source', '来源'), key: 'source_id' },
  { title: t('training_core.datasetGovernance.lineage.edge', '关系'), key: 'edge_type' },
  { title: t('training_core.datasetGovernance.lineage.target', '目标'), key: 'target_id' },
  { title: t('training_core.datasetGovernance.lineage.metadata', '元数据'), key: 'metadata_json' },
  { title: t('training_core.datasetGovernance.lineage.created', '创建时间'), key: 'created_at' },
])

function nodeColor(type: string): string {
  const map: Record<string, string> = {
    dataset_version: 'blue',
    tracking_run: 'green',
    training_artifact: 'orange',
    registered_model_version: 'purple',
  }
  return map[type] || 'grey'
}

function nodeIcon(type: string): string {
  const map: Record<string, string> = {
    dataset_version: 'mdi-database',
    tracking_run: 'mdi-chart-line',
    training_artifact: 'mdi-package',
    registered_model_version: 'mdi-cube',
  }
  return map[type] || 'mdi-circle-outline'
}

function nodeLabel(type: string): string {
  const labels: Record<string, { key: string; fallback: string }> = {
    dataset_version: { key: 'datasetVersion', fallback: '数据集版本' },
    tracking_run: { key: 'trackingRun', fallback: '追踪 Run' },
    training_artifact: { key: 'artifact', fallback: '训练产物' },
    registered_model_version: { key: 'modelVersion', fallback: '模型版本' },
  }
  const entry = labels[type]
  return entry
    ? t(`training_core.datasetGovernance.lineage.${entry.key}`, entry.fallback)
    : t('training_core.datasetGovernance.lineage.unknownNode', '血缘节点')
}

function edgeLabel(edgeType: string): string {
  const labels: Record<string, { key: string; fallback: string }> = {
    consumed_by: { key: 'edgeTypes.consumedBy', fallback: '被消费' },
    produced_by: { key: 'edgeTypes.producedBy', fallback: '产出' },
    registered_from: { key: 'edgeTypes.registeredFrom', fallback: '注册来源' },
    derived_from: { key: 'edgeTypes.derivedFrom', fallback: '派生来源' },
  }
  const entry = labels[edgeType]
  return entry
    ? t(`training_core.datasetGovernance.lineage.${entry.key}`, entry.fallback)
    : t('training_core.datasetGovernance.lineage.unknownEdge', '血缘关系')
}

function nodeDisplayName(type: string, id: string): string {
  const label = nodeLabel(type)
  const ordinal = nodes.value.filter(node => node.type === type).findIndex(node => node.id === id)
  return ordinal >= 0
    ? t('training_core.datasetGovernance.lineage.nodeOrdinal', '{label} #{number}', { label, number: ordinal + 1 })
    : label
}

function metadataSummary(value: Record<string, unknown> | null | undefined): string {
  if (!value || Object.keys(value).length === 0) return '-'
  return t('training_core.datasetGovernance.lineage.metadataSummary', '{count} 项元数据', { count: Object.keys(value).length })
}

async function loadGraph(): Promise<void> {
  if (!projectId.value) return
  loadError.value = ''
  if (lineageScope.value !== 'project' && !sourceId.value) {
    nodes.value = []
    edges.value = []
    return
  }
  loading.value = true
  try {
    const params = { depth: String(selectedDepth.value) }
    const endpoint = lineageScope.value === 'dataset_version'
      ? trainingEndpoints.governance.datasetLineage(sourceId.value, params)
      : lineageScope.value === 'model_version'
        ? trainingEndpoints.governance.modelLineage(sourceId.value, params)
        : trainingEndpoints.governance.lineageGraph(projectId.value, params)
    const data = await apiCall<LineageGraph>(c => c.get<LineageGraph>(endpoint), { silent: true })
    nodes.value = data?.nodes || []
    edges.value = data?.edges || []
  } catch {
    nodes.value = []
    edges.value = []
    loadError.value = t('training_core.datasetGovernance.lineage.errors.loadFailed', '数据血缘加载失败，请重试')
  } finally {
    loading.value = false
  }
}

onMounted(() => void loadGraph())
</script>

<style scoped>
.lineage-empty {
  display: flex;
  flex-direction: column;
  justify-content: center;
  align-items: center;
  gap: 8px;
  min-height: 320px;
}

.lineage-graph {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.lineage-node {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 8px;
  border: 1px solid rgba(var(--v-border-color), 0.18);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  border-radius: 8px;
  min-width: 120px;
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>
