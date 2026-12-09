<template>
  <v-dialog
    :model-value="modelValue"
    max-width="560"
    persistent
    scrollable
    @update:model-value="handleDialogModelUpdate"
  >
    <v-card class="training-experiment-form">
      <v-card-title class="training-experiment-form__header">
        <span class="training-experiment-form__icon" aria-hidden="true">
          <v-icon icon="mdi-flask-outline" size="18" />
        </span>
        <div class="training-experiment-form__title">
          <h2>{{ t('training_core.experimentForm.title', '新建实验') }}</h2>
        </div>
        <v-btn
          icon="mdi-close"
          variant="text"
          size="small"
          class="training-experiment-form__close"
          :disabled="submitting"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="training-experiment-form-close"
          @click="close"
        />
      </v-card-title>

      <v-divider />

      <v-card-text class="training-experiment-form__body">
        <div class="training-experiment-form__field">
          <label for="training-experiment-name">{{ t('training_core.experimentForm.fields.name', '实验名称') }} <span aria-hidden="true">*</span></label>
          <v-text-field
            id="training-experiment-name"
            :model-value="form.name"
            density="compact"
            variant="outlined"
            :placeholder="t('training_core.experimentForm.placeholders.name', '例如 resnet50-lr1e3-baseline')"
            hide-details="auto"
            autofocus
            :disabled="submitting"
            :error="Boolean(displayNameError)"
            :error-messages="displayNameError"
            data-test="training-experiment-name"
            @update:model-value="updateField('name', $event)"
            @keydown.enter.prevent="submit"
          />
        </div>

        <div class="training-experiment-form__field">
          <label for="training-experiment-description">{{ t('training_core.experimentForm.fields.description', '实验描述') }}</label>
          <v-textarea
            id="training-experiment-description"
            :model-value="form.description"
            density="compact"
            variant="outlined"
            rows="3"
            auto-grow
            :placeholder="t('training_core.experimentForm.placeholders.description', '记录实验目标、超参假设或数据版本说明（可选）')"
            hide-details="auto"
            :disabled="submitting"
            data-test="training-experiment-description"
            @update:model-value="updateField('description', $event)"
          />
        </div>

        <section
          v-if="projectRepositories.length > 0"
          class="training-experiment-form__code-ref"
          data-test="training-experiment-code-source"
        >
          <div class="training-experiment-form__code-ref-header">
            <div class="training-experiment-form__code-ref-title">
              <v-icon icon="mdi-source-branch" size="16" color="primary" />
              <span>{{ t('training_core.experimentForm.codeRef.title', '关联项目代码镜像') }}</span>
            </div>
            <v-switch
              v-model="linkCodeReference"
              density="compact"
              color="primary"
              hide-details
              :disabled="submitting"
              :aria-label="t('training_core.experimentForm.codeRef.toggle', '自动关联项目代码')"
              @update:model-value="onToggleCodeReference"
            />
          </div>
          <div v-if="linkCodeReference" class="training-experiment-form__code-ref-body">
            <div class="training-experiment-form__code-ref-repo">
              <span class="training-experiment-form__code-ref-repo-name">{{ selectedRepository?.name || '' }}</span>
              <code v-if="selectedRepository?.repo_url" class="training-experiment-form__code-ref-url">{{ selectedRepository.repo_url }}</code>
            </div>
            <v-select
              v-if="commitOptions.length > 0"
              :model-value="form.git_commit_sha || ''"
              :items="commitOptions"
              item-title="title"
              item-value="value"
              density="compact"
              variant="outlined"
              hide-details="auto"
              :loading="loadingCommits"
              :disabled="submitting"
              :label="t('training_core.experimentForm.codeRef.commitLabel', '基线提交')"
              data-test="training-experiment-code-commit"
              @update:model-value="updateField('git_commit_sha', $event)"
            />
          </div>
        </section>
      </v-card-text>

      <v-divider />

      <v-card-actions class="training-experiment-form__actions">
        <v-btn
          variant="text"
          size="small"
          rounded="lg"
          :disabled="submitting"
          data-test="training-experiment-cancel"
          @click="close"
        >
          {{ t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          :loading="submitting"
          :disabled="submitting || !isValid"
          data-test="training-experiment-submit"
          @click="submit"
        >
          {{ t('training_core.common.actions.save', '保存') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'

interface TrainingExperimentFormModel {
  name: string
  description: string
  git_repo?: string
  git_commit_sha?: string
}

interface ProjectCodeRepoItem {
  id: string
  name?: string
  repo_url?: string
  default_branch?: string
  is_managed?: boolean
}

interface ProjectCommitItem {
  sha?: string
  short_sha?: string
  message?: string
}

const props = defineProps<{
  modelValue: boolean
  submitting: boolean
  form: TrainingExperimentFormModel
  projectId?: string
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'update:form', value: TrainingExperimentFormModel): void
  (event: 'submit'): void
}>()

const { t } = useTrainingI18n()
const { apiCall } = useTrainingApi()
const form = computed(() => props.form)
const touched = ref<Record<'name' | 'description' | 'git_repo' | 'git_commit_sha', boolean>>({
  name: false,
  description: false,
  git_repo: false,
  git_commit_sha: false,
})
const projectRepositories = ref<ProjectCodeRepoItem[]>([])
const recentCommits = ref<ProjectCommitItem[]>([])
const loadingCommits = ref(false)
const linkCodeReference = ref(true)

const selectedRepository = computed<ProjectCodeRepoItem | null>(() => {
  if (projectRepositories.value.length === 0) return null
  return projectRepositories.value.find((item) => item.is_managed) || projectRepositories.value[0] || null
})

const commitOptions = computed(() => recentCommits.value
  .filter((item) => typeof item.sha === 'string' && item.sha.trim().length > 0)
  .map((item) => {
    const sha = String(item.sha).trim()
    const shortSha = (item.short_sha || sha.slice(0, 7)).trim()
    const summary = String(item.message || '').split('\n')[0]?.trim() || ''
    return {
      title: summary ? `${shortSha} · ${summary}` : shortSha,
      value: sha,
    }
  }))

const nameError = computed(() => {
  if (!form.value.name?.trim()) return t('training_core.experimentForm.validation.nameRequired', '实验名称必填')
  return ''
})
const isValid = computed(() => !nameError.value)
const displayNameError = computed(() => touched.value.name ? nameError.value : '')

watch(() => props.modelValue, (open) => {
  if (!open) return
  touched.value = {
    name: false,
    description: false,
    git_repo: false,
    git_commit_sha: false,
  }
  linkCodeReference.value = true
  void loadProjectCodeContext()
}, { immediate: true })

async function loadProjectCodeContext(): Promise<void> {
  const pid = (props.projectId || '').trim()
  if (!pid) {
    projectRepositories.value = []
    recentCommits.value = []
    return
  }
  try {
    const resp = await apiCall<{ list?: ProjectCodeRepoItem[] }>(
      c => c.get<{ list?: ProjectCodeRepoItem[] }>(trainingEndpoints.code.repositories(pid)),
      { silent: true },
    )
    const repos = Array.isArray(resp?.list) ? resp.list : []
    projectRepositories.value = repos
    const repo = repos.find((item) => item.is_managed) || repos[0] || null
    if (!repo?.id) {
      recentCommits.value = []
      return
    }
    loadingCommits.value = true
    const commitResp = await apiCall<{ list?: ProjectCommitItem[] }>(
      c => c.get<{ list?: ProjectCommitItem[] }>(
        trainingEndpoints.code.commits(repo.id, pid, { branch: repo.default_branch || 'main', limit: 10 }),
      ),
      { silent: true },
    )
    const commits = Array.isArray(commitResp?.list) ? commitResp.list : []
    recentCommits.value = commits
    if (linkCodeReference.value && props.modelValue) {
      applyCodeReference(repo, commits[0]?.sha || '')
    }
  } catch {
    projectRepositories.value = []
    recentCommits.value = []
  } finally {
    loadingCommits.value = false
  }
}

function applyCodeReference(repo: ProjectCodeRepoItem | null, commitSha: string): void {
  if (!repo) return
  emit('update:form', {
    ...form.value,
    git_repo: (repo.repo_url || repo.name || '').trim(),
    git_commit_sha: commitSha.trim(),
  })
}

function onToggleCodeReference(enabled: unknown): void {
  const active = Boolean(enabled)
  linkCodeReference.value = active
  if (!active) {
    emit('update:form', {
      ...form.value,
      git_repo: '',
      git_commit_sha: '',
    })
    return
  }
  applyCodeReference(selectedRepository.value, recentCommits.value[0]?.sha || '')
}

/** 将输入组件回传值规范化为字符串。 */
function normalizeValue(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

/** 更新单个实验字段并标记 touched。 */
function updateField(key: keyof TrainingExperimentFormModel, value: unknown): void {
  touched.value[key] = true
  emit('update:form', {
    ...form.value,
    [key]: normalizeValue(value),
  })
}

/** 同步 v-dialog 状态，提交中禁止关闭。 */
function handleDialogModelUpdate(value: boolean): void {
  if (!value && props.submitting) return
  emit('update:modelValue', value)
}

/** 关闭实验创建弹窗。 */
function close(): void {
  if (props.submitting) return
  emit('update:modelValue', false)
}

/** 校验表单并通知父组件调用真实创建实验 API。 */
function submit(): void {
  if (!isValid.value || props.submitting) {
    touched.value.name = true
    return
  }
  emit('submit')
}
</script>

<style scoped>
.training-experiment-form {
  border-radius: var(--sm-radius, 8px);
}

.training-experiment-form__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 10px 18px;
  overflow: visible;
  white-space: normal;
}

.training-experiment-form__icon {
  display: inline-flex;
  flex: 0 0 28px;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
}

.training-experiment-form__title {
  flex: 1 1 auto;
  min-width: 0;
}

.training-experiment-form__close {
  flex: 0 0 auto;
  margin-inline-start: auto;
}

.training-experiment-form__title h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  letter-spacing: 0;
}

.training-experiment-form__title p {
  margin: 2px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  line-height: 1.35;
}

.training-experiment-form__body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px 18px;
}

.training-experiment-form__code-ref {
  display: grid;
  gap: 10px;
  padding: 12px 14px;
  border-radius: var(--sm-radius, 8px);
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 22%, rgb(var(--v-theme-surface)));
}

.training-experiment-form__code-ref-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.training-experiment-form__code-ref-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.88);
}

.training-experiment-form__code-ref-body {
  display: grid;
  gap: 10px;
}

.training-experiment-form__code-ref-repo {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.training-experiment-form__code-ref-repo-name {
  font-size: 12.5px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.training-experiment-form__code-ref-url {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  overflow-wrap: anywhere;
}

.training-experiment-form__field {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.training-experiment-form__field label {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
}

.training-experiment-form__field label span {
  margin-left: 3px;
  color: rgb(var(--v-theme-error));
}

.training-experiment-form__actions {
  justify-content: flex-end;
  gap: 8px;
  padding: 12px 20px;
}

@media (max-width: 720px) {
  .training-experiment-form__header {
    padding: 14px 16px;
  }

  .training-experiment-form__body {
    gap: 14px;
    padding: 16px;
  }

  .training-experiment-form__actions {
    flex-direction: column-reverse;
    padding: 12px 16px;
  }

  .training-experiment-form__actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
