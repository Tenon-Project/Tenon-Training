<template>
  <section class="code-commit-list">
    <header class="code-commit-list__header">
      <div class="code-commit-list__title">
        <v-icon icon="mdi-history" size="16" aria-hidden="true" />
        <h3>{{ t('training_core.codeWorkspace.commit.title') }}</h3>
        <span class="code-commit-list__count">{{ commits.length }}</span>
      </div>
      <div class="code-commit-list__tools">
        <v-text-field
          v-if="commits.length > 2"
          v-model="filterQuery"
          class="code-commit-list__search"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.codeWorkspace.commit.searchPlaceholder')"
        />
        <v-btn
          icon="mdi-refresh"
          size="x-small"
          variant="text"
          :loading="loading"
          :aria-label="t('training_core.codeWorkspace.actions.refresh')"
          :title="t('training_core.codeWorkspace.actions.refresh')"
          @click="emit('refresh')"
        />
        <v-btn
          v-if="closable"
          class="code-commit-list__back-btn"
          size="small"
          variant="tonal"
          color="primary"
          rounded="lg"
          prepend-icon="mdi-folder-outline"
          @click="emit('close')"
        >
          {{ t('training_core.codeWorkspace.actions.backToFiles', '返回目录') }}
        </v-btn>
      </div>
    </header>

    <v-alert v-if="errorMessage" type="warning" variant="tonal" density="compact" class="ma-3" role="alert">
      <div class="code-commit-list__alert">
        <span>{{ errorMessage }}</span>
        <v-btn size="small" variant="text" @click="emit('refresh')">{{ t('training_core.codeWorkspace.actions.retry') }}</v-btn>
      </div>
    </v-alert>

    <div v-else-if="loading && !commits.length" class="code-commit-list__state">
      <v-progress-linear indeterminate height="2" color="primary" />
      <span>{{ t('training_core.codeWorkspace.state.loading') }}</span>
    </div>

    <div v-else-if="!commits.length" class="code-commit-list__state">
      <v-icon icon="mdi-history" size="28" aria-hidden="true" />
      <span>{{ t('training_core.codeWorkspace.commit.empty') }}</span>
    </div>

    <div v-else-if="!filteredCommits.length" class="code-commit-list__state">
      <v-icon icon="mdi-magnify-close" size="28" aria-hidden="true" />
      <span>{{ t('training_core.codeWorkspace.commit.emptyFilter', '没有匹配的提交记录') }}</span>
      <v-btn size="small" variant="text" @click="filterQuery = ''">
        {{ t('training_core.codeWorkspace.files.clearFilter', '清除筛选') }}
      </v-btn>
    </div>

    <ul v-else class="code-commit-list__items" role="listbox" :aria-label="t('training_core.codeWorkspace.commit.title')">
      <li
        v-for="item in filteredCommits"
        :key="item.sha"
        class="code-commit-list__item"
        :class="{ 'code-commit-list__item--selected': item.sha === selectedCommit }"
      >
        <div class="code-commit-list__row">
          <button
            type="button"
            class="code-commit-list__select"
            role="option"
            :aria-selected="item.sha === selectedCommit"
            @click="emit('select', item.sha)"
          >
            <div class="code-commit-list__subject-row">
              <span class="code-commit-list__subject" :title="item.subject">
                {{ item.subject || t('training_core.codeWorkspace.commit.noSubject') }}
              </span>
              <span v-if="item.sha === commits[0]?.sha" class="code-commit-list__badge code-commit-list__badge--latest">
                {{ t('training_core.codeWorkspace.commit.latestBadge', '最新') }}
              </span>
              <span v-if="item.sha === selectedCommit" class="code-commit-list__badge code-commit-list__badge--current">
                {{ t('training_core.codeWorkspace.commit.currentBadge', '当前浏览') }}
              </span>
            </div>
            <p v-if="commitBody(item)" class="code-commit-list__body">{{ commitBody(item) }}</p>
            <div class="code-commit-list__meta">
              <PluginUserAvatar v-if="item.author_kind === 'user'" :size="18" :seed="item.author_name" :src="item.author_avatar || ''" :alt="item.author_name" />
              <span v-else class="code-commit-list__avatar" aria-hidden="true">{{ item.author_kind === 'system' ? 'S' : authorInitial(item.author_name) }}</span>
              <span class="code-commit-list__author" :title="item.author_kind === 'system' ? authorLabel(item) : item.author_name || undefined">
                {{ authorLabel(item) }}
              </span>
              <span aria-hidden="true">·</span>
              <time class="code-commit-list__time">
                {{ item.committed_at ? formatTime(item.committed_at) : t('training_core.common.empty') }}
              </time>
            </div>
          </button>
          <button
            type="button"
            class="code-commit-list__sha-btn"
            :class="{ 'code-commit-list__sha-btn--copied': copiedSha === item.sha }"
            :title="t('training_core.codeWorkspace.actions.copySha', '复制完整提交 SHA')"
            @click="copySha(item.sha)"
          >
            <code class="code-commit-list__sha">{{ item.short_sha }}</code>
            <v-icon :icon="copiedSha === item.sha ? 'mdi-check' : 'mdi-content-copy'" size="12" aria-hidden="true" />
          </button>
        </div>
      </li>
    </ul>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { PluginUserAvatar } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { useTrainingApi } from '../../composables/useTrainingApi.ts'
import { formatTime } from '../../composables/useFormatting.ts'
import type { CodeCommit } from '../../composables/codeDeliveryParsers.ts'

const props = withDefaults(defineProps<{
  commits: CodeCommit[]
  selectedCommit: string
  loading?: boolean
  errorMessage?: string
  closable?: boolean
}>(), {
  loading: false,
  errorMessage: '',
  closable: false,
})

const emit = defineEmits<{
  select: [sha: string]
  refresh: []
  close: []
}>()

const { t } = useTrainingI18n()
const { showSuccess } = useTrainingApi()
const filterQuery = ref('')
const copiedSha = ref('')
let copyTimer: ReturnType<typeof setTimeout> | null = null

const filteredCommits = computed(() => {
  const q = (filterQuery.value || '').trim().toLowerCase()
  if (!q) return props.commits
  return props.commits.filter(item =>
    item.subject.toLowerCase().includes(q)
    || item.short_sha.toLowerCase().includes(q)
    || item.sha.toLowerCase().includes(q)
    || item.author_name.toLowerCase().includes(q)
    || authorLabel(item).toLowerCase().includes(q),
  )
})

function authorLabel(item: CodeCommit): string {
  return item.author_kind === 'system' ? t('training_core.codeWorkspace.commit.systemAuthor', '系统') : item.author_name || t('training_core.common.empty')
}

function authorInitial(name: string | undefined): string {
  const trimmed = (name || '').trim()
  return (trimmed[0] || 'G').toUpperCase()
}

function commitBody(item: CodeCommit): string {
  if (!item.message) return ''
  const lines = item.message.replace(/\r\n?/g, '\n').split('\n')
  return lines.slice(1).join('\n').trim()
}

async function copySha(sha: string): Promise<void> {
  if (!sha || typeof navigator === 'undefined' || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(sha)
    copiedSha.value = sha
    showSuccess(t('training_core.codeWorkspace.actions.shaCopied', '已复制提交 SHA'))
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copiedSha.value = '' }, 1800)
  } catch {
    // clipboard unavailable
  }
}

onBeforeUnmount(() => {
  if (copyTimer) clearTimeout(copyTimer)
})
</script>

<style scoped>
.code-commit-list {
  display: flex;
  flex-direction: column;
  min-width: 0;
  background: rgb(var(--v-theme-surface));
}

.code-commit-list__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  min-height: 46px;
  padding: 8px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
}

.code-commit-list__title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.code-commit-list__title h3 {
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.code-commit-list__count {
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

.code-commit-list__tools {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.code-commit-list__search {
  width: 220px;
}

.code-commit-list__search :deep(.v-field) {
  border-radius: 6px;
  background: rgb(var(--v-theme-surface));
  font-size: 12.5px;
}

.code-commit-list__search :deep(.v-field__input) {
  min-height: 30px;
  padding-top: 3px;
  padding-bottom: 3px;
}

.code-commit-list__back-btn {
  height: 30px !important;
  font-size: 12.5px;
  font-weight: 550;
}

.code-commit-list__alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.code-commit-list__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  min-height: 180px;
  padding: 24px 16px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: 13px;
  text-align: center;
}

.code-commit-list__items {
  list-style: none;
  margin: 0;
  padding: 0;
}

.code-commit-list__item {
  border-left: 3px solid transparent;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.code-commit-list__item + .code-commit-list__item {
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.1));
}

.code-commit-list__item:hover {
  background: rgba(var(--v-theme-on-surface), 0.035);
}

.code-commit-list__item--selected {
  border-left-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.055);
}

.code-commit-list__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 16px;
}

.code-commit-list__select {
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex: 1 1 auto;
  min-width: 0;
  padding: 2px 0;
  border: 0;
  background: transparent;
  text-align: left;
  cursor: pointer;
}

.code-commit-list__subject-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
}

.code-commit-list__subject {
  color: rgb(var(--v-theme-on-surface));
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.35;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}

.code-commit-list__select:hover .code-commit-list__subject {
  color: rgb(var(--v-theme-primary));
}

.code-commit-list__badge {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  white-space: nowrap;
}

.code-commit-list__badge--latest {
  background: rgba(var(--v-theme-success), 0.14);
  color: rgb(var(--v-theme-success));
}

.code-commit-list__badge--current {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}

.code-commit-list__body {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.65);
  font-size: 12px;
  line-height: 1.45;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}

.code-commit-list__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: 12px;
}

.code-commit-list__avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
  font-size: 10px;
  font-weight: 700;
  flex-shrink: 0;
}

.code-commit-list__author {
  font-weight: 500;
  color: rgba(var(--v-theme-on-surface), 0.78);
}

.code-commit-list__time {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}

.code-commit-list__sha-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
  height: 26px;
  padding: 0 8px;
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.04);
  color: rgb(var(--v-theme-primary));
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.code-commit-list__sha-btn:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
  background: rgba(var(--v-theme-primary), 0.1);
}

.code-commit-list__sha-btn--copied {
  border-color: rgba(var(--v-theme-success), 0.5);
  background: rgba(var(--v-theme-success), 0.1);
  color: rgb(var(--v-theme-success));
}

.code-commit-list__sha {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-weight: 600;
  color: inherit;
}

.code-commit-list__item--selected .code-commit-list__sha-btn {
  border-color: rgba(var(--v-theme-primary), 0.35);
  background: rgba(var(--v-theme-primary), 0.12);
}

@media (max-width: 600px) {
  .code-commit-list__search {
    width: 100%;
  }

  .code-commit-list__row {
    align-items: flex-start;
    padding: 10px 12px;
  }
}
</style>
