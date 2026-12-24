<template>
  <section class="code-inline-editor">
    <header class="code-inline-editor__header">
      <div class="code-inline-editor__tabs" v-if="isMarkdown" role="group" :aria-label="t('training_core.codeWorkspace.editor.content', '文件内容')">
        <button type="button" class="code-inline-editor__tab" :class="{ 'is-active': editorMode === 'edit' }" :aria-pressed="editorMode === 'edit'" @click="editorMode = 'edit'">{{ t('training_core.codeWorkspace.editor.editTab', '编辑') }}</button>
        <button type="button" class="code-inline-editor__tab" :class="{ 'is-active': editorMode === 'preview' }" :aria-pressed="editorMode === 'preview'" @click="editorMode = 'preview'">{{ t('training_core.codeWorkspace.files.previewMode', '预览') }}</button>
      </div>
      <div v-else class="code-inline-editor__identity">
        <v-icon icon="mdi-file-code-outline" size="18" aria-hidden="true" />
        <span>{{ file.path.split('/').at(-1) }}</span>
      </div>
      <div class="code-inline-editor__actions">
        <v-btn size="small" type="button" variant="outlined" :disabled="saving" @click="cancel">{{ t('training_core.codeWorkspace.editor.cancelChanges', '取消修改') }}</v-btn>
        <v-btn type="button" size="small" color="primary" variant="flat" :disabled="!canPrepare" :loading="saving" @click="commitDialog = true">
          {{ t('training_core.codeWorkspace.editor.commit', '提交修改') }}
        </v-btn>
      </div>
    </header>
    <v-dialog v-model="commitDialog" max-width="440" :persistent="saving" :aria-labelledby="dialogTitleId">
      <v-card class="code-inline-editor__dialog">
        <v-card-title :id="dialogTitleId">{{ t('training_core.codeWorkspace.editor.commit', '提交修改') }}</v-card-title>
        <form :id="formId" class="code-inline-editor__form" method="post" :action="trainingEndpoints.code.commitFile(repositoryId)" @submit.prevent="save">
          <v-card-text>
            <v-text-field v-model="message" name="message" :label="t('training_core.codeWorkspace.editor.message', '提交说明')" :placeholder="t('training_core.codeWorkspace.editor.autoMessage', '留空时自动生成')" variant="outlined" density="compact" maxlength="200" counter autofocus :disabled="saving"
              :error-messages="invalidMessage ? [t('training_core.codeWorkspace.editor.invalidMessage', '提交说明不能含控制字符。')] : []" />
            <p class="code-inline-editor__metrics"><v-icon icon="mdi-source-branch" size="15" aria-hidden="true" /> {{ branch }} · {{ formatSize(editBytes) }}</p>
            <v-alert v-if="error && commitDialog" role="alert" type="error" variant="tonal" density="compact" class="mt-3">{{ error }}</v-alert>
          </v-card-text>
          <v-card-actions class="code-inline-editor__dialog-actions">
            <v-spacer />
            <v-btn type="button" variant="text" :disabled="saving" @click="commitDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
            <v-btn type="submit" color="primary" variant="flat" :loading="saving" :disabled="!canSave">{{ t('training_core.codeWorkspace.editor.commit', '提交修改') }}</v-btn>
          </v-card-actions>
        </form>
      </v-card>
    </v-dialog>
    <v-alert v-if="editBytes > MAX_EDIT_BYTES" type="warning" variant="tonal" density="compact" class="mx-3 mb-2">
      {{ t('training_core.codeWorkspace.editor.tooLarge', '修改内容超过 512 KiB，无法提交。') }}
    </v-alert>
    <v-alert v-if="mixedEndings" type="warning" variant="tonal" density="compact" class="mx-3 mb-2">
      {{ t('training_core.codeWorkspace.editor.mixed', '原文件含混合换行符，提交时将统一为 LF。') }}
    </v-alert>
    <v-alert v-if="error && !commitDialog" type="error" variant="tonal" density="compact" class="mx-3 mb-2" role="alert">
      {{ error }}
    </v-alert>
    <div v-if="conflict" class="code-inline-editor__conflict">
      <v-btn variant="text" size="small" :loading="loadingLatest" @click="loadLatest">{{ t('training_core.codeWorkspace.editor.viewLatest', '查看最新内容') }}</v-btn>
      <v-btn variant="text" size="small" @click="copyDraft">{{ t('training_core.codeWorkspace.editor.copyDraft', '复制当前草稿') }}</v-btn>
      <pre v-if="latestText !== null" class="code-inline-editor__latest">{{ latestText }}</pre>
    </div>
    <DatasetCardMarkdown v-if="isMarkdown && editorMode === 'preview'" :source="text" :show-header="false" class="code-inline-editor__preview" />
    <PluginCodeEditor v-show="editorMode === 'edit'" v-model="text" :language="language" :read-only="saving || !allowed" :inline-completion="false" :aria-label="t('training_core.codeWorkspace.editor.content', '文件内容')" />
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId, watch } from 'vue'
import { PluginCodeEditor, detectPluginEditorLanguage } from '@tenon/plugin-ui'
import { useTrainingApi, trainingApiErrorMessage, trainingApiErrorStatus } from '../../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { formatSize } from '../../composables/useFormatting.ts'
import { trainingEndpoints } from '../../composables/trainingEndpoints.ts'
import { parseCodeCommitList, parseCodeFileContent, type CodeFileContent } from '../../composables/codeDeliveryParsers.ts'
import { isMarkdownFilePath } from '../../utils/codeSyntaxHighlight.ts'
import DatasetCardMarkdown from '../DatasetCardMarkdown.vue'
import { MAX_EDIT_BYTES, editableCodeText, normalizeCodeText, serializeCodeText, mixedCodeEndings } from '../../utils/codeFileEditing.ts'

const props = defineProps<{ projectId: string; repositoryId: string; branch: string; file: CodeFileContent; allowed: boolean }>()
const emit = defineEmits<{ cancel: []; saved: [commit: string, path: string] }>()
const { t } = useTrainingI18n()
const { apiCall, showSuccess, confirm } = useTrainingApi()
const formId = useId()
const dialogTitleId = useId()
const commitDialog = ref(false)
const editorMode = ref<'edit' | 'preview'>('edit')
const isMarkdown = computed(() => isMarkdownFilePath(props.file.path))
const original = editableCodeText(props.file) ?? ''
const text = ref(normalizeCodeText(original))
const language = computed(() => detectPluginEditorLanguage(props.file.path))
const message = ref('')
const saving = ref(false)
const error = ref('')
const conflict = ref(false)
const uncertain = ref(false)
const latestText = ref<string | null>(null)
const loadingLatest = ref(false)
const mixedEndings = mixedCodeEndings(original)
const serialized = computed(() => serializeCodeText(original, text.value))
const editBytes = computed(() => new TextEncoder().encode(serialized.value).byteLength)
const dirty = computed(() => normalizeCodeText(original) !== text.value)
const canPrepare = computed(() => props.allowed && dirty.value && serialized.value !== original && editBytes.value <= MAX_EDIT_BYTES
  && !serialized.value.includes('\0') && !saving.value && !conflict.value)
const invalidMessage = computed(() => Boolean(message.value.trim()) && Array.from(message.value).some(char => char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127))
const canSave = computed(() => canPrepare.value && message.value.length <= 200 && !invalidMessage.value)

async function allowNavigation(): Promise<boolean> {
  if (saving.value) return false
  if (!dirty.value) return true
  return confirm(t('training_core.codeWorkspace.editor.discard', '放弃文件修改？'), t('training_core.codeWorkspace.editor.discardHint', '未提交的内容将丢失。'), 'warning')
}
async function cancel(): Promise<void> { if (await allowNavigation()) emit('cancel') }
async function save(): Promise<void> {
  if (!canSave.value) return
  saving.value = true
  error.value = ''
  try {
    const result = await apiCall<{ commit: string; branch: string; path: string }>(client => client.post(
      trainingEndpoints.code.commitFile(props.repositoryId), {
        project_id: props.projectId,
        branch: props.branch,
        path: props.file.path,
        base_commit: props.file.commit,
        content: serialized.value,
        message: message.value.trim() ? message.value : '',
      }, { timeout: 60000 },
    ), { silent: true })
    if (!result || !/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(result.commit) || result.commit === props.file.commit
      || result.branch !== props.branch || result.path !== props.file.path) throw new Error(t('training_core.codeWorkspace.editor.invalidReceipt', '无法确认提交结果，请查看最新提交后再操作。'))
    commitDialog.value = false
    showSuccess(t('training_core.codeWorkspace.editor.saved', '修改已提交'))
    emit('saved', result.commit, result.path)
  } catch (err) {
    const status = trainingApiErrorStatus(err)
    uncertain.value = status === null || status >= 500
    conflict.value = status === 409 || uncertain.value
    if (conflict.value) commitDialog.value = false
    error.value = uncertain.value
      ? t('training_core.codeWorkspace.editor.resultUncertain', '暂未确认提交结果，草稿已保留。请先查看最新内容，不要重复提交。')
      : conflict.value
        ? t('training_core.codeWorkspace.editor.conflict', '当前分支已更新，草稿已保留。请查看最新内容，复制草稿后重新编辑。')
        : trainingApiErrorMessage(err, t('training_core.codeWorkspace.editor.failed', '提交失败，草稿已保留。'))
  } finally { saving.value = false }
}
async function loadLatest(): Promise<void> {
  if (loadingLatest.value || !props.allowed) return
  loadingLatest.value = true
  latestText.value = null
  try {
    const commits = parseCodeCommitList(await apiCall<unknown>(client => client.get(
      trainingEndpoints.code.commits(props.repositoryId, props.projectId, { ref: props.branch, limit: 30 }),
    ), { silent: true }))
    const head = commits.list[0]?.sha
    if (!head) throw new Error('missing branch head')
    if (head === props.file.commit && uncertain.value) {
      error.value = t('training_core.codeWorkspace.editor.resultStillUncertain', '暂未发现分支更新，请稍后再次查看。当前草稿已保留。')
      return
    }
    if (head === props.file.commit) throw new Error('stale branch')
    const file = parseCodeFileContent(await apiCall<unknown>(client => client.get(
      trainingEndpoints.code.file(props.repositoryId, props.projectId, { commit: head, path: props.file.path }),
    ), { silent: true }))
    if (file.commit !== head || file.path !== props.file.path) throw new Error('file mismatch')
    const candidate = editableCodeText(file)
    if (candidate === null) throw new Error('file unavailable')
    latestText.value = candidate
  } catch {
    error.value = t('training_core.codeWorkspace.editor.latestUnavailable', '暂时无法读取最新内容，当前草稿已保留。')
  } finally { loadingLatest.value = false }
}
async function copyDraft(): Promise<void> {
  try {
    await navigator.clipboard.writeText(serialized.value)
    showSuccess(t('training_core.codeWorkspace.editor.copied', '已复制草稿'))
  } catch {
    error.value = t('training_core.codeWorkspace.editor.copyFailed', '复制失败，请在编辑器中选择草稿并复制。')
  }
}
function beforeUnload(event: BeforeUnloadEvent) {
  if (dirty.value || saving.value) { event.preventDefault(); event.returnValue = '' }
}
watch(() => dirty.value || saving.value, active => {
  if (active) window.addEventListener('beforeunload', beforeUnload)
  else window.removeEventListener('beforeunload', beforeUnload)
})
onBeforeUnmount(() => { window.removeEventListener('beforeunload', beforeUnload) })
defineExpose({ allowNavigation })
</script>

<style scoped>
.code-inline-editor { display: flex; flex-direction: column; flex: 1 1 0; min-width: 0; min-block-size: 0; overflow: auto; background: rgb(var(--v-theme-surface)); }
.code-inline-editor :deep(.code-editor) { flex: 1 1 0; min-block-size: 180px; gap: 0; }
.code-inline-editor :deep(.code-editor__frame) { flex: 1 1 0; height: auto; min-block-size: 0; padding: 0; border: 0; border-radius: 0; }
.code-inline-editor :deep(.code-editor__host) { border-radius: 0; }
.code-inline-editor :deep(.code-editor__footer) { flex: none; padding: 4px 12px; }
.code-inline-editor :deep(.code-editor__footer:empty) { display: none; }
.code-inline-editor__header { flex: none; display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; padding: 8px 12px; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .12); background: rgba(var(--v-theme-on-surface), .025); }
.code-inline-editor__identity, .code-inline-editor__actions, .code-inline-editor__tabs, .code-inline-editor__conflict { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
.code-inline-editor__identity { font-size: 13px; font-weight: 550; overflow-wrap: anywhere; }
.code-inline-editor__identity span { min-width: 0; }
.code-inline-editor__actions { margin-inline-start: auto; }
.code-inline-editor__tab { font-size: 13px; padding: 7px 13px; border-radius: 6px; color: rgba(var(--v-theme-on-surface), .78); min-block-size: 32px; }
.code-inline-editor__tab:hover { background: rgba(var(--v-theme-on-surface), .05); }
.code-inline-editor__tab.is-active { color: rgb(var(--v-theme-on-surface)); background: rgb(var(--v-theme-surface)); font-weight: 650; box-shadow: 0 0 0 1px rgba(var(--v-theme-on-surface), .14); }
.code-inline-editor__preview { flex: 1 1 0; min-block-size: 0; overflow: auto; padding: clamp(12px, 3vw, 32px); }
.code-inline-editor__form { min-width: 0; }
.code-inline-editor__metrics { display: flex; align-items: center; gap: 5px; font-size: .78rem; color: rgba(var(--v-theme-on-surface), .7); overflow-wrap: anywhere; min-width: 0; }
.code-inline-editor__dialog-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.code-inline-editor__conflict { padding: 0 12px 10px; }
.code-inline-editor__latest { flex-basis: 100%; max-height: 220px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; font-size: .8rem; padding: 8px; }
@media (pointer: coarse) { .code-inline-editor__actions :deep(.v-btn), .code-inline-editor__tab { min-height: 42px; } }
</style>
