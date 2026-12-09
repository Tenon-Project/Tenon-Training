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
        <span v-if="copied" class="cred-field__feedback" aria-live="polite">
          {{ t('training_core.credField.actions.copied', '已复制') }}
        </span>
        <span v-else-if="copyFailed" class="cred-field__feedback cred-field__feedback--error" aria-live="polite">
          {{ t('training_core.credField.actions.copyFailed', '复制失败') }}
        </span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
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
const copyFailed = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | undefined

const displayValue = computed(() => {
  if (props.sensitive && !revealed.value) {
    return '•'.repeat(Math.min(props.value.length, 24))
  }
  return props.value
})

/** 复制真实值到剪贴板；局域网 HTTP 下回退到隐藏 textarea。 */
async function copy(): Promise<void> {
  const success = await writeClipboard(props.value)
  copied.value = success
  copyFailed.value = !success
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    copied.value = false
    copyFailed.value = false
  }, 1800)
}

async function writeClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 非安全上下文或权限拒绝时继续走 execCommand 回退。
  }
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.top = '-9999px'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const success = document.execCommand('copy')
    document.body.removeChild(area)
    return success
  } catch {
    return false
  }
}

onBeforeUnmount(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})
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

.cred-field__feedback {
  flex-shrink: 0;
  font-size: 11px;
  color: rgb(var(--v-theme-success));
  white-space: nowrap;
}

.cred-field__feedback--error {
  color: rgb(var(--v-theme-error));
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
