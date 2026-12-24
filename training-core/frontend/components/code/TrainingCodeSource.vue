<template>
  <v-card variant="outlined">
    <v-card-title class="d-flex align-center ga-2"><v-icon icon="mdi-source-branch" />{{ t('training_core.codeSource.title', '训练代码来源') }}</v-card-title>
    <v-card-text>
      <label :for="sourceId" class="text-subtitle-2">{{ t('training_core.codeSource.select', '代码版本') }}</label>
      <select :id="sourceId" name="code_version" class="training-code-source__select" :value="selection" :disabled="disabled" @change="selectSource">
        <option value="">{{ t('training_core.codeSource.automaticCodeVersion', '默认分支最新提交') }}</option>
        <optgroup v-if="repositories.length" :label="t('training_core.codeSource.gitBranches', '项目代码仓库')">
          <option v-for="repo in repositories" :key="repo.id" :value="'git:' + repo.id">{{ repositoryLabel(repo) }}</option>
        </optgroup>
        <optgroup v-if="legacyRows.length" :label="t('training_core.codeSource.historical', '历史代码版本')">
          <option v-for="row in legacyRows" :key="row.id" :value="'legacy:' + row.id">{{ historicalLabel(row) }}</option>
        </optgroup>
      </select>
      <div v-if="repository" class="training-code-source__choices mt-3">
        <div>
          <label :for="branchId" class="text-subtitle-2">{{ t('training_core.codeSource.branch', '分支') }}</label>
          <select :id="branchId" name="code_branch" class="training-code-source__select" :value="branch" :disabled="disabled || loadingBranches" @change="selectBranch">
            <option value="" disabled>{{ t('training_core.codeSource.selectBranch', '选择分支') }}</option>
            <option v-for="item in branches" :key="item" :value="item">{{ item }}</option>
          </select>
        </div>
        <div>
          <label :for="commitId" class="text-subtitle-2">{{ t('training_core.codeSource.commit', '提交') }}</label>
          <select :id="commitId" name="code_commit" class="training-code-source__select" :value="commit" :disabled="disabled || loadingCommits || !branch" @change="selectCommit">
            <option value="" disabled>{{ t('training_core.codeSource.selectCommit', '选择提交') }}</option>
            <option v-for="item in commits" :key="item.sha" :value="item.sha">{{ item.sha.slice(0, 7) }} · {{ item.subject }}</option>
          </select>
        </div>
      </div>
      <v-alert v-if="error" type="warning" variant="tonal" density="compact" class="mt-3" role="alert">
        {{ error }}
        <v-btn size="small" variant="text" :disabled="disabled" @click="refresh">{{ t('training_core.common.actions.retry', '重试') }}</v-btn>
      </v-alert>
    </v-card-text>
  </v-card>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId, watch } from 'vue'
import { trainingApiErrorMessage, useTrainingApi } from '../../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../../composables/trainingEndpoints.ts'

interface LegacyVersion { id: string; source_kind: string; content_hash?: string; commit_sha?: string; status: string; created_at?: string }
interface Repository { id: string; url?: string; default_branch: string; can_browse_refs: boolean; managed: boolean }
interface Commit { sha: string; subject: string }
interface GitCodeSelection { repository_id: string; commit_sha: string }
const props = withDefaults(defineProps<{ projectId: string; modelValue?: string; disabled?: boolean }>(), { modelValue: '', disabled: false })
const emit = defineEmits<{ 'update:modelValue': [value: string]; 'update:gitSource': [value: GitCodeSelection | null]; busy: [value: boolean] }>()
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()
const id = useId()
const sourceId = `${id}-source`, branchId = `${id}-branch`, commitId = `${id}-commit`
const legacyRows = ref<LegacyVersion[]>([])
const repositories = ref<Repository[]>([])
const selection = ref('')
const repository = computed(() => repositories.value.find(item => selection.value === 'git:' + item.id))
const branches = ref<string[]>([]), commits = ref<Commit[]>([])
const branch = ref(''), commit = ref('')
const loadingBranches = ref(false), loadingCommits = ref(false)
const error = ref('')
let generation = 0, catalogGeneration = 0
function historicalLabel(row: LegacyVersion) {
  const date = row.created_at ? new Date(row.created_at).toLocaleString() : ''
  return [t('training_core.codeSource.historicalVersion', '历史版本'), (row.commit_sha || row.content_hash || row.id).slice(0, 12), date].filter(Boolean).join(' · ')
}
function repositoryLabel(row: Repository) {
  return (row.url || '').split('/').filter(Boolean).at(-1)?.replace(/\.git$/, '') || row.id.slice(0, 8)
}
function resetGit() {
  branches.value = []; commits.value = []; branch.value = ''; commit.value = ''
  loadingBranches.value = false; loadingCommits.value = false
  emit('update:gitSource', null)
}
function showError(err: unknown) {
  error.value = trainingApiErrorMessage(err, t('training_core.codeSource.loadFailed', '无法读取项目代码版本，请重试')).replace(/https?:\/\/[^\s]+/g, '[URL]')
}
async function refresh() {
  const project = props.projectId, request = ++catalogGeneration
  if (!project) return
  error.value = ''
  const [repoResult, historical] = await Promise.allSettled([
    apiCall<{ list: Repository[] }>(c => c.get(trainingEndpoints.code.repositories(project)), { silent: true }),
    apiCall<{ list: LegacyVersion[] }>(c => c.get(trainingEndpoints.code.snapshots(project)), { silent: true }),
  ])
  if (request !== catalogGeneration || project !== props.projectId) return
  repositories.value = repoResult.status === 'fulfilled' && Array.isArray(repoResult.value?.list)
    ? repoResult.value.list.filter(row => row.managed && row.can_browse_refs) : []
  legacyRows.value = historical.status === 'fulfilled' && Array.isArray(historical.value?.list)
    ? historical.value.list.filter(row => ['upload', 'git'].includes(row.source_kind) && row.status === 'ready') : []
  if (repoResult.status === 'rejected') showError(repoResult.reason)
  else if (historical.status === 'rejected') showError(historical.reason)
  if (props.modelValue && legacyRows.value.some(row => row.id === props.modelValue)) selection.value = 'legacy:' + props.modelValue
  if (selection.value.startsWith('git:')) {
    if (repository.value) await selectVersion(selection.value)
    else { emit('update:gitSource', null); emit('busy', true); showError(new Error(t('training_core.codeSource.loadFailed', '无法读取项目代码版本，请重试'))) }
  }
}
async function loadCommits(repo: Repository, name: string, request: number) {
  const project = props.projectId
  branch.value = name; commit.value = ''; commits.value = []
  loadingCommits.value = true; emit('busy', true); emit('update:gitSource', null)
  try {
    const result = await apiCall<{ list: Commit[] }>(c => c.get(trainingEndpoints.code.commits(repo.id, project, { ref: name, page: 1, limit: 50 })), { silent: true })
    if (request !== generation || project !== props.projectId) return
    commits.value = Array.isArray(result?.list) ? result.list.filter(item => /^[a-f0-9]{40}(?:[a-f0-9]{24})?$/.test(item.sha)) : []
    if (!commits.value.length) throw new Error(t('training_core.codeSource.noCommits', '该分支尚无可用提交'))
    commit.value = commits.value[0].sha
    emit('update:gitSource', { repository_id: repo.id, commit_sha: commit.value }); emit('busy', false)
  } catch (err) { if (request === generation && project === props.projectId) showError(err) }
  finally { if (request === generation && project === props.projectId) loadingCommits.value = false }
}
async function selectVersion(value: string) {
  const request = ++generation, project = props.projectId
  selection.value = value; error.value = ''; resetGit(); emit('update:modelValue', '')
  const legacy = legacyRows.value.find(row => value === 'legacy:' + row.id)
  if (legacy) { emit('update:modelValue', legacy.id); emit('busy', false); return }
  const repo = repository.value
  if (!repo) { selection.value = ''; emit('busy', false); return }
  loadingBranches.value = true; emit('busy', true)
  try {
    const result = await apiCall<{ list: { name: string }[] }>(c => c.get(trainingEndpoints.code.branches(repo.id, project, { page: 1, limit: 50 })), { silent: true })
    if (request !== generation || project !== props.projectId) return
    branches.value = Array.isArray(result?.list) ? [...new Set(result.list.map(item => item.name).filter(Boolean))] : []
    const first = branches.value.includes(repo.default_branch) ? repo.default_branch : branches.value[0]
    if (!first) throw new Error(t('training_core.codeSource.noBranches', '代码仓库尚无分支'))
    await loadCommits(repo, first, request)
  } catch (err) { if (request === generation && project === props.projectId) showError(err) }
  finally { if (request === generation && project === props.projectId) loadingBranches.value = false }
}
function selectSource(event: Event) { void selectVersion((event.target as HTMLSelectElement).value) }
function selectBranch(event: Event) {
  const value = (event.target as HTMLSelectElement).value, repo = repository.value
  if (repo && branches.value.includes(value)) { error.value = ''; void loadCommits(repo, value, ++generation) }
}
function selectCommit(event: Event) {
  const value = (event.target as HTMLSelectElement).value, repo = repository.value
  if (repo && commits.value.some(item => item.sha === value)) {
    commit.value = value; emit('update:gitSource', { repository_id: repo.id, commit_sha: value })
  }
}
watch(() => props.projectId, () => {
  generation++; catalogGeneration++; selection.value = ''; repositories.value = []; legacyRows.value = []
  resetGit(); emit('busy', false); void refresh()
}, { immediate: true })
onBeforeUnmount(() => { generation++; catalogGeneration++; emit('busy', false) })
</script>

<style scoped>
.training-code-source__select {
  width: 100%; display: block; font: inherit; min-height: 40px; padding: .5rem .65rem;
  border: 1px solid rgba(var(--v-theme-on-surface), .36); border-radius: 6px;
  color: rgb(var(--v-theme-on-surface)); background: rgb(var(--v-theme-surface));
}
.training-code-source__select:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 2px; }
.training-code-source__choices { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .75rem; }
@media (max-width: 600px) { .training-code-source__choices { grid-template-columns: 1fr; } }
</style>
