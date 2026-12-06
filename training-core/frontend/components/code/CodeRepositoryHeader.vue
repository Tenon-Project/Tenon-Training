<template>
  <header class="code-repository-header">
    <div class="code-repository-header__left">
      <span class="code-repository-header__repo-name" :title="repositoryName">
        <v-icon icon="mdi-source-repository" size="16" aria-hidden="true" />
        <strong>{{ repositoryName }}</strong>
      </span>

      <span v-if="branches.length" class="code-repository-header__divider" aria-hidden="true" />

      <div v-if="branches.length" class="code-repository-header__branch-wrap">
        <v-select
          class="code-repository-header__branch"
          :model-value="selectedBranch"
          :items="branchOptions"
          :aria-label="t('training_core.codeWorkspace.fields.branch')"
          prepend-inner-icon="mdi-source-branch"
          variant="outlined"
          density="compact"
          hide-details
          :loading="branchesLoading"
          @update:model-value="onBranchChange"
        />
      </div>

      <span v-if="branches.length" class="code-repository-header__meta">
        <span>{{ t('training_core.codeWorkspace.fields.branchesCount', '{count} 个分支', { count: branches.length }) }}</span>
      </span>

      <v-chip v-if="syncing" size="x-small" variant="tonal" color="info">
        {{ t('training_core.codeWorkspace.status.provisioning') }}
      </v-chip>
    </div>

    <div class="code-repository-header__actions">
      <button
        v-if="cloneUrl"
        type="button"
        class="code-repository-header__clone"
        :class="{ 'code-repository-header__clone--copied': copied }"
        :title="cloneUrl"
        :aria-label="t('training_core.codeWorkspace.actions.copyCloneUrl')"
        @click="copyCloneUrl"
      >
        <span class="code-repository-header__clone-proto">{{ cloneProtocol }}</span>
        <span class="code-repository-header__clone-sep" aria-hidden="true" />
        <v-icon :icon="copied ? 'mdi-check' : 'mdi-content-copy'" size="14" aria-hidden="true" />
      </button>

      <v-btn
        v-if="showCredentialEntry"
        class="code-repository-header__secondary-btn"
        variant="outlined"
        size="small"
        rounded="lg"
        prepend-icon="mdi-key-chain"
        :data-test="'code-credentials-entry'"
        @click="emit('openCredentials')"
      >
        {{ t('training_core.codeWorkspace.actions.manageCredentials', '访问凭据') }}
      </v-btn>

      <v-btn
        v-if="canPublish"
        class="code-repository-header__secondary-btn"
        variant="outlined"
        size="small"
        rounded="lg"
        prepend-icon="mdi-tag-plus-outline"
        :loading="publishing === selectedCommit"
        :disabled="!selectedCommit || Boolean(publishing)"
        @click="emit('publish', selectedCommit)"
      >
        {{ t('training_core.codeWorkspace.actions.publishVersion') }}
      </v-btn>

      <v-btn
        v-if="canOpenEditor"
        class="code-repository-header__primary-btn"
        color="primary"
        variant="flat"
        size="small"
        rounded="lg"
        prepend-icon="mdi-code-tags"
        :loading="openingEditor"
        :disabled="openingEditor || syncing"
        @click="emit('edit')"
      >
        {{ t('training_core.codeWorkspace.actions.edit') }}
      </v-btn>
    </div>
  </header>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { useTrainingApi } from '../../composables/useTrainingApi.ts'
import type { CodeBranch, CodeCommit, CodeRepository } from '../../composables/codeDeliveryParsers.ts'
import { repositoryName as repositoryDisplayName } from '../../composables/repositoryPresentation.ts'

interface SelectOption { title: string; value: string }

const props = withDefaults(defineProps<{
  repository: CodeRepository | null
  branches: CodeBranch[]
  commits: CodeCommit[]
  selectedBranch: string
  selectedCommit: string
  selectedCommitRow?: CodeCommit | null
  branchesLoading?: boolean
  commitsLoading?: boolean
  canOpenEditor?: boolean
  canPublish?: boolean
  publishing?: string
  openingEditor?: boolean
  showCredentialEntry?: boolean
}>(), {
  selectedCommitRow: null,
  branchesLoading: false,
  commitsLoading: false,
  canOpenEditor: false,
  canPublish: false,
  publishing: '',
  openingEditor: false,
  showCredentialEntry: false,
})

const emit = defineEmits<{
  selectBranch: [branch: string]
  selectCommit: [sha: string]
  edit: []
  publish: [commit: string]
  openCredentials: []
}>()

const { t } = useTrainingI18n()
const { showSuccess } = useTrainingApi()
const copied = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null

const repositoryName = computed(() =>
  repositoryDisplayName(props.repository?.url || '') || t('training_core.codeWorkspace.fields.repository'),
)
const cloneUrl = computed(() => (props.repository?.url || '').trim())
const cloneProtocol = computed(() => {
  const url = cloneUrl.value.toLowerCase()
  if (url.startsWith('ssh://') || url.startsWith('git@')) return 'SSH'
  if (url.startsWith('https://')) return 'HTTPS'
  if (url.startsWith('http://')) return 'HTTP'
  return 'Git'
})
const syncing = computed(() => props.repository?.status === 'provisioning')

const branchOptions = computed<SelectOption[]>(() =>
  props.branches.map(branch => ({ title: branch.name, value: branch.name })),
)

function onBranchChange(value: string | null): void {
  if (value) emit('selectBranch', value)
}

async function copyCloneUrl(): Promise<void> {
  if (!cloneUrl.value || typeof navigator === 'undefined' || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(cloneUrl.value)
    copied.value = true
    showSuccess(t('training_core.codeWorkspace.actions.cloneUrlCopied'))
    if (copiedTimer) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copied.value = false }, 1800)
  } catch {
    // clipboard unavailable
  }
}

onBeforeUnmount(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})
</script>

<style scoped>
.code-repository-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
}

.code-repository-header__left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 10px;
  min-width: 0;
}

.code-repository-header__repo-name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  height: 32px;
  padding: 0 10px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: rgba(var(--v-theme-surface-variant), 0.28);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 13px;
}

.code-repository-header__repo-name strong {
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.code-repository-header__divider {
  width: 1px;
  height: 16px;
  background: rgba(var(--v-border-color), 0.22);
}

.code-repository-header__branch-wrap {
  min-width: 124px;
  max-width: 220px;
}

.code-repository-header__branch :deep(.v-field) {
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  font-size: 13px;
  font-weight: 500;
}

.code-repository-header__branch :deep(.v-field__input) {
  min-height: 32px;
  padding-top: 4px;
  padding-bottom: 4px;
}

.code-repository-header__branch :deep(.v-field__outline) {
  --v-field-border-opacity: 0.22;
}

.code-repository-header__meta {
  display: inline-flex;
  align-items: center;
  padding: 0 6px;
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.code-repository-header__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.code-repository-header__clone {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 32px;
  padding: 0 10px;
  border: 1px solid rgba(var(--v-border-color), 0.22);
  border-radius: var(--sm-radius, 8px);
  background: rgba(var(--v-theme-surface-variant), 0.22);
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 12px;
  font-weight: 600;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  cursor: pointer;
  transition: border-color 120ms ease, color 120ms ease, background-color 120ms ease;
}

.code-repository-header__clone:hover {
  border-color: rgba(var(--v-theme-primary), 0.48);
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.08);
}

.code-repository-header__clone--copied {
  border-color: rgba(var(--v-theme-success), 0.55);
  color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.08);
}

.code-repository-header__clone-sep {
  width: 1px;
  height: 12px;
  background: rgba(var(--v-border-color), 0.24);
}

.code-repository-header__secondary-btn,
.code-repository-header__primary-btn {
  height: 32px !important;
  min-height: 32px;
  padding-inline: 12px !important;
  font-size: 12.5px;
  font-weight: 550;
}

.code-repository-header__secondary-btn {
  border-color: rgba(var(--v-border-color), 0.22) !important;
  background: rgba(var(--v-theme-surface-variant), 0.18);
  color: rgba(var(--v-theme-on-surface), 0.88) !important;
}

.code-repository-header__secondary-btn:hover {
  border-color: rgba(var(--v-theme-primary), 0.45) !important;
  background: rgba(var(--v-theme-primary), 0.06);
  color: rgb(var(--v-theme-on-surface)) !important;
}

.code-repository-header__primary-btn {
  font-weight: 600;
}

@media (max-width: 600px) {
  .code-repository-header__divider {
    display: none;
  }

  .code-repository-header__branch-wrap {
    flex: 1 1 100%;
    max-width: none;
  }

  .code-repository-header__actions {
    width: 100%;
  }
}
</style>
