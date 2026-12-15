<template>
  <section class="git-push" data-test="dataset-git-push-credentials">
    <div
      class="git-push__status"
      :class="{
        'git-push__status--expired': expired && state !== 'uploaded',
        'git-push__status--received': state === 'uploaded',
      }"
      role="status"
    >
      <v-icon :icon="statusIcon" size="20" aria-hidden="true" />
      <span class="git-push__status-text">{{ statusText }}</span>
      <v-chip
        v-if="state !== 'uploading'"
        size="small"
        :color="statusColor"
        variant="tonal"
        aria-live="polite"
      >
        {{ countdownLabel }}
      </v-chip>
      <v-spacer />
      <v-btn
        size="small"
        variant="text"
        prepend-icon="mdi-refresh"
        :loading="refreshing"
        data-test="dataset-git-refresh"
        @click="$emit('refresh')"
      >{{ t('training_core.datasetUpload.gitPush.refresh', '刷新凭证') }}</v-btn>
    </div>

    <div class="git-push__command-block">
      <div class="git-push__command-heading">
        <span>{{ t('training_core.datasetUpload.gitPush.commandTitle', '推送命令') }}</span>
        <v-btn
          size="small"
          variant="tonal"
          :prepend-icon="copied ? 'mdi-check' : 'mdi-content-copy'"
          :disabled="expired && state !== 'uploaded'"
          data-test="dataset-git-copy"
          @click="copyCommand"
        >{{ copied
          ? t('training_core.datasetUpload.gitPush.copied', '已复制')
          : t('training_core.datasetUpload.gitPush.copy', '复制命令') }}</v-btn>
      </div>
      <pre class="git-push__command" data-test="dataset-git-command"><code>{{ maskedCommand }}</code></pre>
    </div>

    <p class="git-push__hint">
      {{ t('training_core.datasetUpload.gitPush.hint', '在本地仓库执行以上命令；推送完成后返回此处点击“确认上传完成”。') }}
    </p>
    <p v-if="maxBytes && maxBytes > 0" class="git-push__limits">
      {{ t('training_core.datasetUpload.gitPush.limits', '单个版本上限 {size}。', { size: formatSize(maxBytes) }) }}
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatSize } from '../composables/useFormatting.ts'

type GitPushState = 'none' | 'pending' | 'uploading' | 'uploaded' | 'expired'

const props = defineProps<{
  pushUrl: string
  token: string
  expiresAt: number
  state: GitPushState
  receivedBytes: number
  commit?: string
  maxBytes?: number
  refreshing?: boolean
}>()

defineEmits<{
  (e: 'refresh'): void
}>()

const { t } = useTrainingI18n()
const { showSuccess, showError } = useTrainingApi()
const remainingSeconds = ref(0)
const copied = ref(false)
let deadline = 0
let timer: ReturnType<typeof setInterval> | undefined
let copyTimer: ReturnType<typeof setTimeout> | undefined

const expired = computed(() =>
  props.state === 'expired'
  || (remainingSeconds.value <= 0 && props.state !== 'uploaded' && props.state !== 'uploading')
)
const statusColor = computed(() => {
  if (props.state === 'uploaded') return 'success'
  if (expired.value) return 'warning'
  if (props.state === 'uploading') return 'info'
  return 'primary'
})
const statusIcon = computed(() => {
  if (props.state === 'uploaded') return 'mdi-check-circle-outline'
  if (expired.value) return 'mdi-alert-circle-outline'
  if (props.state === 'uploading') return 'mdi-cloud-download-outline'
  return 'mdi-key-variant'
})
const statusText = computed(() => {
  if (props.state === 'uploaded') {
    return props.commit
      ? t('training_core.datasetUpload.gitPush.receivedWithCommit', '服务端已接收（{commit}）', {
          commit: props.commit.slice(0, 8),
        })
      : t('training_core.datasetUpload.gitPush.received', '服务端已接收')
  }
  if (props.state === 'uploading') {
    return t('training_core.datasetUpload.gitPush.uploading', '正在接收 {size}', {
      size: formatSize(props.receivedBytes),
    })
  }
  if (expired.value) {
    return t('training_core.datasetUpload.gitPush.expired', '临时推送凭证已过期')
  }
  return t('training_core.datasetUpload.gitPush.issued', '已签发临时推送凭证')
})
const countdownLabel = computed(() => {
  const total = Math.max(0, remainingSeconds.value)
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return t('training_core.datasetUpload.gitPush.expiresIn', '有效期剩余 {time}', {
    time: `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`,
  })
})
const maskedCommand = computed(() => buildCommand('••••••••'))
const fullCommand = computed(() => buildCommand(encodeURIComponent(props.token)))

function buildCommand(secret: string): string {
  const fallback = `git push ${props.pushUrl} HEAD:main`
  try {
    const parsed = new URL(props.pushUrl)
    const scheme = parsed.protocol === 'https:' ? 'https' : 'http'
    return `git push ${scheme}://oauth2:${secret}@${parsed.host}${parsed.pathname} HEAD:main`
  } catch {
    return fallback
  }
}

function resetCountdown(): void {
  if (timer) {
    clearInterval(timer)
    timer = undefined
  }
  deadline = Math.max(0, Number(props.expiresAt) || 0) * 1000
  tick()
  timer = setInterval(tick, 1000)
}

function tick(): void {
  remainingSeconds.value = Math.max(0, Math.ceil((deadline - Date.now()) / 1000))
  if (remainingSeconds.value <= 0 && timer) {
    clearInterval(timer)
    timer = undefined
  }
}

async function copyText(value: string): Promise<void> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(value)
    return
  }
  const textarea = document.createElement('textarea')
  textarea.value = value
  textarea.setAttribute('readonly', 'true')
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  document.body.appendChild(textarea)
  textarea.select()
  try {
    if (!document.execCommand('copy')) throw new Error('copy failed')
  } finally {
    document.body.removeChild(textarea)
  }
}

async function copyCommand(): Promise<void> {
  if (expired.value && props.state !== 'uploaded') {
    showError(t('training_core.datasetUpload.gitPush.expiredRefresh', '凭证已过期，请先刷新凭证'))
    return
  }
  try {
    await copyText(fullCommand.value)
    copied.value = true
    showSuccess(t('training_core.datasetUpload.gitPush.copied', '已复制'))
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copied.value = false }, 1600)
  } catch {
    showError(t('training_core.datasetUpload.gitPush.copyFailed', '复制失败，请手动选择命令'))
  }
}

watch(() => props.expiresAt, resetCountdown, { immediate: true })
onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
  if (copyTimer) clearTimeout(copyTimer)
  timer = undefined
  copyTimer = undefined
})
</script>

<style scoped>
.git-push {
  display: grid;
  gap: 12px;
  min-width: 0;
}

.git-push__status {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  padding: 10px 12px;
  border: 1px solid rgba(var(--v-theme-primary), 0.35);
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-primary));
}

.git-push__status--received {
  border-color: rgba(var(--v-theme-success), 0.35);
  background: rgba(var(--v-theme-success), 0.08);
  color: rgb(var(--v-theme-success));
}

.git-push__status--expired {
  border-color: rgba(var(--v-theme-warning), 0.4);
  background: rgba(var(--v-theme-warning), 0.1);
  color: rgb(var(--v-theme-warning));
}

.git-push__status-text {
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
  min-width: 0;
}

.git-push__command-block {
  min-width: 0;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 8px;
  background: rgba(var(--v-theme-on-surface), 0.04);
  padding: 10px 12px;
}

.git-push__command-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.65);
}

.git-push__command {
  margin: 0;
  padding: 10px;
  overflow-x: auto;
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: rgb(var(--v-theme-on-surface));
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-all;
}

.git-push__hint,
.git-push__limits {
  margin: 0;
  font-size: 13px;
  line-height: 1.5;
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.git-push__limits {
  margin-top: -4px;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

@media (max-width: 600px) {
  .git-push__status {
    flex-wrap: wrap;
  }

  .git-push__command-heading {
    align-items: flex-start;
    flex-wrap: wrap;
  }
}
</style>
