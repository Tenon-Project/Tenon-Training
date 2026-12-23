<template>
  <v-container fluid class="dataset-quality-rules pa-0">
    <div v-if="!embedded" class="dataset-quality-rules__standalone-head">
      <v-btn icon="mdi-arrow-left" variant="text" size="small" @click="goBack()" />
      <h2 class="dataset-quality-rules__standalone-title">{{ t('training_core.datasetGovernance.quality.title', '质量规则') }}</h2>
      <v-spacer />
    </div>

    <section class="gov-section">
      <header class="gov-section__header">
        <div class="gov-section__title-group">
          <v-icon icon="mdi-shield-check-outline" size="17" color="primary" aria-hidden="true" />
          <h3 class="gov-section__title">{{ t('training_core.datasetGovernance.quality.title', '质量规则') }}</h3>
          <span class="gov-section__count">{{ rules.length }}</span>
        </div>
        <div class="gov-section__actions">
          <v-btn
            v-if="canWrite"
            color="primary"
            variant="flat"
            size="small"
            rounded="lg"
            prepend-icon="mdi-shield-plus-outline"
            @click="showCreateDialog = true"
          >
            {{ t('training_core.datasetGovernance.quality.createRule', '创建规则') }}
          </v-btn>
          <v-btn
            icon="mdi-refresh"
            size="x-small"
            variant="text"
            :loading="loading"
            :aria-label="t('training_core.common.actions.refresh', '刷新')"
            @click="loadRules"
          />
        </div>
      </header>

      <v-alert v-if="rulesError" type="error" variant="tonal" density="compact" class="ma-4" role="alert">
        <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
          <span>{{ rulesError }}</span>
          <v-btn variant="text" color="error" size="small" :disabled="loading" @click="loadRules">
            {{ t('training_core.datasetGovernance.quality.actions.retryRules', '重试') }}
          </v-btn>
        </div>
      </v-alert>
      <div v-else-if="loading && rules.length === 0" class="gov-empty">
        <v-progress-circular indeterminate size="20" width="2" color="primary" />
        <span>{{ t('training_core.datasetGovernance.quality.loading', '正在加载质量规则...') }}</span>
      </div>
      <div v-else-if="rules.length === 0" class="gov-empty">
        <span class="gov-empty__icon" aria-hidden="true">
          <v-icon icon="mdi-shield-check-outline" size="20" color="primary" />
        </span>
        <strong class="gov-empty__title">{{ t('training_core.datasetGovernance.quality.empty.title', '无质量规则') }}</strong>
        <p class="gov-empty__desc">{{ t('training_core.datasetGovernance.quality.empty.text', '创建规则以自动化数据质量检查') }}</p>
      </div>
      <v-data-table
        v-else
        :headers="ruleHeaders"
        :items="rules"
        :loading="loading"
        density="compact"
        :items-per-page="20"
        :hide-default-footer="rules.length <= 20"
        class="gov-table"
      >
        <template #[`item.enabled`]="{ value }">
          <v-chip size="x-small" variant="tonal" :color="value ? 'success' : 'secondary'">
            {{ value ? t('training_core.datasetGovernance.quality.states.enabled', '已启用') : t('training_core.datasetGovernance.quality.states.disabled', '已停用') }}
          </v-chip>
        </template>
        <template #[`item.severity`]="{ value }">
          <v-chip size="x-small" variant="tonal" :color="severityColor(value)">{{ severityLabel(String(value)) }}</v-chip>
        </template>
        <template #[`item.rule_type`]="{ value }">
          {{ ruleTypeLabel(String(value)) }}
        </template>
        <template #[`item.actions`]="{ item }">
          <v-btn v-if="canWrite" icon="mdi-pencil-outline" size="x-small" variant="text" color="primary" :aria-label="t('training_core.datasetGovernance.actions.edit', '编辑')" @click="requestEditRule(item)" />
          <v-btn v-if="canWrite" icon="mdi-delete-outline" size="x-small" variant="text" color="error" :aria-label="t('training_core.datasetGovernance.actions.delete', '删除')" @click="requestDeleteRule(item.id)" />
        </template>
      </v-data-table>
    </section>

    <section v-if="versionId" class="gov-section">
      <header class="gov-section__header">
        <div class="gov-section__title-group">
          <v-icon icon="mdi-clipboard-check-outline" size="17" color="primary" aria-hidden="true" />
          <h3 class="gov-section__title">{{ t('training_core.datasetGovernance.quality.results', '检查结果') }}</h3>
          <span class="gov-section__count">{{ results.length }}</span>
        </div>
        <div class="gov-section__actions">
          <v-btn
            v-if="canWrite"
            variant="tonal"
            color="primary"
            size="small"
            rounded="lg"
            prepend-icon="mdi-play"
            :loading="checking"
            @click="runCheck"
          >
            {{ t('training_core.datasetGovernance.quality.runCheck', '运行检查') }}
          </v-btn>
          <v-btn
            icon="mdi-refresh"
            size="x-small"
            variant="text"
            :loading="resultsLoading"
            :aria-label="t('training_core.common.actions.refresh', '刷新')"
            @click="loadResults"
          />
        </div>
      </header>

      <v-alert v-if="resultsError" type="error" variant="tonal" density="compact" class="ma-4" role="alert">
        <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
          <span>{{ resultsError }}</span>
          <v-btn variant="text" color="error" size="small" :disabled="resultsLoading" @click="loadResults">
            {{ t('training_core.datasetGovernance.quality.actions.retryResults', '重试') }}
          </v-btn>
        </div>
      </v-alert>
      <div v-else-if="resultsLoading && results.length === 0" class="gov-empty">
        <v-progress-circular indeterminate size="20" width="2" color="primary" />
        <span>{{ t('training_core.datasetGovernance.quality.loadingResults', '正在加载检查结果...') }}</span>
      </div>
      <div v-else-if="results.length === 0" class="gov-empty">
        <span class="gov-empty__icon" aria-hidden="true">
          <v-icon icon="mdi-clipboard-check-outline" size="20" color="secondary" />
        </span>
        <strong class="gov-empty__title">{{ t('training_core.datasetGovernance.quality.empty.resultsTitle', '暂无检查结果') }}</strong>
        <p class="gov-empty__desc">{{ t('training_core.datasetGovernance.quality.empty.resultsText', '运行检查后，结果会显示在这里。') }}</p>
      </div>
      <v-data-table
        v-else
        :headers="resultHeaders"
        :items="results"
        :loading="resultsLoading"
        density="compact"
        :items-per-page="20"
        :hide-default-footer="results.length <= 20"
        class="gov-table"
      >
        <template #[`item.passed`]="{ value }">
          <v-icon :icon="value ? 'mdi-check-circle' : 'mdi-alert-circle'" :color="value ? 'success' : 'error'" size="18" />
        </template>
        <template #[`item.checked_at`]="{ item }">
          <span class="text-caption text-medium-emphasis">{{ formatDateTime(item.checked_at) }}</span>
        </template>
      </v-data-table>
    </section>

    <v-dialog v-model="showCreateDialog" max-width="540">
      <v-card class="gov-dialog">
        <v-card-title class="gov-dialog__header">
          <span>{{ editingRuleId ? t('training_core.datasetGovernance.quality.editRule', '编辑规则') : t('training_core.datasetGovernance.quality.createRule', '创建规则') }}</span>
          <v-btn icon="mdi-close" size="x-small" variant="text" @click="showCreateDialog = false" />
        </v-card-title>
        <v-card-text class="gov-dialog__body">
          <v-text-field v-model="newRule.name" :label="t('training_core.datasetGovernance.quality.ruleName', '规则名称')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
          <div class="gov-dialog__row mb-3">
            <v-select v-model="newRule.rule_type" :items="ruleTypes" item-title="title" item-value="value" :label="t('training_core.datasetGovernance.quality.ruleType', '规则类型')" :disabled="Boolean(editingRuleId)" variant="outlined" density="compact" hide-details="auto" required />
            <v-select v-model="newRule.severity" :items="severities" item-title="title" item-value="value" :label="t('training_core.datasetGovernance.quality.severity', '严重级别')" variant="outlined" density="compact" hide-details="auto" required />
          </div>
          <v-text-field v-if="newRule.rule_type === 'row_count_min'" v-model.number="config.minimumFileCount" type="number" min="0" :label="t('training_core.datasetGovernance.quality.config.minimumFileCount', '最少文件数')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
          <v-text-field v-else-if="newRule.rule_type === 'row_count_max'" v-model.number="config.maximumFileCount" type="number" min="0" :label="t('training_core.datasetGovernance.quality.config.maximumFileCount', '最多文件数')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
          <template v-else-if="newRule.rule_type === 'null_ratio_threshold'">
            <v-text-field v-model="config.column" :label="t('training_core.datasetGovernance.quality.config.column', '列名')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
            <v-text-field v-model.number="config.nullRatioThreshold" type="number" min="0" max="1" step="0.01" :label="t('training_core.datasetGovernance.quality.config.nullRatioThreshold', '最大缺失率')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
          </template>
          <template v-else-if="newRule.rule_type === 'unique_check'">
            <v-text-field v-model="config.column" :label="t('training_core.datasetGovernance.quality.config.column', '列名')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
            <v-text-field v-model.number="config.expectedUnique" type="number" min="0" :label="t('training_core.datasetGovernance.quality.config.expectedUnique', '期望唯一值数量')" variant="outlined" density="compact" hide-details="auto" class="mb-3" />
          </template>
          <template v-else-if="newRule.rule_type === 'value_range'">
            <v-text-field v-model="config.column" :label="t('training_core.datasetGovernance.quality.config.column', '列名')" variant="outlined" density="compact" hide-details="auto" required class="mb-3" />
            <div class="gov-dialog__row mb-3">
              <v-text-field v-model="config.minimumValue" type="number" :label="t('training_core.datasetGovernance.quality.config.minimumValue', '最小允许值')" variant="outlined" density="compact" hide-details="auto" />
              <v-text-field v-model="config.maximumValue" type="number" :label="t('training_core.datasetGovernance.quality.config.maximumValue', '最大允许值')" variant="outlined" density="compact" hide-details="auto" />
            </div>
          </template>
          <v-alert v-else-if="newRule.rule_type === 'schema_match'" type="info" variant="tonal" density="compact">{{ t('training_core.datasetGovernance.quality.config.schemaMatchHint', '此规则检查版本是否已有 Schema，无需额外参数。') }}</v-alert>
          <v-alert v-else type="info" variant="tonal" density="compact">{{ t('training_core.datasetGovernance.quality.config.customHint', '自定义规则需要在受控后端实现中评估，此处不接受自由 JSON。') }}</v-alert>
          <v-alert v-if="formError" type="error" variant="tonal" density="compact" class="mt-3">{{ formError }}</v-alert>
        </v-card-text>
        <v-card-actions class="gov-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="showCreateDialog = false">{{ t('training_core.datasetGovernance.actions.close', '关闭') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="creating" :disabled="!formValid" @click="submitRule">{{ editingRuleId ? t('training_core.datasetGovernance.quality.saveRule', '保存规则') : t('training_core.datasetGovernance.quality.createRule', '创建规则') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="deleteDialog" max-width="400">
      <v-card class="gov-dialog">
        <v-card-title class="gov-dialog__header">{{ t('training_core.datasetGovernance.deleteConfirm.title', '确认删除') }}</v-card-title>
        <v-card-text class="gov-dialog__body">{{ t('training_core.datasetGovernance.deleteConfirm.text', '删除后不可恢复，确认继续吗？') }}</v-card-text>
        <v-card-actions class="gov-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="deleteDialog = false">{{ t('training_core.datasetGovernance.deleteConfirm.cancel', '取消') }}</v-btn>
          <v-btn color="error" variant="flat" size="small" rounded="lg" :loading="deleting" @click="deleteRule">{{ t('training_core.datasetGovernance.deleteConfirm.confirm', '删除') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { formatDateTime } from './composables/useFormatting.ts'
import { trainingRouteParam } from './utils/routeParams.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'

interface QualityRule {
  id: string
  dataset_id: string
  project_id: string
  name: string
  rule_type: string
  scope: string
  config_json: Record<string, unknown>
  severity: string
  enabled: boolean
  created_by_id: number
  created_at: string
}

interface QualityResult {
  id: string
  rule_id: string
  dataset_version_id: string
  passed: boolean
  actual_value: string
  expected_value: string
  message: string
  checked_at: string
}

const props = withDefaults(defineProps<{
  datasetId?: string
  versionId?: string
  canWrite?: boolean
  embedded?: boolean
}>(), {
  datasetId: '',
  versionId: '',
  canWrite: false,
  embedded: false,
})

const route = useRoute()
const router = useRouter()
const { apiCall, showSuccess, showError } = useTrainingApi()
const { t } = useTrainingI18n()

const embedded = computed(() => props.embedded)
const canWrite = computed(() => props.canWrite)
const datasetId = computed(() => props.datasetId || trainingRouteParam(route, 'datasetId'))
const { goBack } = useTrainingPageBack({
  fallback: () => datasetId.value
    ? `/plugins/training-core/datasets/${datasetId.value}`
    : '/plugins/training-core/projects',
})
const versionId = computed(() => props.versionId || String(route.query.versionId || route.params.versionId || ''))

const rules = ref<QualityRule[]>([])
const results = ref<QualityResult[]>([])
const loading = ref(false)
const resultsLoading = ref(false)
const rulesError = ref('')
const resultsError = ref('')
const checking = ref(false)
const creating = ref(false)
const showCreateDialog = ref(false)
const formError = ref('')
const deleteDialog = ref(false)
const deleting = ref(false)
const pendingDeleteRuleId = ref('')
const editingRuleId = ref('')

const newRule = ref({ name: '', rule_type: 'row_count_min', severity: 'warning' })
const config = ref({
  minimumFileCount: 0,
  maximumFileCount: 0,
  column: '',
  nullRatioThreshold: 0,
  expectedUnique: undefined as number | undefined,
  minimumValue: '',
  maximumValue: '',
})

const ruleTypes = computed(() => [
  { value: 'row_count_min', title: t('training_core.datasetGovernance.quality.ruleTypes.rowCountMin', '最少文件数') },
  { value: 'row_count_max', title: t('training_core.datasetGovernance.quality.ruleTypes.rowCountMax', '最多文件数') },
  { value: 'null_ratio_threshold', title: t('training_core.datasetGovernance.quality.ruleTypes.nullRatioThreshold', '缺失率阈值') },
  { value: 'unique_check', title: t('training_core.datasetGovernance.quality.ruleTypes.uniqueCheck', '唯一值检查') },
  { value: 'value_range', title: t('training_core.datasetGovernance.quality.ruleTypes.valueRange', '数值范围') },
  { value: 'schema_match', title: t('training_core.datasetGovernance.quality.ruleTypes.schemaMatch', '数据结构存在') },
  { value: 'custom', title: t('training_core.datasetGovernance.quality.ruleTypes.custom', '自定义规则') },
])
const severities = computed(() => [
  { value: 'info', title: t('training_core.datasetGovernance.quality.severities.info', '提示') },
  { value: 'warning', title: t('training_core.datasetGovernance.quality.severities.warning', '警告') },
  { value: 'error', title: t('training_core.datasetGovernance.quality.severities.error', '错误') },
  { value: 'blocker', title: t('training_core.datasetGovernance.quality.severities.blocker', '阻断') },
])

const ruleHeaders = computed(() => [
  { title: t('training_core.datasetGovernance.quality.headers.name', '名称'), key: 'name' },
  { title: t('training_core.datasetGovernance.quality.headers.type', '类型'), key: 'rule_type' },
  { title: t('training_core.datasetGovernance.quality.headers.severity', '严重级别'), key: 'severity' },
  { title: t('training_core.datasetGovernance.quality.headers.enabled', '启用'), key: 'enabled' },
  ...(canWrite.value ? [{ title: '', key: 'actions', sortable: false }] : []),
])

const resultHeaders = computed(() => [
  { title: t('training_core.datasetGovernance.quality.headers.passed', '通过'), key: 'passed' },
  { title: t('training_core.datasetGovernance.quality.headers.actual', '实际值'), key: 'actual_value' },
  { title: t('training_core.datasetGovernance.quality.headers.expected', '期望值'), key: 'expected_value' },
  { title: t('training_core.datasetGovernance.quality.headers.message', '说明'), key: 'message' },
  { title: t('training_core.datasetGovernance.quality.headers.checkedAt', '检查时间'), key: 'checked_at' },
])

const formValid = computed(() => {
  if (!newRule.value.name.trim()) return false
  if (newRule.value.rule_type === 'row_count_min') return Number.isInteger(config.value.minimumFileCount) && config.value.minimumFileCount >= 0
  if (newRule.value.rule_type === 'row_count_max') return Number.isInteger(config.value.maximumFileCount) && config.value.maximumFileCount >= 0
  if (newRule.value.rule_type === 'null_ratio_threshold') return Boolean(config.value.column.trim()) && Number.isFinite(config.value.nullRatioThreshold) && config.value.nullRatioThreshold >= 0 && config.value.nullRatioThreshold <= 1
  if (newRule.value.rule_type === 'unique_check') return Boolean(config.value.column.trim()) && (config.value.expectedUnique === undefined || (Number.isInteger(config.value.expectedUnique) && config.value.expectedUnique >= 0))
  if (newRule.value.rule_type === 'value_range') {
    const minimum = config.value.minimumValue === '' ? undefined : Number(config.value.minimumValue)
    const maximum = config.value.maximumValue === '' ? undefined : Number(config.value.maximumValue)
    return Boolean(config.value.column.trim()) && (minimum !== undefined || maximum !== undefined) &&
      (minimum === undefined || Number.isFinite(minimum)) &&
      (maximum === undefined || Number.isFinite(maximum)) &&
      (minimum === undefined || maximum === undefined || minimum <= maximum)
  }
  return true
})

function ruleConfigPayload(): Record<string, number | string> {
  if (newRule.value.rule_type === 'row_count_min') return { min: config.value.minimumFileCount }
  if (newRule.value.rule_type === 'row_count_max') return { max: config.value.maximumFileCount }
  if (newRule.value.rule_type === 'null_ratio_threshold') return { column: config.value.column.trim(), threshold: config.value.nullRatioThreshold }
  if (newRule.value.rule_type === 'unique_check') {
    return config.value.expectedUnique === undefined
      ? { column: config.value.column.trim() }
      : { column: config.value.column.trim(), expected_unique: config.value.expectedUnique }
  }
  if (newRule.value.rule_type === 'value_range') {
    const payload: Record<string, number | string> = { column: config.value.column.trim() }
    if (config.value.minimumValue !== '') payload.min = Number(config.value.minimumValue)
    if (config.value.maximumValue !== '') payload.max = Number(config.value.maximumValue)
    return payload
  }
  return {}
}

function resetRuleForm(): void {
  editingRuleId.value = ''
  newRule.value = { name: '', rule_type: 'row_count_min', severity: 'warning' }
  config.value = { minimumFileCount: 0, maximumFileCount: 0, column: '', nullRatioThreshold: 0, expectedUnique: undefined, minimumValue: '', maximumValue: '' }
  formError.value = ''
}

function severityColor(severity: string): string {
  const map: Record<string, string> = { info: 'info', warning: 'warning', error: 'error', blocker: 'red-darken-4' }
  return map[severity] || 'grey'
}

function ruleTypeLabel(ruleType: string): string {
  const keyByType: Record<string, string> = {
    row_count_min: 'rowCountMin', row_count_max: 'rowCountMax', null_ratio_threshold: 'nullRatioThreshold',
    unique_check: 'uniqueCheck', value_range: 'valueRange', schema_match: 'schemaMatch', custom: 'custom',
  }
  const key = keyByType[ruleType]
  return key
    ? t(`training_core.datasetGovernance.quality.ruleTypes.${key}`, ruleType)
    : t('training_core.datasetGovernance.quality.ruleTypes.unknown', '未知规则类型')
}

function severityLabel(severity: string): string {
  const keyBySeverity: Record<string, string> = { info: 'info', warning: 'warning', error: 'error', blocker: 'blocker' }
  const key = keyBySeverity[severity]
  return key
    ? t(`training_core.datasetGovernance.quality.severities.${key}`, severity)
    : t('training_core.datasetGovernance.quality.severities.unknown', '未知级别')
}

async function loadRules(): Promise<void> {
  if (!datasetId.value) return
  loading.value = true
  rulesError.value = ''
  try {
    const data = await apiCall<{ list: QualityRule[] }>(
      c => c.get<{ list: QualityRule[] }>(trainingEndpoints.governance.qualityRules(datasetId.value)),
      { silent: true },
    )
    rules.value = data?.list || []
  } catch {
    rules.value = []
    rulesError.value = t('training_core.datasetGovernance.quality.errors.loadRulesFailed', '质量规则加载失败，请重试')
  } finally {
    loading.value = false
  }
}

async function loadResults(): Promise<void> {
  if (!datasetId.value || !versionId.value) return
  resultsLoading.value = true
  resultsError.value = ''
  try {
    const data = await apiCall<{ list: QualityResult[] }>(
      c => c.get<{ list: QualityResult[] }>(trainingEndpoints.governance.qualityResults(datasetId.value, versionId.value)),
      { silent: true },
    )
    results.value = data?.list || []
  } catch {
    results.value = []
    resultsError.value = t('training_core.datasetGovernance.quality.errors.loadResultsFailed', '检查结果加载失败，请重试')
  } finally {
    resultsLoading.value = false
  }
}

async function submitRule(): Promise<void> {
  if (!datasetId.value) return
  if (!formValid.value) {
    formError.value = t('training_core.datasetGovernance.quality.validation.invalidConfig', '请补全规则所需的参数。')
    return
  }
  formError.value = ''
  creating.value = true
  try {
    if (editingRuleId.value) {
      // 规则类型创建后不可变更，update 契约不收 rule_type
      await apiCall(c => c.post(trainingEndpoints.governance.updateQualityRule(editingRuleId.value), {
        name: newRule.value.name,
        severity: newRule.value.severity,
        config_json: ruleConfigPayload(),
      }))
      showSuccess(t('training_core.datasetGovernance.messages.ruleUpdated', '规则已更新'))
    } else {
      await apiCall(c => c.post(trainingEndpoints.governance.createQualityRule(datasetId.value), {
        name: newRule.value.name,
        rule_type: newRule.value.rule_type,
        severity: newRule.value.severity,
        config_json: ruleConfigPayload(),
      }))
      showSuccess(t('training_core.datasetGovernance.messages.ruleCreated', '规则已创建'))
    }
    showCreateDialog.value = false
    resetRuleForm()
    void loadRules()
  } catch {
    showError(editingRuleId.value
      ? t('training_core.datasetGovernance.quality.errors.updateFailed', '质量规则更新失败，请重试')
      : t('training_core.datasetGovernance.quality.errors.createFailed', '质量规则创建失败，请重试'))
  } finally {
    creating.value = false
  }
}

function requestEditRule(rule: QualityRule): void {
  resetRuleForm()
  editingRuleId.value = rule.id
  newRule.value = { name: rule.name, rule_type: rule.rule_type, severity: rule.severity }
  const cfg = rule.config_json || {}
  config.value.column = String(cfg.column ?? '')
  if (rule.rule_type === 'row_count_min') {
    config.value.minimumFileCount = Number(cfg.min ?? 0)
  } else if (rule.rule_type === 'row_count_max') {
    config.value.maximumFileCount = Number(cfg.max ?? 0)
  } else if (rule.rule_type === 'null_ratio_threshold') {
    config.value.nullRatioThreshold = Number(cfg.threshold ?? 0)
  } else if (rule.rule_type === 'unique_check') {
    config.value.expectedUnique = cfg.expected_unique === undefined ? undefined : Number(cfg.expected_unique)
  } else if (rule.rule_type === 'value_range') {
    config.value.minimumValue = cfg.min === undefined ? '' : String(cfg.min)
    config.value.maximumValue = cfg.max === undefined ? '' : String(cfg.max)
  }
  showCreateDialog.value = true
}

function requestDeleteRule(ruleId: string): void {
  pendingDeleteRuleId.value = ruleId
  deleteDialog.value = true
}

async function deleteRule(): Promise<void> {
  if (!pendingDeleteRuleId.value) return
  deleting.value = true
  try {
    await apiCall(c => c.post(trainingEndpoints.governance.deleteQualityRule(pendingDeleteRuleId.value)))
    showSuccess(t('training_core.datasetGovernance.messages.ruleDeleted', '规则已删除'))
    deleteDialog.value = false
    pendingDeleteRuleId.value = ''
    void loadRules()
  } catch {
    showError(t('training_core.datasetGovernance.quality.errors.deleteFailed', '质量规则删除失败，请重试'))
  } finally {
    deleting.value = false
  }
}

async function runCheck(): Promise<void> {
  if (!datasetId.value || !versionId.value) return
  checking.value = true
  try {
    await apiCall(
      c => c.post(trainingEndpoints.governance.runQualityCheck(datasetId.value, versionId.value)),
    )
    showSuccess(t('training_core.datasetGovernance.messages.qualityCheckSubmitted', '质量检查已提交'))
    setTimeout(() => void loadResults(), 3000)
  } catch {
    showError(t('training_core.datasetGovernance.quality.errors.runCheckFailed', '质量检查提交失败，请重试'))
  } finally {
    checking.value = false
  }
}

onMounted(() => {
  void loadRules()
  if (versionId.value) void loadResults()
})
</script>

<style scoped>
.dataset-quality-rules {
  display: grid;
  gap: 16px;
}

.dataset-quality-rules__standalone-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.dataset-quality-rules__standalone-title {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}

.gov-section {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.gov-section__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding: 12px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.gov-section__title-group {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.gov-section__title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.gov-section__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.gov-section__actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.gov-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 36px 20px;
  text-align: center;
}

.gov-empty__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  border-radius: 10px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  margin-bottom: 2px;
}

.gov-empty__title {
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.gov-empty__desc {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.gov-table {
  border: 0 !important;
  border-radius: 0 !important;
  background: transparent !important;
}

.gov-table :deep(th) {
  font-size: 12px !important;
  font-weight: 600 !important;
  color: rgba(var(--v-theme-on-surface), 0.65) !important;
}

.gov-table :deep(th:first-child),
.gov-table :deep(td:first-child) {
  padding-left: 16px !important;
}

.gov-table :deep(th:last-child),
.gov-table :deep(td:last-child) {
  padding-right: 16px !important;
}

.gov-dialog {
  border-radius: 10px !important;
}

.gov-dialog__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 48px;
  padding: 12px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
}

.gov-dialog__body {
  padding: 20px !important;
}

.gov-dialog__row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.gov-dialog__footer {
  min-height: 52px;
  padding: 12px 20px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  gap: 8px;
}

@media (max-width: 600px) {
  .gov-dialog__row {
    grid-template-columns: 1fr;
  }
}
</style>
