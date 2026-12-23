<template>
  <div class="refs-panel">
    <section class="refs-section">
      <div class="refs-section__header">
        <div class="refs-section__title-wrap">
          <v-icon size="18" color="primary">mdi-source-branch</v-icon>
          <h3 class="refs-section__title">{{ t('training_core.datasetDetail.refs.branchesTitle', '分支') }}</h3>
          <span class="refs-pill">{{ branches.length }}</span>
        </div>
        <div class="refs-section__actions">
          <v-btn
            v-if="canWrite && branches.length >= 2"
            size="small"
            variant="outlined"
            prepend-icon="mdi-source-merge"
            @click="emit('merge')"
          >{{ t('training_core.datasetDetail.actions.merge', '合并分支') }}</v-btn>
          <v-btn
            v-if="canWrite"
            size="small"
            color="primary"
            variant="tonal"
            prepend-icon="mdi-source-branch-plus"
            @click="openCreateBranch"
          >{{ t('training_core.datasetDetail.refs.newBranch', '新建分支') }}</v-btn>
        </div>
      </div>

      <div v-if="!branches.length" class="refs-empty-wrap">
        <div class="refs-empty">
          <span class="refs-empty__icon" aria-hidden="true">
            <v-icon size="20" color="primary">mdi-source-branch</v-icon>
          </span>
          <p class="refs-empty__text">{{ t('training_core.datasetDetail.refs.noBranches', '暂无分支记录') }}</p>
        </div>
      </div>
      <div v-else class="refs-list">
        <div v-for="branch in branches" :key="branch.id" class="refs-row">
          <div class="refs-row__main">
            <div class="refs-row__name-line">
              <v-icon size="16" :color="branch.is_locked ? 'warning' : 'primary'">
                {{ branch.is_locked ? 'mdi-lock-outline' : 'mdi-source-branch' }}
              </v-icon>
              <span class="refs-row__name">{{ branch.name }}</span>
              <span v-if="branch.id === defaultBranchId || branch.name === 'main'" class="refs-pill refs-pill--primary">
                {{ t('training_core.datasetDetail.refs.defaultBranch', '默认') }}
              </span>
              <span v-if="branch.is_locked" class="refs-pill refs-pill--warning">
                {{ t('training_core.datasetDetail.refs.locked', '已锁定') }}
              </span>
            </div>
            <div class="refs-row__meta">
              <span>{{ t('training_core.datasetDetail.refs.headVersion', '最新提交') }}: <strong>{{ versionLabel(branch.head_version_id) }}</strong></span>
              <span v-if="branch.created_at">· {{ formatDateTime(branch.created_at) }}</span>
            </div>
          </div>

          <div class="refs-row__actions">
            <v-btn
              size="x-small"
              variant="text"
              color="primary"
              prepend-icon="mdi-folder-open-outline"
              :disabled="!branch.head_version_id"
              @click="emit('select-branch', branch.id)"
            >{{ t('training_core.datasetDetail.refs.browseBranch', '浏览分支') }}</v-btn>
            <v-btn
              v-if="canAdmin"
              size="x-small"
              variant="text"
              :color="branch.is_locked ? 'success' : 'warning'"
              :loading="busyBranchId === branch.id"
              @click="toggleLockBranch(branch)"
            >{{ branch.is_locked ? t('training_core.datasetDetail.refs.unlock', '解锁') : t('training_core.datasetDetail.refs.lock', '锁定') }}</v-btn>
            <v-btn
              v-if="canAdmin"
              size="x-small"
              variant="text"
              color="error"
              icon="mdi-delete-outline"
              :disabled="branch.id === defaultBranchId || branch.name === 'main' || branch.is_locked || !!busyBranchId"
              :title="t('training_core.datasetList.actions.delete', '删除')"
              @click="removeBranch(branch)"
            />
          </div>
        </div>
      </div>
    </section>

    <section class="refs-section">
      <div class="refs-section__header">
        <div class="refs-section__title-wrap">
          <v-icon size="18" color="secondary">mdi-tag-outline</v-icon>
          <h3 class="refs-section__title">{{ t('training_core.datasetDetail.sections.tags', '标签') }}</h3>
          <span class="refs-pill">{{ tags.length }}</span>
        </div>
        <div class="refs-section__actions">
          <v-btn
            v-if="canWrite && versions.length"
            size="small"
            color="primary"
            variant="tonal"
            prepend-icon="mdi-tag-plus-outline"
            @click="openCreateTag"
          >{{ t('training_core.datasetDetail.refs.newTag', '新建标签') }}</v-btn>
        </div>
      </div>

      <div v-if="!tags.length" class="refs-empty-wrap">
        <div class="refs-empty">
          <span class="refs-empty__icon" aria-hidden="true">
            <v-icon size="20" color="secondary">mdi-tag-outline</v-icon>
          </span>
          <p class="refs-empty__text">{{ t('training_core.datasetTags.empty', '暂无标签') }}</p>
        </div>
      </div>
      <div v-else class="refs-list">
        <div v-for="tag in tags" :key="tag.id" class="refs-row">
          <div class="refs-row__main">
            <div class="refs-row__name-line">
              <v-icon size="16" color="secondary">mdi-tag</v-icon>
              <span class="refs-row__name">{{ tag.name }}</span>
              <span class="refs-pill refs-pill--outline">{{ versionLabel(tag.version_id) }}</span>
              <span v-if="tag.is_locked" class="refs-pill refs-pill--warning">
                {{ t('training_core.datasetDetail.refs.locked', '已锁定') }}
              </span>
            </div>
            <div class="refs-row__meta">
              <span v-if="tag.message">{{ tag.message }} · </span>
              <span>{{ formatDateTime(tag.created_at) }}</span>
            </div>
          </div>

          <div class="refs-row__actions">
            <v-btn
              size="x-small"
              variant="text"
              color="primary"
              prepend-icon="mdi-folder-open-outline"
              :disabled="!tag.version_id"
              @click="emit('browse-version', tag.version_id)"
            >{{ t('training_core.datasetVersionHistory.actions.browseFiles', '浏览文件') }}</v-btn>
            <v-btn
              v-if="canAdmin"
              size="x-small"
              variant="text"
              color="error"
              icon="mdi-delete-outline"
              :disabled="tag.is_locked || !!busyTagId"
              :title="t('training_core.datasetList.actions.delete', '删除')"
              @click="removeTag(tag)"
            />
          </div>
        </div>
      </div>
    </section>

    <v-dialog v-model="branchDialog" max-width="460">
      <v-card class="refs-dialog">
        <v-card-title class="refs-dialog__header">
          <span>{{ t('training_core.datasetDetail.refs.newBranch', '新建分支') }}</span>
          <v-btn icon="mdi-close" size="x-small" variant="text" @click="branchDialog = false" />
        </v-card-title>
        <v-card-text class="refs-dialog__body">
          <div class="refs-field">
            <label for="dataset-new-branch-name">
              {{ t('training_core.datasetDetail.refs.branchName', '分支名称') }} <span class="text-error">*</span>
            </label>
            <v-text-field
              id="dataset-new-branch-name"
              v-model="branchForm.name"
              variant="outlined"
              density="comfortable"
              placeholder="exp/cleaned-v2"
              hide-details="auto"
              autofocus
            />
          </div>
          <div v-if="versionOptions.length" class="refs-field mt-3">
            <label for="dataset-new-branch-base">{{ t('training_core.datasetDetail.refs.baseVersion', '基于版本') }}</label>
            <v-select
              id="dataset-new-branch-base"
              v-model="branchForm.parentVersionId"
              :items="versionOptions"
              item-title="title"
              item-value="value"
              variant="outlined"
              density="comfortable"
              clearable
              hide-details
            />
          </div>
        </v-card-text>
        <v-card-actions class="refs-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="branchDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="creatingBranch" :disabled="!branchForm.name.trim()" @click="submitCreateBranch">
            {{ t('training_core.common.actions.confirm', '确认创建') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="tagDialog" max-width="460">
      <v-card class="refs-dialog">
        <v-card-title class="refs-dialog__header">
          <span>{{ t('training_core.datasetDetail.refs.newTag', '新建标签') }}</span>
          <v-btn icon="mdi-close" size="x-small" variant="text" @click="tagDialog = false" />
        </v-card-title>
        <v-card-text class="refs-dialog__body">
          <div class="refs-field">
            <label for="dataset-new-tag-name">
              {{ t('training_core.datasetDetail.refs.tagName', '标签名称') }} <span class="text-error">*</span>
            </label>
            <v-text-field
              id="dataset-new-tag-name"
              v-model="tagForm.name"
              variant="outlined"
              density="comfortable"
              placeholder="release-2026.11"
              hide-details="auto"
              autofocus
            />
          </div>
          <div class="refs-field mt-3">
            <label for="dataset-new-tag-version">
              {{ t('training_core.datasetDetail.refs.targetVersion', '目标版本') }} <span class="text-error">*</span>
            </label>
            <v-select
              id="dataset-new-tag-version"
              v-model="tagForm.versionId"
              :items="versionOptions"
              item-title="title"
              item-value="value"
              variant="outlined"
              density="comfortable"
              hide-details
            />
          </div>
          <div class="refs-field mt-3">
            <label for="dataset-new-tag-message">{{ t('training_core.datasetDetail.refs.tagMessage', '说明') }}</label>
            <v-text-field
              id="dataset-new-tag-message"
              v-model="tagForm.message"
              variant="outlined"
              density="comfortable"
              hide-details
            />
          </div>
          <v-switch
            v-model="tagForm.isLocked"
            color="warning"
            density="compact"
            hide-details
            class="mt-3"
            :label="t('training_core.datasetDetail.refs.lockTag', '锁定标签（防止误删）')"
          />
        </v-card-text>
        <v-card-actions class="refs-dialog__footer">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" @click="tagDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="creatingTag" :disabled="!tagForm.name.trim() || !tagForm.versionId" @click="submitCreateTag">
            {{ t('training_core.common.actions.confirm', '确认创建') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatDateTime } from '../composables/useFormatting.ts'

interface BranchRow {
  id: string
  name: string
  head_version_id?: string | null
  is_locked?: boolean
  created_at?: string | null
}

interface TagRow {
  id: string
  version_id: string
  name: string
  message?: string
  is_locked?: boolean
  created_at?: string | null
}

interface VersionRow {
  id: string
  version: string
}

import { useDeleteApproval } from '../composables/useDeleteApproval.ts'

const approval = useDeleteApproval()
interface DeleteResult {
  deleted?: boolean
  state?: string
}

const props = withDefaults(defineProps<{
  datasetId: string
  defaultBranchId?: string
  branches: BranchRow[]
  tags: TagRow[]
  versions: VersionRow[]
  canWrite?: boolean
  canAdmin?: boolean
}>(), {
  defaultBranchId: '',
  canWrite: false,
  canAdmin: false,
})

const emit = defineEmits<{
  changed: []
  merge: []
  'select-branch': [branchId: string]
  'browse-version': [versionId: string]
}>()

const { apiCall, confirm, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()

const branchDialog = ref(false)
const tagDialog = ref(false)
const creatingBranch = ref(false)
const creatingTag = ref(false)
const busyBranchId = ref('')
const busyTagId = ref('')
let disposed = false
onBeforeUnmount(() => { disposed = true })

const branchForm = reactive({ name: '', parentVersionId: '' })
const tagForm = reactive({ name: '', versionId: '', message: '', isLocked: false })

const versionOptions = computed(() => props.versions.map(v => ({ title: v.version, value: v.id })))

function versionLabel(versionId: string | null | undefined): string {
  if (!versionId) return t('training_core.common.empty', '-')
  return props.versions.find(item => item.id === versionId)?.version || versionId.slice(0, 8)
}

function openCreateBranch(): void {
  branchForm.name = ''
  branchForm.parentVersionId = props.versions[0]?.id || ''
  branchDialog.value = true
}

function openCreateTag(): void {
  tagForm.name = ''
  tagForm.versionId = props.versions[0]?.id || ''
  tagForm.message = ''
  tagForm.isLocked = false
  tagDialog.value = true
}

async function submitCreateBranch(): Promise<void> {
  if (!branchForm.name.trim() || creatingBranch.value) return
  creatingBranch.value = true
  try {
    await apiCall(c => c.post(trainingEndpoints.datasets.createBranch(props.datasetId), {
      name: branchForm.name.trim(),
      parent_version_id: branchForm.parentVersionId || null,
    }))
    showSuccess(t('training_core.datasetDetail.refs.branchCreated', '分支已创建'))
    branchDialog.value = false
    emit('changed')
  } finally {
    creatingBranch.value = false
  }
}

async function toggleLockBranch(branch: BranchRow): Promise<void> {
  if (busyBranchId.value) return
  busyBranchId.value = branch.id
  try {
    const nextLocked = !branch.is_locked
    await apiCall(c => c.post(trainingEndpoints.datasets.lockBranch(props.datasetId, branch.id), { locked: nextLocked }))
    showSuccess(nextLocked
      ? t('training_core.datasetDetail.refs.branchLocked', '分支已锁定')
      : t('training_core.datasetDetail.refs.branchUnlocked', '分支已解锁'))
    emit('changed')
  } finally {
    busyBranchId.value = ''
  }
}

async function removeBranch(branch: BranchRow): Promise<void> {
  if (!props.canAdmin || busyBranchId.value || branch.is_locked) return
  const datasetId = props.datasetId
  busyBranchId.value = branch.id
  try {
    const accepted = await confirm(
      t('training_core.datasetDetail.refs.deleteBranchTitle', '删除分支'),
      t('training_core.datasetDetail.refs.deleteBranchConfirm', '确认删除分支 “{name}”？不可恢复，版本事实本身保留。', { name: branch.name }),
      'warning',
    )
    if (!accepted || disposed || datasetId !== props.datasetId || !props.canAdmin
      || !props.branches.some(item => item.id === branch.id && !item.is_locked)) return
    const result = await apiCall<DeleteResult>(c => c.post(trainingEndpoints.datasets.deleteBranch(props.datasetId, branch.id), approval.payload('Branch:' + branch.id)))
    if (disposed || datasetId !== props.datasetId) return
    if (!await approval.completed('Branch:' + branch.id, result, () => !disposed && datasetId === props.datasetId) || disposed || datasetId !== props.datasetId) return
    showSuccess(t('training_core.datasetDetail.refs.branchDeleted', '分支已删除'))
    emit('changed')
  } finally {
    busyBranchId.value = ''
  }
}

async function submitCreateTag(): Promise<void> {
  if (!tagForm.name.trim() || !tagForm.versionId || creatingTag.value) return
  creatingTag.value = true
  try {
    await apiCall(c => c.post(trainingEndpoints.datasets.createTag(props.datasetId), {
      name: tagForm.name.trim(),
      version_id: tagForm.versionId,
      message: tagForm.message.trim(),
      is_locked: tagForm.isLocked,
    }))
    showSuccess(t('training_core.datasetDetail.refs.tagCreated', '标签已创建'))
    tagDialog.value = false
    emit('changed')
  } finally {
    creatingTag.value = false
  }
}

async function removeTag(tag: TagRow): Promise<void> {
  if (!props.canAdmin || busyTagId.value || tag.is_locked) return
  const datasetId = props.datasetId
  busyTagId.value = tag.id
  try {
    const accepted = await confirm(
      t('training_core.datasetDetail.refs.deleteTagTitle', '删除标签'),
      t('training_core.datasetDetail.refs.deleteTagConfirm', '确认删除标签 “{name}”？', { name: tag.name }),
      'warning',
    )
    if (!accepted || disposed || datasetId !== props.datasetId || !props.canAdmin
      || !props.tags.some(item => item.id === tag.id && !item.is_locked)) return
    const result = await apiCall<DeleteResult>(c => c.post(trainingEndpoints.datasets.deleteTag(props.datasetId, tag.id), approval.payload('Tag:' + tag.id)))
    if (disposed || datasetId !== props.datasetId) return
    if (!await approval.completed('Tag:' + tag.id, result, () => !disposed && datasetId === props.datasetId) || disposed || datasetId !== props.datasetId) return
    showSuccess(t('training_core.datasetDetail.refs.tagDeleted', '标签已删除'))
    emit('changed')
  } finally {
    busyTagId.value = ''
  }
}
</script>

<style scoped>
.refs-panel {
  display: grid;
  gap: 16px;
}

.refs-section {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.refs-section__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 13px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.refs-section__title-wrap {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.refs-section__title {
  margin: 0;
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  color: rgb(var(--v-theme-on-surface));
}

.refs-section__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.refs-empty-wrap {
  padding: 20px;
}

.refs-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 36px 20px;
  border: 1px dashed rgba(var(--v-border-color), 0.22);
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.1);
  text-align: center;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.refs-empty__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.08);
}

.refs-empty__text {
  margin: 0;
  line-height: 1.5;
}

.refs-list {
  display: flex;
  flex-direction: column;
}

.refs-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding: 13px 20px;
}

.refs-row:hover {
  background: rgba(var(--v-theme-primary), 0.03);
}

.refs-row + .refs-row {
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.1));
}

.refs-row__main {
  min-width: 0;
}

.refs-row__name-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.refs-row__name {
  font-weight: 600;
  font-size: 13.5px;
}

.refs-pill {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.78);
  font-size: 11px;
  font-weight: 600;
}

.refs-pill--primary {
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
}

.refs-pill--warning {
  background: rgba(var(--v-theme-warning), 0.16);
  color: rgb(var(--v-theme-warning));
}

.refs-pill--outline {
  background: transparent;
  border: 1px solid rgba(var(--v-theme-primary), 0.45);
  color: rgb(var(--v-theme-primary));
}

.refs-row__meta {
  margin-top: 3px;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  overflow-wrap: anywhere;
}

.refs-row__actions {
  display: flex;
  align-items: center;
  gap: 4px;
}

.refs-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.refs-field label {
  font-size: 13px;
  font-weight: 600;
}

.refs-dialog {
  border-radius: 10px !important;
}

.refs-dialog__header {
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

.refs-dialog__body {
  padding: 20px !important;
}

.refs-dialog__footer {
  min-height: 52px;
  padding: 12px 20px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  gap: 8px;
}

@media (max-width: 599px) {
  .refs-section__header {
    padding: 12px 16px;
  }

  .refs-empty-wrap {
    padding: 16px;
  }

  .refs-row {
    padding: 12px 16px;
  }
}
</style>
