<template>
  <div class="cred-field" :class="{ 'cred-field--compact': compact }">
    <div class="cred-field__label">{{ label }}</div>
    <div class="cred-field__value">
      <code>{{ displayValue }}</code>
      <div class="cred-field__actions">
        <v-btn
          v-if="sensitive"
          icon
          size="x-small"
          variant="text"
          @click="revealed = !revealed"
          :aria-label="revealed ? t('training_core.credField.actions.hide', '隐藏') : t('training_core.credField.actions.show', '显示')"
          :title="revealed ? t('training_core.credField.actions.hide', '隐藏') : t('training_core.credField.actions.show', '显示')"
        >
          <v-icon size="small">{{ revealed ? 'mdi-eye-off' : 'mdi-eye' }}</v-icon>
        </v-btn>
        <v-btn
          icon
          size="x-small"
          variant="text"
          :aria-label="t('training_core.credField.actions.copy', '复制') + label"
          :title="copied ? t('training_core.credField.actions.copied', '已复制') : t('training_core.credField.actions.copy', '复制')"
          @click="copy"
        >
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
  compact?: boolean
}>()

const { t } = useTrainingI18n()
const revealed = ref(false)
const copied = ref(false)

const displayValue = computed(() => {
  if (props.sensitive && !revealed.value) {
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
  min-width: 0;
}

.cred-field__label {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  margin-bottom: 2px;
}

.cred-field__value {
  display: flex;
  min-width: 0;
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
  min-width: 0;
  margin: 0;
  font-family: 'JetBrains Mono', 'Menlo', monospace;
  font-size: 12px;
  background: transparent;
  white-space: nowrap;
  overflow: auto;
}

.cred-field__actions {
  display: flex;
  gap: 2px;
  flex-shrink: 0;
}

.cred-field--compact {
  display: grid;
  grid-template-columns: minmax(88px, 0.28fr) minmax(0, 1fr);
  align-items: center;
  gap: 12px;
}

.cred-field--compact .cred-field__label {
  margin: 0;
}

.cred-field--compact .cred-field__value {
  background: transparent;
  border: 0;
  padding: 0;
}

@media (max-width: 600px) {
  .cred-field--compact {
    grid-template-columns: minmax(0, 1fr);
    gap: 3px;
  }
}
</style>
