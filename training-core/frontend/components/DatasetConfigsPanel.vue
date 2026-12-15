<template>
  <div class="configs-panel">
    <header class="configs-panel__header">
      <div class="configs-panel__title-wrap">
        <v-icon size="18" color="primary">mdi-tune-variant</v-icon>
        <h3 class="configs-panel__title">{{ t('training_core.datasetDetail.configs.title', '配置与切分') }}</h3>
        <span class="configs-panel__pill">{{ configs.length }}</span>
      </div>
      <v-btn
        v-if="canWrite"
        size="small"
        color="primary"
        variant="tonal"
        rounded="lg"
        prepend-icon="mdi-plus"
        @click="openCreateConfig"
      >{{ t('training_core.datasetDetail.configs.newConfig', '新建配置') }}</v-btn>
    </header>

    <div class="configs-panel__body">
      <v-alert v-if="loadError" type="error" variant="tonal" density="compact">
        <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
          <span>{{ loadError }}</span>
          <v-btn size="small" variant="text" color="error" :loading="loading" @click="load">{{ t('training_core.datasetDetail.errors.retry', '重试') }}</v-btn>
        </div>
      </v-alert>

      <div v-if="loading && !configs.length" class="configs-panel__empty">
        <v-progress-circular indeterminate size="22" width="2" color="primary" />
        <span>{{ t('training_core.common.loading', '加载中…') }}</span>
      </div>
      <div v-else-if="!configs.length" class="configs-panel__empty">
        <span class="configs-panel__empty-icon" aria-hidden="true">
          <v-icon size="22" color="primary">mdi-tune-variant</v-icon>
        </span>
        <p>{{ t('training_core.datasetDetail.configs.empty', '还没有配置。配置用于把同一数据集拆成 train / validation / test 等切分，训练时按配置选择。') }}</p>
      </div>

      <div v-else class="configs-panel__list">
        <section v-for="config in configs" :key="config.id" class="configs-card">
          <div class="configs-card__header">
            <div class="configs-card__name-line">
              <v-icon size="17" color="primary">mdi-folder-cog-outline</v-icon>
              <span class="configs-card__name">{{ config.name }}</span>
              <span v-if="config.default_split" class="configs-panel__pill configs-panel__pill--primary">
                {{ t('training_core.datasetDetail.configs.defaultSplit', '默认 {name}', { name: config.default_split }) }}
              </span>
            </div>
            <v-btn
              v-if="canWrite"
              size="small"
              variant="text"
              color="error"
              rounded="lg"
              :loading="deletingId === config.id"
              @click="askDelete(config)"
            >{{ t('training_core.common.actions.delete', '删除') }}</v-btn>
          </div>

          <div v-if="!config.splits.length" class="configs-card__empty">
            {{ t('training_core.datasetDetail.configs.noSplits', '该配置还没有切分') }}
          </div>
          <div v-else class="configs-card__splits">
            <div v-for="split in config.splits" :key="split.id" class="configs-split">
              <v-icon size="14" color="medium-emphasis">mdi-subdirectory-arrow-right</v-icon>
              <span class="configs-split__name">{{ split.name }}</span>
              <span class="configs-split__meta">{{ splitSummary(split) }}</span>
            </div>
          </div>

          <div v-if="canWrite" class="configs-card__actions">
            <v-btn size="small" variant="text" color="primary" rounded="lg" prepend-icon="mdi-plus" @click="openCreateSplit(config)">
              {{ t('training_core.datasetDetail.configs.newSplit', '新增切分') }}
            </v-btn>
          </div>
        </section>
      </div>
    </div>

    <v-dialog v-model="configDialog" max-width="480">
      <v-card class="configs-dialog">
        <v-card-title class="configs-dialog__header">
          <span>{{ t('training_core.datasetDetail.configs.newConfig', '新建配置') }}</span>
          <v-btn icon="mdi-close" size="x-small" variant="text" @click="configDialog = false" />
        </v-card-title>
        <v-card-text class="configs-dialog__body">
          <v-form ref="configFormRef" @submit.prevent>
            <v-text-field
              v-model="configDraft.name"
              :label="t('training_core.datasetDetail.configs.fields.name', '配置名')"
              :rules="[requiredRule]"
              variant="outlined"
              density="comfortable"
              autofocus
            />
            <v-text-field
              v-model="configDraft.default_split"
              :label="t('training_core.datasetDetail.configs.fields.defaultSplit', '默认切分（可选）')"
              :hint="t('training_core.datasetDetail.configs.hints.defaultSplit', '训练时未指定切分则使用该切分')"
              persistent-hint
              variant="outlined"
              density="comfortable"
              class="mt-2"
            />
          </v-form>
          <v-alert v-if="dialogError" type="error" variant="tonal" density="compact" class="mt-3">{{ dialogError }}</v-alert>
        </v-card-text>
        <v-card-actions class="configs-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="configDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="saving" @click="submitConfig">{{ t('training_core.common.actions.save', '保存') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="splitDialog" max-width="560">
      <v-card class="configs-dialog">
        <v-card-title class="configs-dialog__header">
          <span>{{ t('training_core.datasetDetail.configs.newSplit', '新增切分') }}</span>
          <v-btn icon="mdi-close" size="x-small" variant="text" @click="splitDialog = false" />
        </v-card-title>
        <v-card-text class="configs-dialog__body">
          <v-form ref="splitFormRef" @submit.prevent>
            <v-text-field
              v-model="splitDraft.name"
              :label="t('training_core.datasetDetail.configs.fields.splitName', '切分名')"
              :rules="[requiredRule]"
              :hint="t('training_core.datasetDetail.configs.hints.splitName', '常用：train、validation、test')"
              persistent-hint
              variant="outlined"
              density="comfortable"
              autofocus
            />
            <v-select
              v-model="splitDraft.version_ref"
              :items="versionOptions"
              item-title="title"
              item-value="value"
              :label="t('training_core.datasetDetail.configs.fields.version', '匹配文件来自哪个版本')"
              :hint="t('training_core.datasetDetail.configs.hints.version', '切分需要绑定具体版本，因为目录结构会随版本变化')"
              persistent-hint
              variant="outlined"
              density="comfortable"
              class="mt-4"
            />
            <v-combobox
              v-model="splitDraft.file_patterns"
              :label="t('training_core.datasetDetail.configs.fields.patterns', '路径前缀或通配模式')"
              :hint="t('training_core.datasetDetail.configs.hints.patterns', '例如 train/ 或 images/*.jpg；回车添加多条')"
              persistent-hint
              multiple
              chips
              closable-chips
              variant="outlined"
              density="comfortable"
              class="mt-4"
            />
          </v-form>
          <v-alert v-if="dialogError" type="error" variant="tonal" density="compact" class="mt-3">{{ dialogError }}</v-alert>
        </v-card-text>
        <v-card-actions class="configs-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="splitDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="saving" @click="submitSplit">{{ t('training_core.common.actions.save', '保存') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="deleteDialog" max-width="420">
      <v-card class="configs-dialog">
        <v-card-title class="configs-dialog__header">{{ t('training_core.datasetDetail.configs.deleteTitle', '删除配置') }}</v-card-title>
        <v-card-text class="configs-dialog__body">
          {{ t('training_core.datasetDetail.configs.deleteBody', '将删除配置「{name}」及其全部切分。已提交的训练任务不受影响。', { name: pendingDelete?.name || '' }) }}
        </v-card-text>
        <v-card-actions class="configs-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="deleteDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="error" variant="flat" size="small" rounded="lg" :loading="saving" @click="confirmDelete">{{ t('training_core.common.actions.delete', '删除') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

/** 切分条目。 */
interface DatasetSplitItem {
  id: string
  name: string
  version_ref: string
  file_patterns: string[]
  sample_count: number | null
}

/** 配置条目，内嵌切分。 */
interface DatasetConfigItem {
  id: string
  name: string
  default_split: string
  splits: DatasetSplitItem[]
  created_at: string | null
}

/** 版本下拉项。 */
interface VersionOption {
  title: string
  value: string
}

const props = defineProps<{
  datasetId: string
  versions: ReadonlyArray<{ id: string; version: string; created_at?: string | null }>
  canWrite: boolean
}>()

const emit = defineEmits<{ (event: 'changed'): void }>()

const { t } = useTrainingI18n()
const { apiCall, confirm } = useTrainingApi()
const configs = ref<DatasetConfigItem[]>([])
const loading = ref(false)
const saving = ref(false)
let disposed = false
onBeforeUnmount(() => { disposed = true })
const loadError = ref('')
const dialogError = ref('')
const deletingId = ref('')

const configDialog = ref(false)
const splitDialog = ref(false)
const deleteDialog = ref(false)
const configFormRef = ref<{ validate: () => Promise<{ valid: boolean }> } | null>(null)
const splitFormRef = ref<{ validate: () => Promise<{ valid: boolean }> } | null>(null)

const configDraft = ref({ name: '', default_split: '' })
const splitDraft = ref({ name: '', version_ref: '', file_patterns: [] as string[] })
const splitConfigId = ref('')
const pendingDelete = ref<DatasetConfigItem | null>(null)

const requiredRule = (value: unknown): true | string =>
  Boolean(String(value ?? '').trim()) || t('training_core.datasetDetail.configs.validation.required', '必填')

const versionOptions = computed<VersionOption[]>(() =>
  props.versions.map(version => ({
    title: version.version || version.id.slice(0, 12),
    value: version.id,
  })),
)

/** 生成切分摘要文案。 */
function splitSummary(split: DatasetSplitItem): string {
  const parts: string[] = []
  if (split.file_patterns.length) parts.push(split.file_patterns.join(', '))
  if (typeof split.sample_count === 'number') {
    parts.push(t('training_core.datasetDetail.configs.sampleCount', '{count} 条样本', { count: split.sample_count }))
  }
  return parts.join(' · ')
}

/** 读取配置列表。 */
async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const response = await apiCall<{ list: DatasetConfigItem[] }>(
      client => client.get<{ list: DatasetConfigItem[] }>(trainingEndpoints.datasets.configs(props.datasetId)),
      { silent: true },
    )
    if (response === null) throw new Error('configs')
    configs.value = response?.list ?? []
  } catch {
    loadError.value = t('training_core.datasetDetail.configs.errors.load', '配置加载失败')
    configs.value = []
  } finally {
    loading.value = false
  }
}

/** 打开新建配置对话框。 */
function openCreateConfig(): void {
  configDraft.value = { name: '', default_split: '' }
  dialogError.value = ''
  configDialog.value = true
}

/** 打开新增切分对话框。 */
function openCreateSplit(config: DatasetConfigItem): void {
  splitConfigId.value = config.id
  splitDraft.value = {
    name: '',
    version_ref: versionOptions.value[0]?.value ?? '',
    file_patterns: [],
  }
  dialogError.value = ''
  splitDialog.value = true
}

/** 提交配置。 */
async function submitConfig(): Promise<void> {
  if (saving.value || !props.canWrite || !configDialog.value) return
  const datasetId = props.datasetId
  const draft = JSON.stringify(configDraft.value)
  const current = () => !disposed && props.canWrite && configDialog.value && datasetId === props.datasetId
    && draft === JSON.stringify(configDraft.value) && !saving.value
  const result = await configFormRef.value?.validate()
  if (!current() || (result && !result.valid)) return
  // 后端为 upsert 语义：同名配置直接更新默认切分。覆盖前必须显式确认，避免误覆盖既有配置。
  const existingConfig = configs.value.find(item => item.name === configDraft.value.name.trim())
  if (existingConfig) {
    const accepted = await confirm(
      t('training_core.datasetDetail.configs.overwriteConfigTitle', '配置已存在'),
      t('training_core.datasetDetail.configs.overwriteConfigBody', '已存在同名配置「{name}」（默认切分：{split}）。保存将更新该配置的默认切分设置，继续吗？', {
        name: existingConfig.name,
        split: existingConfig.default_split || '-',
      }),
      'warning',
    )
    if (!accepted || !current()) return
  }
  saving.value = true
  dialogError.value = ''
  try {
    await apiCall(
      client => client.post(trainingEndpoints.datasets.createConfig(props.datasetId), {
        name: configDraft.value.name.trim(),
        default_split: configDraft.value.default_split.trim(),
      }),
      { silent: true },
    )
    if (disposed || datasetId !== props.datasetId) return
    configDialog.value = false
    await load()
    emit('changed')
  } catch (error) {
    dialogError.value = error instanceof Error
      ? error.message
      : t('training_core.datasetDetail.configs.errors.save', '保存失败')
  } finally {
    saving.value = false
  }
}

/** 提交切分。 */
async function submitSplit(): Promise<void> {
  if (saving.value || !props.canWrite || !splitDialog.value) return
  const datasetId = props.datasetId
  const draft = JSON.stringify(splitDraft.value)
  const current = () => !disposed && props.canWrite && splitDialog.value && datasetId === props.datasetId
    && draft === JSON.stringify(splitDraft.value) && !saving.value
  const result = await splitFormRef.value?.validate()
  if (!current() || (result && !result.valid)) return
  // 后端为 upsert 语义：同配置下同名切分会被直接覆盖（版本绑定与路径模式整体替换）。
  // 覆盖是破坏性操作，提交前必须显式确认。
  const trimmedName = splitDraft.value.name.trim()
  const targetConfig = configs.value.find(item => item.id === splitConfigId.value)
  const existingSplit = targetConfig?.splits.find(item => item.name === trimmedName)
  if (existingSplit) {
    const accepted = await confirm(
      t('training_core.datasetDetail.configs.overwriteSplitTitle', '切分已存在'),
      t('training_core.datasetDetail.configs.overwriteSplitBody', '配置「{config}」下已存在同名切分「{name}」（当前：{summary}）。保存将覆盖其版本绑定与路径模式，继续吗？', {
        config: targetConfig?.name || '-',
        name: trimmedName,
        summary: splitSummary(existingSplit) || '-',
      }),
      'warning',
    )
    if (!accepted || !current()) return
  }
  saving.value = true
  dialogError.value = ''
  try {
    await apiCall(
      client => client.post(trainingEndpoints.datasets.createSplit(props.datasetId, splitConfigId.value), {
        name: splitDraft.value.name.trim(),
        version_ref: splitDraft.value.version_ref,
        file_patterns: splitDraft.value.file_patterns.map(item => item.trim()).filter(Boolean),
      }),
      { silent: true },
    )
    if (disposed || datasetId !== props.datasetId) return
    splitDialog.value = false
    await load()
    emit('changed')
  } catch (error) {
    dialogError.value = error instanceof Error
      ? error.message
      : t('training_core.datasetDetail.configs.errors.save', '保存失败')
  } finally {
    saving.value = false
  }
}

/** 打开删除确认。 */
function askDelete(config: DatasetConfigItem): void {
  pendingDelete.value = config
  deleteDialog.value = true
}

/** 确认删除配置。 */
async function confirmDelete(): Promise<void> {
  const target = pendingDelete.value
  if (!target || saving.value || !props.canWrite) return
  saving.value = true
  deletingId.value = target.id
  try {
    await apiCall(
      client => client.post(trainingEndpoints.datasets.deleteConfig(props.datasetId, target.id), {}),
      { silent: true },
    )
    deleteDialog.value = false
    await load()
    emit('changed')
  } catch (error) {
    loadError.value = error instanceof Error
      ? error.message
      : t('training_core.datasetDetail.configs.errors.delete', '删除失败')
  } finally {
    saving.value = false
    deletingId.value = ''
    pendingDelete.value = null
  }
}

onMounted(load)

defineExpose({ load })
</script>

<style scoped>
.configs-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.configs-panel__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 13px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.configs-panel__title-wrap {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.configs-panel__title {
  margin: 0;
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  color: rgb(var(--v-theme-on-surface));
}

.configs-panel__body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 20px;
}

.configs-panel__pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 19px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.74);
}

.configs-panel__pill--primary {
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
}

.configs-panel__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 40px 20px;
  border: 1px dashed rgba(var(--v-border-color), 0.22);
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.1);
  text-align: center;
  color: rgba(var(--v-theme-on-surface), 0.66);
  font-size: 13px;
}

.configs-panel__empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
}

.configs-panel__empty p {
  margin: 0;
  max-width: 500px;
  font-size: 13px;
  line-height: 1.6;
}

.configs-panel__list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.configs-card {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.configs-card__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.75));
  background: rgba(var(--v-theme-surface-variant), 0.12);
}

.configs-card__name-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.configs-card__name {
  font-weight: 600;
  font-size: 14px;
  color: rgb(var(--v-theme-on-surface));
}

.configs-card__empty {
  padding: 12px 16px;
  font-size: 12.5px;
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.configs-card__splits {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 16px;
}

.configs-split {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 13px;
}

.configs-split__name {
  display: inline-flex;
  align-items: center;
  padding: 1px 8px;
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.configs-split__meta {
  color: rgba(var(--v-theme-on-surface), 0.64);
  font-size: 12.5px;
}

.configs-card__actions {
  padding: 6px 16px 10px;
  border-top: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.55));
}

.configs-dialog {
  border-radius: 10px !important;
}

.configs-dialog__header {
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

.configs-dialog__body {
  padding: 20px !important;
}

.configs-dialog__footer {
  min-height: 52px;
  padding: 12px 20px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  gap: 8px;
}

@media (max-width: 599px) {
  .configs-panel__header {
    padding: 12px 16px;
  }

  .configs-panel__body {
    padding: 16px;
  }
}
</style>
