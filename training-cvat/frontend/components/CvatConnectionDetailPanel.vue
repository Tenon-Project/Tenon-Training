<script setup lang="ts">
import { computed } from 'vue'
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

import type { CvatConnectionSummary as Connection, CvatConnectionTestResult as TestResult } from '../cvatConnectionTypes.ts'

const props = defineProps<{
  connection: Connection
  testResult?: TestResult
  testError: boolean
  testing?: boolean
  testBusy?: boolean
  canWrite: boolean
  canAdmin: boolean
  compactMobile?: boolean
}>()

const emit = defineEmits<{
  close: []
  test: []
  import: []
  rotate: []
  delete: []
}>()

const { t } = useCvatI18n()
const statusIcon = computed(() => {
  if (!props.connection.enabled) return { icon: 'mdi-pause-circle-outline', color: 'secondary' }
  if (props.testResult) return { icon: 'mdi-check-circle-outline', color: 'success' }
  if (props.testError || props.connection.last_test_status === 'failed') return { icon: 'mdi-alert-circle-outline', color: 'error' }
  if (props.connection.last_test_status === 'connected') return { icon: 'mdi-check-circle-outline', color: 'success' }
  return { icon: 'mdi-link-variant', color: 'primary' }
})

function formatDate(value?: string | null): string {
  if (!value) return t('training_cvat.connections.detail.notAvailable', '暂无记录')
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return t('training_cvat.connections.detail.notAvailable', '暂无记录')
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date)
}
</script>

<template>
  <section class="cvat-connection-detail sm-detail-panel" :aria-label="t('training_cvat.connections.detail.aria', 'CVAT 连接详情')">
    <header class="cvat-connection-detail__header sm-detail-panel__header">
      <PluginSheetHandle v-if="compactMobile" :label="t('training_cvat.sheet.close', '向下拖动或点击关闭')" @close="emit('close')" />
      <div class="min-width-0">
        <div class="sm-detail-panel__heading mb-2">
          <v-icon :icon="statusIcon.icon" :color="statusIcon.color" size="28" />
          <PluginExpandableTitle :title="props.connection.name" :reset-key="props.connection.id" :collapsible="Boolean(compactMobile)" :expand-label="t('training_cvat.sheet.expandTitle', '展开完整标题')" :collapse-label="t('training_cvat.sheet.collapseTitle', '收起标题')" />
        </div>
        <v-chip :color="props.connection.enabled ? 'primary' : 'default'" size="small" variant="tonal">
          {{ props.connection.enabled ? t('training_cvat.connections.enabled', '已启用') : t('training_cvat.connections.disabled', '已停用') }}
        </v-chip>
      </div>
      <div class="sm-detail-panel__tools">
        <v-btn icon="mdi-close" variant="text" :aria-label="t('training_cvat.connections.detail.close', '关闭连接详情')" :title="t('training_cvat.connections.detail.close', '关闭连接详情')" @click="emit('close')" />
      </div>
    </header>

    <div class="cvat-connection-detail__body sm-detail-panel__body">
    <dl class="cvat-connection-detail__list">
      <div>
        <dt>{{ t('training_cvat.connections.headers.url', '地址') }}</dt>
        <dd class="text-break">{{ props.connection.base_url }}</dd>
      </div>
      <div>
        <dt>{{ t('training_cvat.connections.detail.credential', '凭据状态') }}</dt>
        <dd>
          <v-chip v-if="props.connection.token_configured" size="small" variant="outlined" prepend-icon="mdi-lock-outline">
            {{ t('training_cvat.connections.detail.secretRef', 'Token 已配置') }}
          </v-chip>
          <span v-else class="text-error">{{ t('training_cvat.connections.tokenMissing', '缺少 Token') }}</span>
        </dd>
      </div>
      <div v-if="props.connection.organization_slug">
        <dt>{{ t('training_cvat.connections.detail.organization', 'Organization') }}</dt>
        <dd class="text-break">{{ props.connection.organization_slug }}</dd>
      </div>
      <div>
        <dt>{{ t('training_cvat.connections.detail.verification', '最近验证') }}</dt>
        <dd v-if="props.testResult" class="text-success">
          {{ t('training_cvat.connections.verifiedSummary', '已验证 · CVAT {version} · {count} 个模板', { version: props.testResult.version, count: props.testResult.templates }) }}
        </dd>
        <dd v-else-if="props.testError" class="text-error">
          {{ t('training_cvat.connections.testFailed', '连接测试失败，请检查地址或凭据') }}
        </dd>
        <dd v-else-if="props.connection.last_test_status === 'connected'" class="text-success">
          {{ t('training_cvat.connections.verifiedSummary', '已验证 · CVAT {version} · {count} 个模板', { version: props.connection.last_test_version || '—', count: Math.max(Number(props.connection.last_test_template_count) || 0, 0) }) }}
        </dd>
        <dd v-else-if="props.connection.last_test_status === 'failed'" class="text-error">
          {{ t('training_cvat.connections.testFailed', '连接测试失败，请检查地址或凭据') }}
        </dd>
        <dd v-else class="text-medium-emphasis">{{ t('training_cvat.connections.mobile.notTested', '尚未测试连接') }}</dd>
      </div>
      <div>
        <dt>{{ t('training_cvat.connections.detail.lastTestedAt', '验证时间') }}</dt>
        <dd>{{ formatDate(props.connection.last_tested_at) }}</dd>
      </div>
      <div>
        <dt>{{ t('training_cvat.connections.detail.updated', '最近更新') }}</dt>
        <dd>{{ formatDate(props.connection.updated_at) }}</dd>
      </div>
    </dl>

    <div class="cvat-connection-detail__actions">
      <!-- 测试连接走 connection.write：只读成员不得看到无法执行的操作（服务端会 403）。 -->
      <v-btn v-if="props.canWrite" block color="primary" variant="tonal" prepend-icon="mdi-connection" :loading="props.testing" :disabled="!props.connection.enabled || props.testBusy" @click="emit('test')">
        {{ t('training_cvat.connections.actions.test', '测试连接') }}
      </v-btn>
      <v-btn v-if="props.canWrite" block color="primary" prepend-icon="mdi-database-import" :disabled="!props.connection.enabled" @click="emit('import')">
        {{ t('training_cvat.connections.actions.importFromConnection', '从此连接导入数据') }}
      </v-btn>
      <v-btn v-if="props.canAdmin" block variant="outlined" prepend-icon="mdi-key-change" @click="emit('rotate')">
        {{ t('training_cvat.connections.actions.rotateToken', '轮换 Token') }}
      </v-btn>
      <v-btn v-if="props.canAdmin" block variant="text" color="error" prepend-icon="mdi-delete-outline" @click="emit('delete')">
        {{ t('training_cvat.connections.actions.delete', '删除连接') }}
      </v-btn>
    </div>
    </div>
  </section>
</template>

<style scoped>
.cvat-connection-detail__body {
  display: flex;
  flex-direction: column;
  flex: 1;
  gap: 20px;
}

.cvat-connection-detail__list {
  display: grid;
  gap: 16px;
  margin: 0;
}

.cvat-connection-detail__list > div {
  display: grid;
  gap: 5px;
  min-width: 0;
}

.cvat-connection-detail__list dt {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.8125rem;
}

.cvat-connection-detail__list dd {
  min-width: 0;
  margin: 0;
  font-size: 0.9375rem;
}

.cvat-connection-detail__note {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px;
  border: 1px solid rgba(var(--v-theme-primary), 0.2);
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.875rem;
  line-height: 1.45;
}

.cvat-connection-detail__actions {
  display: grid;
  align-content: end;
  gap: 8px;
  margin-top: auto;
}

.cvat-connection-detail :deep(.v-btn__content) {
  text-transform: none !important;
}
</style>
