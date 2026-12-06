<script setup lang="ts">
import CvatConnectionActions from './CvatConnectionActions.vue'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

import type { CvatConnectionSummary as Connection, CvatConnectionTestResult as TestResult } from '../cvatConnectionTypes.ts'

const props = defineProps<{
  connection: Connection
  importHref: string
  testResult?: TestResult
  testError: boolean
  testing: boolean
  testBusy?: boolean
  canWrite: boolean
  canAdmin: boolean
}>()

const emit = defineEmits<{
  test: []
  details: []
  rotate: []
  delete: []
}>()

const { t } = useCvatI18n()
</script>

<template>
  <article class="cvat-connection-card">
    <header class="cvat-connection-card__header">
      <div class="min-width-0">
        <div class="d-flex flex-wrap align-center ga-2">
          <h2 class="text-subtitle-1 text-wrap mb-0">{{ props.connection.name }}</h2>
          <v-chip :color="props.connection.enabled ? 'primary' : 'default'" size="small" variant="tonal">
            {{ props.connection.enabled ? t('training_cvat.connections.enabled', '已启用') : t('training_cvat.connections.disabled', '已停用') }}
          </v-chip>
        </div>
        <div v-if="props.connection.organization_slug" class="text-caption text-medium-emphasis mt-1 text-break">
          {{ t('training_cvat.connections.organization', 'Organization：{value}', { value: props.connection.organization_slug }) }}
        </div>
      </div>
      <v-chip :color="props.connection.token_configured ? 'success' : 'error'" size="small" variant="tonal">
        {{ props.connection.token_configured ? t('training_cvat.connections.tokenConfigured', 'Token 已配置') : t('training_cvat.connections.tokenMissing', '缺少 Token') }}
      </v-chip>
    </header>

    <dl class="cvat-connection-card__details">
      <div>
        <dt>{{ t('training_cvat.connections.headers.url', '地址') }}</dt>
        <dd class="text-break">{{ props.connection.base_url }}</dd>
      </div>
      <div>
        <dt>{{ t('training_cvat.connections.headers.verification', '验证') }}</dt>
        <dd>
          <span v-if="props.testResult" class="text-success">
            {{ t('training_cvat.connections.verifiedSummary', '已验证 · CVAT {version} · {count} 个模板', { version: props.testResult.version, count: props.testResult.templates }) }}
          </span>
          <span v-else-if="props.testError" class="text-error">
            {{ t('training_cvat.connections.testFailed', '连接测试失败，请检查地址或凭据') }}
          </span>
          <span v-else-if="props.connection.last_test_status === 'failed'" class="text-error">
            {{ t('training_cvat.connections.testFailed', '连接测试失败，请检查地址或凭据') }}
          </span>
          <span v-else-if="props.connection.last_test_status === 'connected'" class="text-success">
            {{ t('training_cvat.connections.verifiedSummary', '已验证 · CVAT {version} · {count} 个模板', { version: props.connection.last_test_version || '—', count: Math.max(Number(props.connection.last_test_template_count) || 0, 0) }) }}
          </span>
          <span v-else class="text-medium-emphasis">{{ t('training_cvat.connections.mobile.notTested', '尚未测试连接') }}</span>
        </dd>
      </div>
    </dl>

    <CvatConnectionActions
      class="sm-row-actions--start"
      :name="props.connection.name" :connection-id="props.connection.id" :enabled="props.connection.enabled"
      :can-write="props.canWrite" :can-admin="props.canAdmin"
      :testing="props.testing" :test-busy="Boolean(props.testBusy)"
      :import-href="props.importHref"
      @details="emit('details')" @test="emit('test')" @rotate="emit('rotate')" @delete="emit('delete')"
    />
  </article>
</template>

<style scoped>
.cvat-connection-card {
  display: grid;
  gap: 16px;
  padding: 16px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
}

.cvat-connection-card__header {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.cvat-connection-card__header {
  justify-content: space-between;
}

.cvat-connection-card__details {
  display: grid;
  gap: 12px;
  margin: 0;
}

.cvat-connection-card__details > div {
  display: grid;
  grid-template-columns: minmax(72px, 0.25fr) minmax(0, 1fr);
  gap: 12px;
}

.cvat-connection-card__details dt {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.8125rem;
}

.cvat-connection-card__details dd {
  min-width: 0;
  margin: 0;
  font-size: 0.875rem;
}

@media (max-width: 399px) {
  .cvat-connection-card__header {
    flex-direction: column;
  }

  .cvat-connection-card__details > div {
    grid-template-columns: 1fr;
    gap: 2px;
  }

}
</style>
