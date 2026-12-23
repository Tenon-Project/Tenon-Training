<script setup lang="ts">
import { computed } from 'vue'
import CvatConnectionActions from './CvatConnectionActions.vue'
import { useCvatI18n } from '../composables/useCvatI18n.ts'
import type { CvatConnectionSummary, CvatConnectionTestResult, CvatConnectionTestStatus } from '../cvatConnectionTypes.ts'

defineProps<{
  connections: CvatConnectionSummary[]
  busy: boolean
  embedded?: boolean
  canWrite: boolean
  canAdmin: boolean
  testingConnectionId: string
  importUrl: (connectionId: string) => string
  testResultFor: (connection: CvatConnectionSummary) => CvatConnectionTestResult | undefined
  testFailedFor: (connection: CvatConnectionSummary) => boolean
  testStatusFor: (connection: CvatConnectionSummary) => CvatConnectionTestStatus
  verifiedSummaryParams: (connection: CvatConnectionSummary) => { version: string; count: number }
}>()

const emit = defineEmits<{
  details: [connection: CvatConnectionSummary]
  test: [connection: CvatConnectionSummary]
  rotate: [connection: CvatConnectionSummary]
  delete: [connection: CvatConnectionSummary]
}>()
const { t } = useCvatI18n()
const headers = computed(() => [
  { title: t('training_cvat.connections.headers.connection', '连接'), key: 'name', width: 210 },
  { title: t('training_cvat.connections.headers.url', '地址'), key: 'base_url', width: 230 },
  { title: t('training_cvat.connections.headers.credential', '凭据'), key: 'token_configured', width: 136 },
  { title: t('training_cvat.connections.headers.status', '启用状态'), key: 'enabled', width: 120 },
  { title: t('training_cvat.connections.headers.verification', '验证'), key: 'verification', width: 120, sortable: false },
  { title: t('training_cvat.connections.headers.actions', '操作'), key: 'actions', width: 168, sortable: false, align: 'end' as const },
])
</script>

<template>
<v-data-table class="cvat-connections__table sm-list-table" :class="{ 'cvat-connections__table--embedded': embedded }" :headers="headers" :items="connections" :loading="busy" item-value="id">
    <template #[`item.name`]="{ item }">
          <button class="cvat-connection-name" type="button" @click="emit('details', item)">
            <div class="font-weight-medium">{{ item.name }}</div>
            <div v-if="item.organization_slug" class="text-caption text-medium-emphasis">
              {{ t('training_cvat.connections.organization', 'Organization：{value}', { value: item.organization_slug }) }}
            </div>
            <div v-if="testResultFor(item)" class="text-caption text-success mt-1">
              {{ t('training_cvat.connections.verifiedSummary', '已验证 · CVAT {version} · {count} 个模板', verifiedSummaryParams(item)) }}
            </div>
            <div v-else-if="testFailedFor(item)" class="text-caption text-error mt-1">
              {{ t('training_cvat.connections.testFailed', '连接测试失败，请检查地址或凭据') }}
            </div>
          </button>
        </template>
        <template #[`item.base_url`]="{ item }">
          <span class="text-body-2 text-break">{{ item.base_url }}</span>
        </template>
        <template #[`item.token_configured`]="{ item }">
          <v-chip :color="item.token_configured ? 'success' : 'error'" size="small" variant="tonal">
            {{ item.token_configured ? t('training_cvat.connections.tokenConfigured', 'Token 已配置') : t('training_cvat.connections.tokenMissing', '缺少 Token') }}
          </v-chip>
        </template>
        <template #[`item.enabled`]="{ item }">
          <v-chip :color="item.enabled ? 'primary' : 'default'" size="small" variant="tonal">
            {{ item.enabled ? t('training_cvat.connections.enabled', '已启用') : t('training_cvat.connections.disabled', '已停用') }}
          </v-chip>
        </template>
        <template #[`item.verification`]="{ item }">
          <v-chip v-if="testStatusFor(item) === 'connected'" color="success" size="small" variant="tonal">
            {{ t('training_cvat.connections.verification.connected', '已连接') }}
          </v-chip>
          <v-chip v-else-if="testStatusFor(item) === 'failed'" color="error" size="small" variant="tonal">
            {{ t('training_cvat.connections.verification.failed', '验证失败') }}
          </v-chip>
          <v-chip v-else color="default" size="small" variant="tonal">
            {{ t('training_cvat.connections.verification.never', '未验证') }}
          </v-chip>
        </template>
        <template #[`item.actions`]="{ item }">
          <CvatConnectionActions
            :name="item.name" :connection-id="item.id" :enabled="item.enabled"
            :can-write="canWrite" :can-admin="canAdmin"
            :testing="testingConnectionId === item.id" :test-busy="Boolean(testingConnectionId)"
            :import-href="importUrl(item.id)"
            @details="emit('details', item)" @test="emit('test', item)"
            @rotate="emit('rotate', item)" @delete="emit('delete', item)"
          />
        </template>
      </v-data-table>
</template>

<style scoped>
.cvat-connections__table :deep(table) { min-width: 1090px; table-layout: fixed; }
.cvat-connections__table--embedded :deep(table) { min-width: 720px; table-layout: auto; }
.cvat-connections__table :deep(td) { overflow-wrap: anywhere; }
.cvat-connections__table :deep(.v-chip) { flex-shrink: 0; max-width: none; }
.cvat-connection-name {
  display: block;
  width: 100%;
  min-width: 0;
  padding: 12px 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: start;
  cursor: pointer;
  overflow-wrap: anywhere;
}
.cvat-connection-name:hover .font-weight-medium,
.cvat-connection-name:focus-visible .font-weight-medium {
  color: rgb(var(--v-theme-primary));
  text-decoration: underline;
}
@media (max-width: 599px) {
  .cvat-connections__table { display: none; }
}
</style>
