<template>
  <div class="cred-field">
    <div class="cred-field__label">{{ label }}</div>
    <div class="cred-field__value" :class="{ 'cred-field__value--multiline': multiline }">
      <code v-if="!multiline">{{ displayValue }}</code>
      <pre v-else>{{ displayValue }}</pre>
      <div class="cred-field__actions">
        <v-btn
          v-if="sensitive"
          icon
          size="x-small"
          variant="text"
          @click="revealed = !revealed"
          :title="revealed ? t('training_core.credField.actions.hide', '隐藏') : t('training_core.credField.actions.show', '显示')"
        >
          <v-icon size="small">{{ revealed ? 'mdi-eye-off' : 'mdi-eye' }}</v-icon>
        </v-btn>
        <v-btn icon size="x-small" variant="text" @click="copy" :title="t('training_core.credField.actions.copy', '复制')">
          <v-icon size="small">{{ copied ? 'mdi-check' : 'mdi-content-copy' }}</v-icon>
        </v-btn>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{
  label: string
  value: string
  sensitive?: boolean
  multiline?: boolean
}>()

const { t } = useTrainingI18n()
const revealed = ref(false)
const copied = ref(false)

const displayValue = computed(() => {
  if (props.sensitive && !revealed.value) {
    if (props.multiline) return props.value.split('\n').map(l => l.replace(/./g, '•')).join('\n')
    return '•'.repeat(Math.min(props.value.length, 24))
  }
  return props.value
})

/** 复制真实值到剪贴板，敏感字段即使隐藏也复制原始值。 */
async function copy(): Promise<void> {
  try {
    await navigator.clipboard.writeText(props.value)
    copied.value = true
    setTimeout(() => { copied.value = false }, 1500)
  } catch { /* ignore */ }
}
</script>

<style scoped>
.cred-field {
  margin-bottom: 8px;
}

.cred-field__label {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  margin-bottom: 2px;
}

.cred-field__value {
  display: flex;
  align-items: center;
  gap: 8px;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 6px;
  padding: 6px 10px;
}

.cred-field__value code,
.cred-field__value pre {
  flex: 1;
  margin: 0;
  font-family: 'JetBrains Mono', 'Menlo', monospace;
  font-size: 12px;
  background: transparent;
  word-break: break-all;
  white-space: pre-wrap;
}

.cred-field__value--multiline {
  align-items: flex-start;
}

.cred-field__value--multiline pre {
  max-height: 100px;
  overflow: auto;
}

.cred-field__actions {
  display: flex;
  gap: 2px;
  flex-shrink: 0;
}
</style>
