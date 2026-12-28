<template>
  <v-container fluid class="training-hpo pa-0">
    <header class="training-hpo__header">
      <div>
        <div class="training-hpo__breadcrumb">{{ t('training_core.hpo.breadcrumb', '训练管理 / 超参搜索') }}</div>
        <h1 class="training-hpo__title">{{ t('training_core.hpo.title', '超参搜索') }}</h1>
      </div>
      <div class="training-hpo__header-actions">
        <v-btn v-if="canWrite" color="primary" prepend-icon="mdi-plus" @click="openCreate">
          {{ t('training_core.hpo.create', '创建 Study') }}
        </v-btn>
        <v-btn variant="text" prepend-icon="mdi-refresh" :loading="loading" :title="t('training_core.common.actions.refresh', '刷新')" @click="load">
          {{ t('training_core.common.actions.refresh', '刷新') }}
        </v-btn>
      </div>
    </header>

    <v-alert v-if="loadError" type="error" variant="tonal" class="mb-4">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn variant="text" color="error" :loading="loading" @click="load">{{ t('training_core.hpo.detailPanel.retry', '重试') }}</v-btn>
      </div>
    </v-alert>
    <v-alert v-if="actionError" type="error" variant="tonal" class="mb-4">
      {{ actionError }}
    </v-alert>

    <section class="training-hpo__list-card">
        <div class="training-hpo__section-heading">
          <div>
            <h2>{{ t('training_core.hpo.listTitle', '优化任务列表') }}</h2>
            <span v-if="!loadError">{{ t('training_core.hpo.listSummary', { count: filteredItems.length }) }}</span>
          </div>
        </div>
        <div class="training-hpo__toolbar">
          <v-text-field
            v-model="search"
            class="training-hpo__search"
            prepend-inner-icon="mdi-magnify"
            :label="t('training_core.hpo.searchPlaceholder', '搜索 Study 名称')"
            variant="outlined"
            density="compact"
            hide-details
            clearable
          />
          <v-select
            v-model="stateFilter"
            class="training-hpo__state-filter"
            :items="stateOptions"
            item-title="title"
            item-value="value"
            :label="t('training_core.hpo.stateFilter', '状态')"
            variant="outlined"
            density="compact"
            hide-details
          />
        </div>

        <v-data-table
          class="training-hpo__table sm-list-table--page"
          :items="filteredItems"
          :headers="headers"
          :loading="loading"
          item-value="id"
          :items-per-page="-1"
          hide-default-footer
          @click:row="openStudy"
        >
          <template #[`item.name`]="{ item }">
            <button type="button" class="training-hpo__name-button" @click.stop="openStudyByItem(item)">{{ item.name }}</button>
          </template>
          <template #[`item.state`]="{ item }">
            <v-chip size="small" :color="stateColor(item.state)" variant="tonal">{{ stateLabel(item.state) }}</v-chip>
          </template>
          <template #[`item.progress`]="{ item }">
            <div class="training-hpo__progress-cell">
              <span>{{ studyCompletedCount(item) }} / {{ item.max_trials }}</span>
              <v-progress-linear :model-value="studyProgress(item)" color="primary" height="6" rounded />
            </div>
          </template>
          <template #[`item.best`]="{ item }">
            <span>{{ bestObjectiveLabel(item) }}</span>
            <small v-if="item.best_trial_no">{{ t('training_core.hpo.detailPanel.trialLabel', { no: item.best_trial_no }) }}</small>
          </template>
          <template #[`item.created_at`]="{ item }">
            <span class="training-hpo__date">{{ formatDateTime(item.created_at) }}</span>
          </template>
          <template #loading>
            <v-skeleton-loader type="table-row@5" />
          </template>
          <template #no-data>
            <div v-if="!loading && !loadError" class="training-hpo__empty">
              <StateIllustration :name="search || stateFilter !== 'all' ? 'no-search-results' : 'no-hpo-studies'" :width="122" />
              <strong>{{ search || stateFilter !== 'all' ? t('training_core.hpo.noMatches', '没有匹配的优化任务') : t('training_core.hpo.empty', '暂无 HPO Study') }}</strong>
              <span>{{ search || stateFilter !== 'all' ? t('training_core.hpo.noMatchesHint', '请调整搜索或状态筛选条件。') : t('training_core.hpo.emptyHint', '创建 Study 后，真实 Trial 和优化结果会显示在这里。') }}</span>
            </div>
          </template>
        </v-data-table>

        <div class="training-hpo__mobile-list">
          <div v-if="loading" class="pa-2"><v-skeleton-loader type="list-item-two-line@4" /></div>
          <div v-else-if="!loadError && !filteredItems.length" class="training-hpo__empty">
            <StateIllustration :name="search || stateFilter !== 'all' ? 'no-search-results' : 'no-hpo-studies'" :width="122" />
            <strong>{{ search || stateFilter !== 'all' ? t('training_core.hpo.noMatches', '没有匹配的优化任务') : t('training_core.hpo.empty', '暂无 HPO Study') }}</strong>
            <span>{{ search || stateFilter !== 'all' ? t('training_core.hpo.noMatchesHint', '请调整搜索或状态筛选条件。') : t('training_core.hpo.emptyHint', '创建 Study 后，真实 Trial 和优化结果会显示在这里。') }}</span>
          </div>
          <article v-for="item in filteredItems" v-else :key="item.id" class="training-hpo__mobile-item" @click="openStudyByItem(item)">
            <div class="d-flex align-center justify-space-between ga-2">
              <button type="button" class="training-hpo__name-button text-truncate" @click.stop="openStudyByItem(item)">{{ item.name }}</button>
              <v-chip size="small" :color="stateColor(item.state)" variant="tonal">{{ stateLabel(item.state) }}</v-chip>
            </div>
            <div class="training-hpo__mobile-meta">
              <span>{{ item.objective_metric }}</span>
              <span>{{ studyCompletedCount(item) }} / {{ item.max_trials }} {{ t('training_core.hpo.trials', 'Trial') }}</span>
              <span>{{ formatDateTime(item.created_at) }}</span>
            </div>
            <div class="training-hpo__mobile-progress">
              <v-progress-linear :model-value="studyProgress(item)" color="primary" height="6" rounded />
              <span>{{ bestObjectiveLabel(item) }}</span>
            </div>
          </article>
        </div>
    </section>

    <v-bottom-sheet v-if="mobileDetailSheet && selectedStudy" v-model="detailSheet" :close-on-back="false" class="sm-bottom-sheet">
      <div class="sm-bottom-sheet__surface">
      <HpoStudyDetailPanel
        mobile
        :study="selectedStudy"
        :trials="trials"
        :loading="detailLoading"
        :trials-loading="trialsLoading"
        :error="detailError"
        :action-error="selectedActionError"
        :trials-error="trialsError"
        :action-busy="actionBusyId !== ''"
        :can-write="canWrite"
        :actions-disabled="detailLoading || Boolean(detailError)"
        @close="closeStudy"
        @start="startStudy(selectedStudy)"
        @pause="pauseStudy(selectedStudy)"
        @cancel="requestCancel(selectedStudy)"
        @retry="retrySelectedStudy"
        @retry-trials="retryTrials"
      />
      </div>
    </v-bottom-sheet>

    <v-navigation-drawer v-if="!mobileDetailSheet" v-model="detailDrawer" location="right" temporary disable-route-watcher width="680" class="training-hpo__drawer">
      <HpoStudyDetailPanel
        v-if="selectedStudy"
        :study="selectedStudy"
        :trials="trials"
        :loading="detailLoading"
        :trials-loading="trialsLoading"
        :error="detailError"
        :action-error="selectedActionError"
        :trials-error="trialsError"
        :action-busy="actionBusyId !== ''"
        :can-write="canWrite"
        :actions-disabled="detailLoading || Boolean(detailError)"
        @close="closeStudy"
        @start="startStudy(selectedStudy)"
        @pause="pauseStudy(selectedStudy)"
        @cancel="requestCancel(selectedStudy)"
        @retry="retrySelectedStudy"
        @retry-trials="retryTrials"
      />
    </v-navigation-drawer>

    <HpoCreateDialog v-if="canWrite" v-model="showCreate" :project-id="props.projectId"
      :experiments="experiments" :experiments-loading="experimentsLoading" :experiments-error="experimentsError"
      :creating="creating" :error="createError" :can-write="canWrite" :can-read-environment="hasPermission('plugin.training-core.env.read')" :reset-version="formResetVersion" @submit="create" @retry-experiments="loadExperiments" />
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { trainingApiErrorCode, trainingApiErrorMessage, useTrainingApi } from './composables/useTrainingApi.ts'
import { useHpoStudyCatalog } from './composables/useHpoStudyCatalog.ts'
import { useHpoStudyDetails } from './composables/useHpoStudyDetails.ts'
import { useHpoExperimentOptions } from './composables/useHpoExperimentOptions.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { formatDateTime } from './composables/useFormatting.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingDetailSelection } from './composables/useTrainingDetailSelection.ts'
import { sameUuid } from './utils/uuid.ts'
import { parseHpoStudy } from './composables/hpoParsers.ts'
import HpoStudyDetailPanel from './components/HpoStudyDetailPanel.vue'
import HpoCreateDialog from './components/HpoCreateDialog.vue'
import type { HpoStudy, HpoCreatePayload } from './types/hpo.ts'

const props = defineProps<{ projectId: string }>()
const { apiCall, showSuccess, showInfo, showError, hasPermission, confirm } = useTrainingApi()
const { t } = useTrainingI18n()

const catalog = useHpoStudyCatalog(computed(() => props.projectId))
const { items, loading, error: loadError } = catalog
const actionError = ref('')
const actionErrorStudyId = ref('')
const detailSelection = useTrainingDetailSelection('studyId', computed(() => items.value.map(item => item.id)))
const experimentCatalog = useHpoExperimentOptions(computed(() => props.projectId))
const { options: experiments, loading: experimentsLoading, error: experimentsError, load: loadExperiments } = experimentCatalog
const showCreate = ref(false)
const creating = ref(false)
const createError = ref('')
const canWrite = computed(() => hasPermission('plugin.training-core.hpo.write'))
const detail = useHpoStudyDetails(apiCall, () => items.value.find(item => item.id === detailSelection.selectedId.value) ?? null, {
  detail: () => t('training_core.hpo.errors.detailLoadFailed'),
  trials: () => t('training_core.hpo.errors.trialsLoadFailed'),
})
const { selectedStudy, trials, detailLoading, detailError, trialsLoading, trialsError } = detail
const selectedActionError = computed(() => selectedStudy.value && sameUuid(selectedStudy.value.id, actionErrorStudyId.value) ? actionError.value : '')
const search = ref<string | null>('')
const stateFilter = ref('all')
const actionBusyId = ref('')
const mobileDetailSheet = ref(typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 1023px)').matches)
const detailDrawer = computed({
  get: () => Boolean(detailSelection.selectedId.value) && !mobileDetailSheet.value,
  set: (open: boolean) => { if (!open) void detailSelection.close() },
})
const detailSheet = computed({
  get: () => Boolean(detailSelection.selectedId.value) && mobileDetailSheet.value,
  set: (open: boolean) => { if (!open) void detailSelection.close() },
})
let mobileMediaQuery: MediaQueryList | null = null

const formResetVersion = ref(0)
const stateOptions = computed(() => [
  { title: t('training_core.hpo.stateAll', '全部状态'), value: 'all' },
  ...['draft', 'pending_approval', 'running', 'paused', 'completed', 'failed', 'cancelled', 'budget_exhausted'].map(value => ({ title: stateLabel(value), value })),
])
const filteredItems = computed(() => {
  const query = (search.value || '').trim().toLowerCase()
  return items.value.filter(item => (!query || item.name.toLowerCase().includes(query)) && (stateFilter.value === 'all' || item.state === stateFilter.value))
})
const headers = computed(() => [
  { title: t('training_core.hpo.studyName', '名称'), key: 'name' },
  { title: t('training_core.hpo.state', '状态'), key: 'state' },
  { title: t('training_core.hpo.targetMetric', '目标指标'), key: 'objective_metric' },
  { title: t('training_core.hpo.trialsProgress', 'Trials 完成 / 总数'), key: 'progress', sortable: false },
  { title: t('training_core.hpo.best', '最佳值'), key: 'best', sortable: false },
  { title: t('training_core.hpo.updatedAt', '更新时间'), key: 'created_at' },
])

function updateMobileDetailViewport(): void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  mobileDetailSheet.value = window.matchMedia('(max-width: 1023px)').matches
}


async function load(force = false): Promise<void> {
  if (force !== true && loading.value) return
  const previousSelection = detailSelection.selectedId.value
  const success = await catalog.load(force === true)
  if (!success) { if (loadError.value) clearStudyDetail(); return }
  const selected = items.value.find(item => item.id === detailSelection.selectedId.value)
  if (selected && previousSelection === selected.id) await loadStudyDetail(selected)
}


function openCreate(): void {
  createError.value = ''
  if (!experiments.value.length && !experimentsLoading.value) void loadExperiments()
  showCreate.value = true
}

async function create(payload: HpoCreatePayload): Promise<void> {
  if (!canWrite.value || creating.value) return
  const project = props.projectId
  creating.value = true
  createError.value = ''
  try {
    const response = await apiCall<unknown>(client => client.post(trainingEndpoints.hpo.create(project), payload), { silent: true })
    const created = parseHpoStudy(response)
    if (created.project_id.replaceAll('-', '').toLowerCase() !== project.replaceAll('-', '').toLowerCase()) throw new Error('HPO create scope unavailable')
    if (props.projectId !== project) return
    showCreate.value = false
    formResetVersion.value += 1
    await load(true)
  } catch {
    if (props.projectId === project) createError.value = t('training_core.hpo.errors.createFailed', '创建 HPO Study 失败，请检查字段后重试')
  } finally { creating.value = false }
}

function openStudy(_event: unknown, { item }: { item: HpoStudy }): void { void openStudyByItem(item) }
async function openStudyByItem(item: HpoStudy): Promise<void> { await detailSelection.select(item.id) }
function loadStudyDetail(item: HpoStudy): Promise<void> { return detail.load(item) }
function clearStudyDetail(): void { detail.clear() }
function closeStudy(): void { void detailSelection.close() }
async function retrySelectedStudy(): Promise<void> { if (selectedStudy.value) await loadStudyDetail(selectedStudy.value) }
function retryTrials(): Promise<void> { return detail.loadTrials() }

async function startStudy(item: HpoStudy): Promise<void> {
  await runStudyAction('start', item, () => apiCall<unknown>(c => c.post<unknown>(trainingEndpoints.hpo.start(props.projectId, item.id), {}), { silent: true }))
}
async function pauseStudy(item: HpoStudy): Promise<void> {
  await runStudyAction('pause', item, () => apiCall<unknown>(c => c.post<unknown>(trainingEndpoints.hpo.pause(props.projectId, item.id), {}), { silent: true }))
}
async function requestCancel(item: HpoStudy): Promise<void> {
  const accepted = await confirm(t('training_core.hpo.cancelConfirm.title', '取消 HPO Study'), t('training_core.hpo.cancelConfirm.description', { name: item.name }), 'warning')
  if (accepted) await cancelStudy(item)
}
async function cancelStudy(item: HpoStudy): Promise<void> {
  await runStudyAction('cancel', item, () => apiCall<unknown>(c => c.post<unknown>(trainingEndpoints.hpo.cancel(props.projectId, item.id), {}), { silent: true }))
}
async function runStudyAction(action: string, item: HpoStudy, request: () => Promise<unknown>): Promise<void> {
  if (!canWrite.value || actionBusyId.value) return
  const project = props.projectId
  if (!sameUuid(item.project_id, project)) return
  actionBusyId.value = `${action}:${item.id}`
  actionError.value = ''
  actionErrorStudyId.value = ''
  try {
    const response = await request()
    const updated = parseHpoStudy(response)
    if (!sameUuid(updated.id, item.id) || !sameUuid(updated.project_id, project)) throw new Error('hpo-action-scope-mismatch')
    if (props.projectId !== project) return
    items.value = items.value.map(current => current.id === updated.id ? { ...current, ...updated } : current)
    if (selectedStudy.value?.id === updated.id) {
      await detail.load(updated)
    }
    if (props.projectId !== project) return
    if (updated.state === 'pending_approval') {
      showInfo(t('training_core.jobStates.pendingApproval', '等待审批'))
      return
    }
    showSuccess(t(`training_core.hpo.${action}Success`, t('training_core.hpo.actionSuccess', 'Study 状态已更新')))
  } catch (error: unknown) {
    if (props.projectId !== project) return
    const code = trainingApiErrorCode(error)
    actionError.value = code === 'training.hpo.approval_unavailable'
      ? t('training_core.jobStates.pendingApprovalUnavailable', '审批暂不可用')
      : code === 'training.hpo.approval_expired'
      ? t('training_core.modelRegistry.promotionStates.expired', '已过期')
      : code === 'training.hpo.executor_not_member'
      ? t('training_core.hpo.errors.executorNotMember')
      : code === 'training.validation_error' || code === 'training.not_found'
      ? trainingApiErrorMessage(error, t('training_core.hpo.errors.actionFailed'))
      : t('training_core.hpo.errors.actionFailed', 'Study 操作失败，请重试')
    actionErrorStudyId.value = item.id
    showError(actionError.value)
  } finally {
    actionBusyId.value = ''
  }
}

function studyCompletedCount(item: HpoStudy): number { return item.completed_trial_count ?? 0 }
function studyProgress(item: HpoStudy): number { return Math.min(100, Math.round((studyCompletedCount(item) / Math.max(item.max_trials, 1)) * 100)) }
function bestObjectiveLabel(item: HpoStudy): string { return item.best_objective_value || t('training_core.hpo.detailPanel.none', '—') }
function stateColor(state: string): string {
  if (state === 'running') return 'info'
  if (state === 'completed') return 'success'
  if (state === 'failed' || state === 'cancelled') return 'error'
  if (state === 'paused' || state === 'budget_exhausted') return 'warning'
  return 'default'
}
function stateLabel(state: string): string { return t(`training_core.hpo.states.${state}`, t('training_core.hpo.states.unknown', '未知状态')) }

watch(detailSelection.selectedId, id => {
  const item = items.value.find(study => study.id === id)
  if (item) void loadStudyDetail(item)
  else clearStudyDetail()
})
watch(() => props.projectId, () => {
  actionError.value = ''
  actionErrorStudyId.value = ''
  catalog.reset()
  experimentCatalog.reset()
  clearStudyDetail()
  void load()
  if (canWrite.value) void loadExperiments()
}, { flush: 'sync' })

onMounted(() => {
  updateMobileDetailViewport()
  mobileMediaQuery = typeof window !== 'undefined' && typeof window.matchMedia === 'function' ? window.matchMedia('(max-width: 1023px)') : null
  mobileMediaQuery?.addEventListener('change', updateMobileDetailViewport)
  void load()
  if (canWrite.value) void loadExperiments()
})
onBeforeUnmount(() => { clearStudyDetail(); mobileMediaQuery?.removeEventListener('change', updateMobileDetailViewport) })
</script>

<style scoped>
.training-hpo { min-width: 0; color: rgb(var(--v-theme-on-background)); }
.training-hpo :deep(.v-btn) { text-transform: none !important; }
.training-hpo__header, .training-hpo__header-actions, .training-hpo__section-heading, .training-hpo__toolbar, .training-hpo__row-actions { display: flex; align-items: center; }
.training-hpo__header { justify-content: space-between; gap: 16px; margin-bottom: 16px; }
.training-hpo__header-actions { flex-wrap: wrap; justify-content: flex-end; gap: 8px; }
.training-hpo__breadcrumb { margin-bottom: 4px; color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; }
.training-hpo__title { margin: 0; font-size: 18px; font-weight: 700; line-height: 1.35; }
.training-hpo__list-card { min-width: 0; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity)); border-radius: var(--sm-radius, 8px); background: rgb(var(--v-theme-surface)); }
.training-hpo__section-heading { justify-content: space-between; gap: 12px; padding: 16px 18px 12px; }
.training-hpo__section-heading h2 { margin: 0; font-size: 17px; }
.training-hpo__section-heading span { color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; }
.training-hpo__toolbar { gap: 10px; padding: 0 18px 14px; }
.training-hpo__search { max-width: 430px; flex: 1 1 260px; }
.training-hpo__state-filter { max-width: 180px; flex: 0 1 180px; }
.training-hpo__table { border-top: 1px solid rgba(var(--v-border-color), .12); }
.training-hpo__table :deep(table) { width: 100%; table-layout: fixed; }
.training-hpo__table :deep(.v-data-table__tr) { cursor: pointer; }
.training-hpo__table :deep(th), .training-hpo__table :deep(td) { min-width: 0; max-width: none; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.training-hpo__table :deep(th:nth-child(1)) { width: 28%; }
.training-hpo__table :deep(th:nth-child(2)) { width: 14%; }
.training-hpo__table :deep(th:nth-child(3)) { width: 15%; }
.training-hpo__table :deep(th:nth-child(4)) { width: 19%; }
.training-hpo__table :deep(th:nth-child(5)) { width: 12%; }
.training-hpo__table :deep(th:nth-child(6)) { width: 12%; }
.training-hpo__name-button { max-width: 100%; padding: 0; border: 0; color: rgb(var(--v-theme-primary)); background: transparent; cursor: pointer; overflow: hidden; font: inherit; text-align: left; text-overflow: ellipsis; white-space: nowrap; }
.training-hpo__progress-cell { display: grid; grid-template-columns: 48px minmax(0, 1fr); gap: 4px; align-items: center; min-width: 0; font-size: 12px; }
.training-hpo__progress-cell .v-progress-linear { min-width: 0; }
.training-hpo__table td:nth-child(5) small { display: block; color: rgba(var(--v-theme-on-surface), .62); font-size: 11px; }
.training-hpo__date { white-space: nowrap; }
.training-hpo__row-actions { justify-content: flex-end; gap: 0; }
.training-hpo__empty { display: flex; min-height: 180px; flex-direction: column; align-items: center; justify-content: center; gap: 5px; padding: 24px; color: rgba(var(--v-theme-on-surface), .62); text-align: center; }
.training-hpo__empty strong { color: rgb(var(--v-theme-on-surface)); }
.training-hpo__mobile-list { display: none; }
.training-hpo__drawer { background: rgb(var(--v-theme-surface)); }

@media (max-width: 959px) {
  .training-hpo__header { align-items: flex-start; flex-direction: column; }
  .training-hpo__header-actions { width: 100%; justify-content: flex-start; }
  .training-hpo__header-actions .v-btn { flex: 1 1 0; }
  .training-hpo__table { display: none; }
  .training-hpo__mobile-list { display: block; }
  .training-hpo__mobile-item { padding: 14px 16px; border-top: 1px solid rgba(var(--v-border-color), .12); cursor: pointer; }
  .training-hpo__mobile-meta { display: flex; flex-wrap: wrap; gap: 5px 14px; margin-top: 8px; color: rgba(var(--v-theme-on-surface), .62); font-size: 12px; }
  .training-hpo__mobile-progress { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 10px; align-items: center; margin-top: 10px; color: rgb(var(--v-theme-primary)); font-size: 12px; }
  .training-hpo__toolbar { flex-wrap: wrap; }
  .training-hpo__search, .training-hpo__state-filter { max-width: none; flex: 1 1 220px; }
}

@media (max-width: 599px) {
  .training-hpo__header-actions { flex-direction: column; align-items: stretch; }
  .training-hpo__header-actions .v-btn { flex: none; width: 100%; }
  .training-hpo__section-heading, .training-hpo__toolbar { padding-inline: 12px; }
}
</style>
