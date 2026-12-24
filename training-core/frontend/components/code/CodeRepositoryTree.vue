<template>
  <aside class="repo-tree" :class="{ 'repo-tree--search': searchOnly }" :aria-label="searchOnly ? t('training_core.codeWorkspace.add.goToFile', '转到文件') : t('training_core.codeWorkspace.files.sidebar', '文件树')">
    <header v-if="!searchOnly" class="repo-tree__header">
      <h3>{{ t('training_core.codeWorkspace.files.title', '文件') }}</h3>
      <button class="repo-tree__toggle" type="button" :aria-controls="treeId" :aria-expanded="mobileOpen" @click="mobileOpen = !mobileOpen">
        <v-icon :icon="mobileOpen ? 'mdi-chevron-up' : 'mdi-chevron-down'" size="18" aria-hidden="true" />
        {{ mobileOpen ? t('training_core.codeWorkspace.tree.collapse', '收起') : t('training_core.codeWorkspace.tree.expand', '展开') }}
      </button>
    </header>
    <div :id="treeId" class="repo-tree__body" :class="{ 'repo-tree__body--open': mobileOpen }">
      <v-select v-if="!searchOnly && repositories && repositories.length > 1" class="repo-tree__repository"
        :model-value="repositoryId" :items="repositories" :aria-label="t('training_core.codeWorkspace.fields.repository', '仓库')"
        prepend-inner-icon="mdi-source-repository" variant="outlined" density="compact" hide-details
        :disabled="loading" @update:model-value="value => value && emit('selectRepository', value)"
      />
      <v-select v-if="!searchOnly && !hideBranch"
        :model-value="branch" :items="branches.map(item => ({ title: item.name, value: item.name }))"
        :aria-label="t('training_core.codeWorkspace.fields.branch', '分支')"
        prepend-inner-icon="mdi-source-branch" variant="outlined" density="compact" hide-details
        :disabled="loading" :loading="loading" @update:model-value="onBranch"
      />
      <v-text-field
        ref="searchField" v-model="query" :disabled="!commit || loading || !Object.hasOwn(trees, '')" prepend-inner-icon="mdi-magnify" append-inner-icon="mdi-arrow-right" maxlength="128" variant="outlined" density="compact" hide-details
        :aria-label="t('training_core.codeWorkspace.tree.filter', '搜索仓库文件')"
        :placeholder="t('training_core.codeWorkspace.tree.filter', '搜索仓库文件')" clearable @click:append-inner="submitSearch()" @keydown.enter.prevent="submitSearch()"
      />
      <nav v-if="!searchOnly || activeQuery" :aria-label="t('training_core.codeWorkspace.files.sidebar', '文件树')" class="repo-tree__nav">
        <v-progress-linear v-if="searchLoading || (loading && !rows.length)" indeterminate height="2" />
        <ul role="list" class="repo-tree__items">
          <li v-for="{ entry, depth } in rows" :key="entry.path">
            <button
              type="button" class="repo-tree__row"
              :class="{ 'repo-tree__row--active': entry.path === selectedPath }"
              :style="{ paddingInlineStart: `${8 + Math.min(depth, 12) * 14}px` }"
              :title="entry.path" :aria-current="entry.path === selectedPath ? 'location' : undefined"
              :aria-expanded="entry.kind === 'directory' ? isExpanded(entry.path) : undefined"
              @click="activate(entry)"
            >
              <v-icon v-if="entry.kind === 'directory'" :icon="isExpanded(entry.path) ? 'mdi-chevron-down' : 'mdi-chevron-right'" size="14" aria-hidden="true" />
              <span v-else class="repo-tree__spacer" />
              <v-icon :icon="entry.kind === 'directory' ? (isExpanded(entry.path) ? 'mdi-folder-open-outline' : 'mdi-folder-outline') : 'mdi-file-outline'" size="19" aria-hidden="true" class="repo-tree__icon" />
              <span class="repo-tree__name">{{ activeQuery ? entry.path : entry.name }}</span>
              <v-progress-circular v-if="loadingPaths.includes(entry.path)" size="12" width="2" indeterminate />
            </button>
            <button v-if="errorPaths.includes(entry.path) && isExpanded(entry.path)" class="repo-tree__retry" type="button" @click="emit('loadDirectory', entry.path)">
              {{ t('training_core.codeWorkspace.actions.retry', '重试') }}
            </button>
          </li>
        </ul>
        <p v-if="searchError" class="repo-tree__empty" role="alert">{{ t('training_core.codeWorkspace.tree.searchFailed', '搜索失败，请重试') }}</p>
        <p v-else-if="!searchLoading && !loading && !rows.length && !searchTruncated && (activeQuery || Object.hasOwn(trees, ''))" class="repo-tree__empty">{{ t('training_core.codeWorkspace.files.emptyFilter', '没有匹配的文件') }}</p>
        <button v-if="nextPage && !searchLoading" class="repo-tree__retry" type="button" @click="submitSearch(nextPage)">{{ t('training_core.codeWorkspace.tree.moreSearch', '继续搜索') }}</button>
        <p v-if="searchTruncated && !nextPage && !searchLoading" class="repo-tree__empty">{{ t('training_core.codeWorkspace.tree.searchLimit', '已达到搜索上限，结果可能不完整。') }}</p>
      </nav>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import type { CodeBranch, CodeTreeEntry } from '../../composables/codeDeliveryParsers.ts'

const props = defineProps<{
  repositories?: { title: string; value: string }[]; repositoryId?: string; hideBranch?: boolean; searchOnly?: boolean;
  branches: CodeBranch[]; branch: string; commit: string; trees: Record<string, CodeTreeEntry[]>;
  searchScope?: string
  searchEntries?: (query: string, page: number, signal: AbortSignal) => Promise<{ entries: CodeTreeEntry[]; truncated:boolean; nextPage:number|null }>
  openSearchEntry?: (entry: CodeTreeEntry) => Promise<boolean>
  selectedPath: string; loading: boolean; loadingPaths: string[]; errorPaths: string[]
}>()
const emit = defineEmits<{
  selectRepository: [id: string]; selectBranch: [branch: string]; loadDirectory: [path: string]; openFile: [path: string]; openDirectory: [path: string]
}>()
const { t } = useTrainingI18n()
const treeId = useId()
const mobileOpen = ref(false)
const query = ref('')
const searchField = ref<{focus?:()=>void}|null>(null)
async function focusSearch(){mobileOpen.value=true;await nextTick();searchField.value?.focus?.()}
defineExpose({focusSearch})
const expanded = ref(new Set<string>())
const activeQuery = ref('')
const searchResults = ref<CodeTreeEntry[]>([])
const searchLoading = ref(false), searchError = ref(false), searchTruncated = ref(false)
const nextPage = ref<number|null>(null)
let searchController: AbortController | undefined
function resetSearch() {
  searchController?.abort()
  activeQuery.value = ''
  searchResults.value = []
  searchLoading.value = false
  searchError.value = false
  searchTruncated.value = false
  nextPage.value = null
}
watch(query, resetSearch)
async function submitSearch(page = 1) {
  const text = (query.value || '').trim()
  if (!text || !props.searchEntries || searchLoading.value || props.loading || !props.commit || !Object.hasOwn(props.trees, '')) return
  if (page === 1) resetSearch()
  activeQuery.value = text
  searchLoading.value = true
  searchError.value = false
  const controller = new AbortController()
  searchController = controller
  try {
    const result = await props.searchEntries(text,page,controller.signal)
    if (controller.signal.aborted) return
    const all = new Map(searchResults.value.map(entry=>[entry.path,entry]))
    for (const entry of result.entries) all.set(entry.path,entry)
    searchResults.value = [...all.values()]
    searchTruncated.value = result.truncated
    nextPage.value = result.nextPage
  } catch {
    if (!controller.signal.aborted) searchError.value = true
  } finally {
    if (!controller.signal.aborted) searchLoading.value = false
  }
}
function isExpanded(path: string): boolean { return expanded.value.has(path) }
const rows = computed(() => {
  if (activeQuery.value) return searchResults.value.map(entry=>({entry,depth:0}))
  const result: { entry: CodeTreeEntry; depth: number }[] = []
  function visit(path: string, depth: number) {
    const items = props.trees[path] || []
    for (const entry of [...items].sort((a, b) => a.kind === b.kind ? a.name.localeCompare(b.name) : a.kind === 'directory' ? -1 : 1)) {
      result.push({ entry, depth })
      if (entry.kind === 'directory' && isExpanded(entry.path) && depth < 64) visit(entry.path, depth + 1)
    }
  }
  visit('', 0)
  return result
})
async function activate(entry: CodeTreeEntry) {
  if (activeQuery.value) {
    if (await props.openSearchEntry?.(entry)) {
      const parts = entry.path.split('/')
      const count = entry.kind === 'directory' ? parts.length : parts.length-1
      expanded.value = new Set([...expanded.value,...parts.slice(0,count).map((_,i)=>parts.slice(0,i+1).join('/'))])
      query.value = ''
      mobileOpen.value = false
    }
    return
  }
  if (entry.kind === 'file') { emit('openFile', entry.path); mobileOpen.value = false; return }
  const state = new Set(expanded.value)
  if (state.has(entry.path)) state.delete(entry.path)
  else { state.add(entry.path); emit('loadDirectory', entry.path) }
  expanded.value = state
}
function onBranch(value: string | null) { if (value && value !== props.branch) emit('selectBranch', value) }
watch(() => props.searchScope || props.commit, () => { expanded.value = new Set(); query.value = ''; resetSearch() })
onBeforeUnmount(resetSearch)
watch(() => props.selectedPath, path => {
  const parts = path.split('/').slice(0, -1)
  if (parts.length) expanded.value = new Set([...expanded.value, ...parts.map((_, i) => parts.slice(0, i + 1).join('/'))])
}, { immediate: true })
</script>

<style scoped>
.repo-tree { min-inline-size: 0; min-block-size: 0; display: flex; flex-direction: column; padding: 10px; align-self: stretch; background: rgb(var(--v-theme-surface)); color: rgb(var(--v-theme-on-surface)); border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18)); border-radius: var(--sm-radius, 8px); }
.repo-tree__header { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-height: 32px; margin-block-end: 8px; }
.repo-tree__header h3 { font-size: 15px; font-weight: 650; }
.repo-tree__toggle { display: none; align-items: center; gap: 4px; min-block-size: 30px; color: rgba(var(--v-theme-on-surface), .75); }
.repo-tree__body { display: grid; grid-template-rows: auto auto minmax(0, 1fr); flex: 1 1 0; gap: 8px; min-inline-size: 0; min-block-size: 0; }
.repo-tree__body:has(.repo-tree__repository) { grid-template-rows: auto auto auto minmax(0, 1fr); }
.repo-tree__nav { min-inline-size: 0; min-block-size: 0; overflow: auto; overscroll-behavior: contain; }
.repo-tree__items { list-style: none; margin: 0; padding: 0; }
.repo-tree__row { position: relative; display: flex; align-items: center; gap: 6px; text-align: start; inline-size: 100%; min-block-size: 34px; min-inline-size: 0; padding-block: 7px; padding-inline-end: 8px; border-radius: 6px; font-size: 13px; color: rgb(var(--v-theme-on-surface)); }
.repo-tree__row:hover { background: rgba(var(--v-theme-on-surface), .06); }
.repo-tree__row--active { background: rgba(var(--v-theme-primary), .09); font-weight: 650; }
.repo-tree__row--active::before { content: ''; position: absolute; inset-block: 5px; inset-inline-start: 0; inline-size: 3px; border-radius: 3px; background: rgb(var(--v-theme-primary)); }
.repo-tree__icon { color: rgba(var(--v-theme-on-surface), .66); }
.repo-tree__spacer { inline-size: 14px; flex: none; }
.repo-tree__name { min-inline-size: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
.repo-tree__retry { font-size: 12px; margin-inline-start: 24px; color: rgb(var(--v-theme-primary)); padding: 4px; }
.repo-tree__empty { color: rgba(var(--v-theme-on-surface), .65); font-size: 12px; padding: 10px; }
@container repo-code (max-width: 680px) {
  .repo-tree { align-self: start; padding: 6px; }
  .repo-tree__header { margin: 0; padding-inline: 4px; }
  .repo-tree__toggle { display: inline-flex; }
  .repo-tree__body { display: none; flex: none; padding: 6px 4px 2px; }
  .repo-tree__body--open { display: grid; }
  .repo-tree__nav { max-block-size: 42dvh; }
}
@media (pointer: coarse) { .repo-tree__row, .repo-tree__toggle { min-block-size: 42px; } }
.repo-tree--search { border: 0; border-radius: 0; padding: 8px 12px 12px; }
.repo-tree--search .repo-tree__body { display: grid; grid-template-rows: auto minmax(0, 1fr); flex: none; }
.repo-tree--search .repo-tree__nav { max-block-size: min(52dvh, 450px); }
@media (pointer: coarse) { .repo-tree--search .repo-tree__row { min-block-size: 44px; } }
</style>
