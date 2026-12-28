<template>
  <article class="personal-quota-card" :class="{ 'personal-quota-card--embedded': embedded }" :aria-busy="loading" data-test="personal-quota-card">
    <header class="personal-quota-card__header">
      <div>
        <h2 v-if="!embedded" class="text-subtitle-1 font-weight-bold">{{ t('training_core.personalQuota.title', '个人额度') }}</h2>
        <p class="text-caption text-medium-emphasis ma-0">{{ t('training_core.personalQuota.period', '本月度 GPU·小时用量') }}</p>
      </div>
      <v-btn
        type="button"
        variant="text"
        size="small"
        prepend-icon="mdi-refresh"
        :loading="loading"
        :disabled="loading"
        @click="reload"
      >{{ t('training_core.personalQuota.refresh', '刷新') }}</v-btn>
    </header>

    <p v-if="loading && !quota" class="personal-quota-card__message" role="status">
      {{ t('training_core.personalQuota.loading', '正在加载个人额度…') }}
    </p>
    <p v-else-if="error" class="personal-quota-card__message" role="alert">
      {{ t('training_core.personalQuota.loadFailed', '无法加载个人额度，请刷新重试。') }}
    </p>
    <template v-else-if="quota">
      <dl class="personal-quota-card__metrics" data-test="personal-quota-metrics">
        <div v-for="metric in metrics" :key="metric.key" class="personal-quota-card__metric" :data-test="'personal-quota-' + metric.key">
          <dt>{{ metric.label }}</dt>
          <dd :class="{ 'personal-quota-card__negative': metric.key === 'remaining' && quota.overQuota }">{{ metric.value }}</dd>
          <dd v-if="metric.amount !== null" class="personal-quota-card__unit">{{ t('training_core.personalQuota.unit', 'GPU·小时') }}</dd>
        </div>
      </dl>
      <p v-if="!quota.configured" class="personal-quota-card__message" role="status">
        {{ t('training_core.personalQuota.unconfigured', '个人额度未配置，当前可用额度为 0。') }}
      </p>
      <p v-else-if="quota.overQuota" class="personal-quota-card__message personal-quota-card__negative" role="status">
        {{ t('training_core.personalQuota.overQuota', '已使用与预留额度超过月度总额度。') }}
      </p>
    </template>
  </article>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { formatQuotaAmount, parsePersonalQuota, type PersonalQuota } from '../composables/personalQuota.ts'

const props = defineProps<{
  user?: { id?: string | number | null }
  embedded?: boolean
  dashboardData?: { __isSamplePreview?: boolean }
}>()
const samplePreview = computed(() => props.embedded && props.dashboardData?.__isSamplePreview === true)
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()
const quota = ref<PersonalQuota | null>(null)
const loading = ref(false)
const error = ref(false)
let requestVersion = 0
let controller: AbortController | null = null
let refreshTimer: ReturnType<typeof setInterval> | null = null

const metrics = computed(() => {
  if (!quota.value) return []
  return [
    { key: 'total', label: t('training_core.personalQuota.total', '月度总额度'), amount: quota.value.total },
    { key: 'used', label: t('training_core.personalQuota.used', '已使用'), amount: quota.value.used },
    { key: 'reserved', label: t('training_core.personalQuota.reserved', '预留中'), amount: quota.value.reserved },
    { key: 'remaining', label: t('training_core.personalQuota.remaining', '剩余额度'), amount: quota.value.remaining },
  ].map(metric => ({
    ...metric,
    value: metric.amount === null ? t('training_core.personalQuota.unlimited', '不限') : formatQuotaAmount(metric.amount),
  }))
})

async function reload() {
  if (samplePreview.value) {
    quota.value = { userId: 0, configured: true, unlimited: false, total: '100', used: '20', reserved: '5', remaining: '75', overQuota: false }
    error.value = false
    return
  }
  if (loading.value) return
  const version = ++requestVersion
  const request = new AbortController()
  controller = request
  loading.value = true
  error.value = false
  try {
    // Never put a profile user ID into the endpoint; the server always uses its authenticated actor.
    const response = await apiCall(client => client.get(trainingEndpoints.userPools.me(), { signal: request.signal }), { silent: true })
    if (version !== requestVersion) return
    const result = parsePersonalQuota(response)
    if (props.user?.id != null && String(props.user.id) !== String(result.userId)) throw new Error('unexpected quota user')
    quota.value = result
  } catch {
    if (version !== requestVersion) return
    quota.value = null
    error.value = true
  } finally {
    if (version === requestVersion) {
      loading.value = false
      controller = null
    }
  }
}

function refreshVisible() {
  if (typeof document === 'undefined' || document.visibilityState !== 'hidden') void reload()
}

watch([() => props.user?.id, samplePreview], () => {
  ++requestVersion
  controller?.abort()
  controller = null
  quota.value = null
  loading.value = false
  void reload()
})

onMounted(() => {
  void reload()
  refreshTimer = setInterval(refreshVisible, 60_000)
})
onBeforeUnmount(() => {
  ++requestVersion
  controller?.abort()
  if (refreshTimer !== null) clearInterval(refreshTimer)
})
</script>

<style scoped>
.personal-quota-card {
  min-inline-size: 0;
  padding: 18px 20px;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .14));
  border-radius: 12px;
}
.personal-quota-card--embedded {
  height: 100%;
  overflow: auto;
  padding: 0;
  background: transparent;
  border: 0;
  border-radius: 0;
}
.personal-quota-card--embedded .personal-quota-card__header {
  margin-block-end: 8px;
}
.personal-quota-card--embedded .personal-quota-card__metrics {
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}
.personal-quota-card--embedded .personal-quota-card__metric {
  gap: 2px;
  padding: 8px;
}
.personal-quota-card__header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  margin-block-end: 16px;
}
.personal-quota-card__metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr));
  gap: 10px;
  margin: 0;
}
.personal-quota-card__metric {
  display: grid;
  align-content: start;
  gap: 4px;
  min-inline-size: 0;
  padding: 12px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, .14));
  background: rgba(var(--v-theme-on-surface), .025);
  border-radius: 8px;
}
.personal-quota-card__metric dt,
.personal-quota-card__unit {
  color: rgba(var(--v-theme-on-surface), .68);
  font-size: .8125rem;
}
.personal-quota-card__metric dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.personal-quota-card__metric dd:not(.personal-quota-card__unit) {
  font-size: 1.125rem;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}
.personal-quota-card__message {
  margin-block: 12px 0;
  font-size: .875rem;
  color: rgba(var(--v-theme-on-surface), .72);
}
.personal-quota-card__negative {
  color: rgb(var(--v-theme-error));
}
</style>
