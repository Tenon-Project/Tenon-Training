<template>
  <div class="job-entrypoint-editor">
    <div class="job-entrypoint-editor__command">
      <textarea
        :id="editorId"
        ref="commandEditor"
        :value="modelValue"
        name="entrypoint"
        :readonly="readOnly"
        rows="3"
        class="job-entrypoint-editor__editor"
        :aria-label="t('training_core.jobSubmit.fields.entrypoint', '入口命令')"
        :aria-invalid="visibleErrorMessages.length ? 'true' : undefined"
        :aria-describedby="descriptionIds || undefined"
        :aria-autocomplete="readOnly ? undefined : 'list'"
        :aria-controls="suggestionsOpen ? listId : undefined"
        :aria-activedescendant="suggestionsOpen ? optionId(activeIndex) : undefined"
        spellcheck="false"
        autocorrect="off"
        autocapitalize="none"
        autocomplete="off"
        @input="onInput"
        @click="refreshCompletion"
        @select="refreshCompletion"
        @focus="onFocus"
        @blur="closeCompletion"
        @keydown="onKeydown"
        @keyup="onKeyup"
        @compositionstart="onCompositionStart"
        @compositionend="onCompositionEnd"
      />
      <ul v-if="suggestionsOpen" :id="listId" role="listbox"
        :aria-label="t('training_core.jobSubmit.datasets.placeholderHelp', '数据集目录变量', { prefix: DATASET_PLACEHOLDER_PREFIX })"
        class="job-entrypoint-editor__suggestions">
        <li v-for="(reference, index) in suggestions" :id="optionId(index)" :key="reference.id"
          role="option" :aria-selected="activeIndex === index"
          :class="{ 'job-entrypoint-editor__suggestion--active': activeIndex === index }"
          @pointerdown.prevent @click="complete(reference)">
          <v-icon icon="mdi-database-outline" size="17" aria-hidden="true" />
          <span class="job-entrypoint-editor__suggestion-text"><strong>{{ reference.label }}</strong><code>{{ reference.token }}</code></span>
        </li>
      </ul>
    </div>
    <div v-if="visibleErrorMessages.length" :id="errorId" class="job-entrypoint-editor__errors text-error text-caption">
      <div v-for="message in visibleErrorMessages" :key="message">{{ message }}</div>
    </div>
    <div v-if="!readOnly && references.length" class="job-entrypoint-editor__references">
      <div :id="helpId" class="text-caption text-medium-emphasis">
        {{ t('training_core.jobSubmit.datasets.placeholderHelp', '数据集目录变量：点击插入到光标处，也可输入 {prefix} 后选择补全。执行时替换为实际目录。', { prefix: DATASET_PLACEHOLDER_PREFIX }) }}
      </div>
      <div class="job-entrypoint-editor__buttons">
        <div v-for="reference in references" :key="reference.id" class="job-entrypoint-editor__reference">
          <button type="button" class="job-entrypoint-editor__insert"
            :aria-label="t('training_core.jobSubmit.datasets.insertPlaceholder', '插入 {name}', { name: reference.label })"
            :title="reference.token" @pointerdown.prevent @click="insert(reference)">
            <v-icon icon="mdi-plus" size="15" aria-hidden="true" />
            <span>{{ reference.label }}</span>
          </button>
          <button type="button" class="job-entrypoint-editor__copy"
            :title="t('training_core.jobSubmit.datasets.copyPlaceholder', '复制 {name} 变量', { name: reference.label })"
            :aria-label="t('training_core.jobSubmit.datasets.copyPlaceholder', '复制 {name} 变量', { name: reference.label })"
            @click="copy(reference)">
            <v-icon icon="mdi-content-copy" size="15" aria-hidden="true" />
          </button>
        </div>
      </div>
      <div v-if="statusText" class="text-caption" role="status">{{ statusText }}</div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, useId, watch } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { DATASET_PLACEHOLDER_PREFIX, type DatasetPlaceholder } from '../utils/datasetPlaceholder.ts'
import { canInsertCommandLiteral, commandCompletionRange, type CommandCompletionRange } from '../utils/commandCompletion.ts'

const props = defineProps<{
  modelValue: string
  references: DatasetPlaceholder[]
  readOnly: boolean
  errorMessages: string[]
}>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()
const { t } = useTrainingI18n()
const { showSuccess, showWarning } = useTrainingApi()
const editorId = useId()
const listId = editorId + '-dataset-completions'
const helpId = editorId + '-dataset-help'
const errorId = editorId + '-errors'
const optionId = (index: number) => listId + '-' + index
const descriptionIds = computed(() => [
  visibleErrorMessages.value.length ? errorId : '',
  !props.readOnly && props.references.length ? helpId : '',
].filter(Boolean).join(' '))
const commandEditor = ref<HTMLTextAreaElement | null>(null)
const statusText = ref('')
const activeRange = ref<CommandCompletionRange | null>(null)
const activeIndex = ref(0)
const focused = ref(false)
const composing = ref(false)
const dismissed = ref(false)
const suggestions = computed(() => {
  if (!activeRange.value || props.readOnly) return []
  const query = activeRange.value.query.toLowerCase()
  return props.references.filter(reference => !query
    || reference.token.slice(DATASET_PLACEHOLDER_PREFIX.length).toLowerCase().startsWith(query)
    || reference.label.toLowerCase().includes(query))
})
const suggestionsOpen = computed(() => focused.value && !composing.value && !dismissed.value && suggestions.value.length > 0)
// Typing a valid prefix is not an error while its local choices are open.
// Parent validation/blockers remain authoritative and reappear on blur/Escape.
const visibleErrorMessages = computed(() => {
  const incomplete = t('training_core.jobSubmit.datasets.placeholderMalformed', '数据集目录变量格式不完整或无效，请使用选定数据集的快捷填充。')
  return suggestionsOpen.value ? props.errorMessages.filter(message => message !== incomplete) : props.errorMessages
})
watch(() => props.references, () => { statusText.value = ''; activeIndex.value = 0; refreshCompletion() })
watch(() => props.readOnly, value => { if (value) closeCompletion() })
function refreshCompletion() {
  const el = commandEditor.value
  if (!el || props.readOnly || composing.value || !focused.value || el.selectionStart !== el.selectionEnd) {
    activeRange.value = null
    return
  }
  const next = commandCompletionRange(el.value, el.selectionStart)
  const current = activeRange.value
  if (current?.start !== next?.start || current?.end !== next?.end || current?.query !== next?.query) {
    activeIndex.value = 0
    dismissed.value = false
  }
  activeRange.value = next
}
function onFocus() { focused.value = true; dismissed.value = false; refreshCompletion() }
function closeCompletion() { focused.value = false; activeRange.value = null; activeIndex.value = 0 }
function onInput(event: Event) {
  const el = event.target as HTMLTextAreaElement
  if (props.readOnly) return
  emit('update:modelValue', el.value)
  statusText.value = ''
  dismissed.value = false
  refreshCompletion()
}
function onCompositionStart() { composing.value = true; activeRange.value = null }
function onCompositionEnd() { composing.value = false; refreshCompletion() }
function onKeyup(event: KeyboardEvent) {
  if (event.key !== 'Escape' && event.key !== 'ArrowDown' && event.key !== 'ArrowUp') refreshCompletion()
}
function onKeydown(event: KeyboardEvent) {
  // IME confirmation remains native (Safari's legacy keyCode 229 fallback).
  if (!suggestionsOpen.value || event.isComposing || composing.value || event.keyCode === 229
    || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()
    const count = suggestions.value.length
    activeIndex.value = (activeIndex.value + (event.key === 'ArrowDown' ? 1 : count - 1)) % count
    void nextTick(() => document.getElementById(optionId(activeIndex.value))?.scrollIntoView?.({ block: 'nearest' }))
  } else if (event.key === 'Enter') {
    const reference = suggestions.value[activeIndex.value]
    if (reference) { event.preventDefault(); complete(reference) }
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    dismissed.value = true
  }
}
function selectedReference(reference: DatasetPlaceholder) {
  return !props.readOnly && props.references.some(item => item.id === reference.id && item.token === reference.token)
}
function applyLiteral(reference: DatasetPlaceholder, range?: CommandCompletionRange) {
  const el = commandEditor.value
  if (!el || !selectedReference(reference)) return
  const start = range?.start ?? el.selectionStart
  const end = range?.end ?? el.selectionEnd
  if (!canInsertCommandLiteral(el.value, start, end, reference.token)) {
    statusText.value = t('training_core.jobSubmit.validation.entrypointTooLong', '规范化后的入口命令不能超过 500 个字符')
    return
  }
  el.setRangeText(reference.token, start, end, 'end')
  const nextValue = el.value
  const cursor = start + reference.token.length
  activeRange.value = null
  dismissed.value = true
  emit('update:modelValue', nextValue)
  statusText.value = t('training_core.jobSubmit.datasets.placeholderInserted', '已插入 {name}', { name: reference.label })
  void nextTick(() => {
    if (commandEditor.value !== el) return
    el.focus()
    el.setSelectionRange(cursor, cursor)
  })
}
function insert(reference: DatasetPlaceholder) { applyLiteral(reference) }
function complete(reference: DatasetPlaceholder) {
  const el = commandEditor.value
  // Re-check current caret and selected dataset before each literal mutation.
  if (!el || !suggestionsOpen.value || el.selectionStart !== el.selectionEnd
    || !suggestions.value.some(item => item.id === reference.id && item.token === reference.token)) return
  const range = commandCompletionRange(el.value, el.selectionStart)
  if (range) applyLiteral(reference, range)
}
async function copy(reference: DatasetPlaceholder) {
  if (!selectedReference(reference)) return
  statusText.value = ''
  try {
    await navigator.clipboard.writeText(reference.token)
    if (selectedReference(reference)) showSuccess(t('training_core.jobSubmit.datasets.placeholderCopied', '已复制 {name} 变量', { name: reference.label }))
  } catch {
    if (selectedReference(reference)) showWarning(t('training_core.jobSubmit.datasets.placeholderCopyFailed', '无法复制，请在命令框输入 {prefix} 后选择补全。', { prefix: DATASET_PLACEHOLDER_PREFIX }))
  }
}
</script>

<style scoped>
.job-entrypoint-editor, .job-entrypoint-editor__editor { width: 100%; min-width: 0; }
.job-entrypoint-editor__command { position: relative; }
.job-entrypoint-editor__editor {
  display: block; box-sizing: border-box; padding: 10px 12px;
  min-block-size: 96px; max-block-size: 50vh; resize: vertical;
  background: rgb(var(--v-theme-surface)); color: rgb(var(--v-theme-on-surface));
  border: 1px solid rgba(var(--v-theme-on-surface), .42); border-radius: 6px;
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: max(1rem, 1em); line-height: 1.45;
}
.job-entrypoint-editor__editor[aria-invalid='true'] { border-color: rgb(var(--v-theme-error)); }
.job-entrypoint-editor__editor:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 1px; }
.job-entrypoint-editor__suggestions {
  display: grid; list-style: none; margin: 4px 0 0; padding: 4px;
  max-block-size: 190px; overflow: auto; border: 1px solid rgba(var(--v-theme-on-surface), .32);
  border-radius: 6px; background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface)); box-shadow: 0 2px 8px rgba(var(--v-theme-on-surface), .08);
}
.job-entrypoint-editor__suggestions li { display: flex; gap: 8px; align-items: center; min-block-size: 40px; padding: 7px 9px; cursor: pointer; border-radius: 4px; }
.job-entrypoint-editor__suggestion--active, .job-entrypoint-editor__suggestions li:hover { background: rgba(var(--v-theme-primary), .13); }
.job-entrypoint-editor__suggestion-text { display: grid; min-width: 0; overflow-wrap: anywhere; gap: 2px; font-size: .875rem; }
.job-entrypoint-editor__suggestion-text code { font-size: .75rem; opacity: .8; }
.job-entrypoint-editor__errors { margin-block-start: 4px; overflow-wrap: anywhere; }
.job-entrypoint-editor__references { display: grid; gap: 6px; margin-block-start: 4px; }
.job-entrypoint-editor__buttons { display: flex; flex-wrap: wrap; gap: 6px; min-width: 0; }
.job-entrypoint-editor__reference {
  display: inline-flex; align-items: stretch; max-width: 100%; min-width: 0;
  border: 1px solid rgba(var(--v-border-color), .4); border-radius: 6px;
}
.job-entrypoint-editor__insert, .job-entrypoint-editor__copy {
  display: inline-flex; align-items: center; justify-content: center; gap: 4px;
  min-block-size: 28px; min-inline-size: 28px; padding-inline: 8px;
  color: rgb(var(--v-theme-primary)); font-size: .75rem; text-align: start;
}
.job-entrypoint-editor__insert { overflow-wrap: anywhere; min-width: 0; }
.job-entrypoint-editor__copy { border-inline-start: 1px solid rgba(var(--v-border-color), .4); flex-shrink: 0; }
.job-entrypoint-editor__insert:hover, .job-entrypoint-editor__copy:hover { background: rgba(var(--v-theme-primary), .1); }
.job-entrypoint-editor__insert:focus-visible, .job-entrypoint-editor__copy:focus-visible { outline: 2px solid rgb(var(--v-theme-primary)); outline-offset: 2px; }
@media (pointer: coarse) {
  .job-entrypoint-editor__suggestions li { min-block-size: 48px; }
  .job-entrypoint-editor__insert, .job-entrypoint-editor__copy { min-block-size: 48px; min-inline-size: 48px; }
}
</style>
