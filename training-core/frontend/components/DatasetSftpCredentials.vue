<template>
  <section class="sftp-credentials" data-test="dataset-sftp-credentials">
    <div class="sftp-credentials__status" :class="{ 'sftp-credentials__status--expired': expired }" role="status">
      <v-icon :icon="expired ? 'mdi-alert-circle-outline' : 'mdi-check-circle-outline'" size="20" aria-hidden="true" />
      <span class="sftp-credentials__status-text">
        {{ expired
          ? t('training_core.datasetUpload.sftp.expired', '临时 SFTP 账号已过期')
          : t('training_core.datasetUpload.sftp.issued', '临时 SFTP 账号已签发') }}
      </span>
      <v-chip
        size="small"
        :color="expired ? 'warning' : 'success'"
        variant="tonal"
        aria-live="polite"
      >{{ countdownLabel }}</v-chip>
      <v-spacer />
      <v-btn
        size="small"
        variant="text"
        prepend-icon="mdi-refresh"
        :loading="refreshing"
        data-test="dataset-sftp-refresh"
        @click="$emit('refresh')"
      >{{ t('training_core.datasetUpload.sftp.refresh', '刷新凭证') }}</v-btn>
    </div>

    <div class="sftp-credentials__grid">
      <CredField
        :label="t('training_core.datasetUpload.credentials.host', '主机')"
        :value="host"
        data-test="dataset-sftp-host"
      />
      <CredField
        :label="t('training_core.datasetUpload.credentials.port', '端口')"
        :value="String(port)"
        data-test="dataset-sftp-port"
      />
      <CredField
        :label="t('training_core.datasetUpload.sftp.username', '临时用户名')"
        :value="username"
        data-test="dataset-sftp-username"
      />
      <CredField
        :label="t('training_core.datasetUpload.sftp.password', '临时密码')"
        :value="password"
        sensitive
        data-test="dataset-sftp-password"
      />
    </div>

    <p class="sftp-credentials__hint">
      {{ t('training_core.datasetUpload.sftp.hint', '使用 FileZilla、WinSCP 或终端连接后，直接将数据集文件或文件夹拖入根目录即可，上传完成后点击下方确认。') }}
    </p>
    <p class="sftp-credentials__limits">
      {{ t('training_core.datasetUpload.sftp.limits', '单文件不超过 1 GiB，单次最多 50000 个文件。') }}
    </p>

    <details class="sftp-credentials__terminal">
      <summary>{{ t('training_core.datasetUpload.sftp.terminal', '终端命令') }}</summary>
      <CredField
        :label="t('training_core.datasetUpload.sftp.command', 'SFTP 命令')"
        :value="terminalCommand"
        compact
        data-test="dataset-sftp-command"
      />
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import CredField from './CredField.vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{
  host: string
  port: number
  username: string
  password: string
  expiresInSeconds: number
  refreshing?: boolean
}>()

defineEmits<{
  (e: 'refresh'): void
}>()

const { t } = useTrainingI18n()
const remainingSeconds = ref(0)
let deadline = 0
let timer: ReturnType<typeof setInterval> | undefined

const expired = computed(() => remainingSeconds.value <= 0)
const countdownLabel = computed(() => {
  const total = Math.max(0, remainingSeconds.value)
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return t('training_core.datasetUpload.sftp.remaining', '剩余 {time}', {
    time: `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`,
  })
})
const terminalCommand = computed(() => `sftp -P ${props.port} ${props.username}@${props.host}`)

function resetCountdown(): void {
  if (timer) {
    clearInterval(timer)
    timer = undefined
  }
  deadline = Date.now() + Math.max(0, Number(props.expiresInSeconds) || 0) * 1000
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

watch(
  [() => props.username, () => props.password, () => props.expiresInSeconds],
  resetCountdown,
  { immediate: true },
)
onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
  timer = undefined
})
</script>

<style scoped>
.sftp-credentials {
  display: grid;
  gap: 12px;
  min-width: 0;
}

.sftp-credentials__status {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  padding: 10px 12px;
  border: 1px solid rgba(var(--v-theme-success), 0.35);
  border-radius: 8px;
  background: rgba(var(--v-theme-success), 0.08);
  color: rgb(var(--v-theme-success));
}

.sftp-credentials__status--expired {
  border-color: rgba(var(--v-theme-warning), 0.4);
  background: rgba(var(--v-theme-warning), 0.1);
  color: rgb(var(--v-theme-warning));
}

.sftp-credentials__status-text {
  font-size: 14px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.sftp-credentials__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 16px;
  min-width: 0;
}

.sftp-credentials__hint {
  margin: 0;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.72);
  line-height: 1.5;
}

.sftp-credentials__limits {
  margin: 0;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.sftp-credentials__terminal {
  min-width: 0;
}

.sftp-credentials__terminal summary {
  cursor: pointer;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  user-select: none;
}

.sftp-credentials__terminal[open] summary {
  margin-bottom: 8px;
}

@media (max-width: 600px) {
  .sftp-credentials__grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .sftp-credentials__status {
    flex-wrap: wrap;
  }
}
</style>
