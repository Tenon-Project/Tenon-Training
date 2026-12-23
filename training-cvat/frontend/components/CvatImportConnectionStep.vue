<script setup lang="ts">
import { cvatProjectSettingsUrl } from '../composables/cvatProjectSettings.ts'
import { computed } from 'vue'
import type { CvatConnectionSummary } from '../cvatImportTypes.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

const props = defineProps<{
  projectId: string
  connections: CvatConnectionSummary[]
  loaded: boolean
  busy: boolean
  checking: boolean
  loadError: boolean
  validationError: boolean
  validationComplete: boolean
  healthVersion: string
  templateCount: number
}>()

const emit = defineEmits<{
  validate: []
  next: []
  retry: []
}>()

const connectionId = defineModel<string>({ default: '' })
const { t } = useCvatI18n()
const selectedConnection = computed(() => props.connections.find(item => item.id === connectionId.value) || null)
const connectionManagementUrl = computed(() =>
  cvatProjectSettingsUrl(props.projectId),
)
</script>

<template>
  <section class="cvat-step-panel" aria-labelledby="cvat-connection-step-title">
    <header class="cvat-step-header text-wrap">
      <v-avatar color="primary" size="36" variant="tonal">1</v-avatar>
      <div>
        <div id="cvat-connection-step-title" class="text-h6">{{ t('training_cvat.connectionStep.title', '选择并验证 CVAT 连接') }}</div>
      </div>
    </header>

    <div class="cvat-step-body">
      <v-skeleton-loader v-if="!props.loaded" type="list-item-two-line, actions" />

      <v-sheet v-else-if="props.loadError" class="cvat-empty-state cvat-error-state pa-6" rounded="lg" role="alert">
        <v-icon icon="mdi-cloud-alert-outline" color="error" size="44" class="mb-3" />
        <h3 class="text-h6 mb-2">{{ t('training_cvat.connectionStep.loadError.title', '无法读取 CVAT 连接') }}</h3>
        <p class="text-body-2 text-medium-emphasis mb-4">
          {{ t('training_cvat.connectionStep.loadError.description', '加载失败，请稍后重试') }}
        </p>
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-refresh" :loading="props.busy" @click="emit('retry')">
          {{ t('training_cvat.connectionStep.loadError.retry', '重新加载连接') }}
        </v-btn>
      </v-sheet>

      <v-sheet v-else-if="!props.connections.length" class="cvat-empty-state pa-6" rounded="lg">
        <v-icon icon="mdi-vector-link" color="primary" size="44" class="mb-3" />
        <h3 class="text-h6 mb-2">{{ t('training_cvat.connectionStep.empty.title', '还没有可用的 CVAT 连接') }}</h3>
        <p class="text-body-2 text-medium-emphasis mb-4">
          {{ t('training_cvat.connectionStep.empty.description', '配置 CVAT 地址和 Token 后即可选择训练数据。') }}
        </p>
        <v-btn color="primary" prepend-icon="mdi-plus" :to="connectionManagementUrl">
          {{ t('training_cvat.connectionStep.empty.action', '先配置 CVAT 连接') }}
        </v-btn>
      </v-sheet>

      <template v-else>
        <v-select
          v-model="connectionId"
          data-testid="cvat-connection-select"
          :items="props.connections"
          item-title="name"
          item-value="id"
          :label="t('training_cvat.connectionStep.selectLabel', 'CVAT 连接')"
          variant="outlined"
          density="comfortable"
          hide-details="auto"
          required
          prepend-inner-icon="mdi-server-network"
          :disabled="props.checking"
        />

        <v-sheet v-if="selectedConnection" class="cvat-connection-summary pa-4 mt-3" rounded="lg">
          <div class="d-flex flex-wrap align-center ga-2 mb-1">
            <strong>{{ selectedConnection.name }}</strong>
            <v-chip size="small" color="success" variant="tonal">{{ t('training_cvat.connectionStep.tokenConfigured', 'Token 已配置') }}</v-chip>
          </div>
          <div class="text-body-2 text-medium-emphasis text-break">
            {{ selectedConnection.base_url || t('training_cvat.connectionStep.urlProtected', '地址已保存') }}
          </div>
        </v-sheet>

        <v-alert
          v-if="props.validationError"
          type="error"
          variant="tonal"
          class="mt-4"
          role="alert"
        >
          {{ t('training_cvat.connectionStep.validationError', '连接验证失败，请检查地址、Token 和网络后重试。') }}
        </v-alert>

        <v-alert
          v-else-if="props.validationComplete && props.templateCount > 0"
          type="success"
          variant="tonal"
          class="mt-4"
          role="status"
        >
          <div class="font-weight-medium">{{ t('training_cvat.connectionStep.validated', '连接已验证') }}</div>
          <div class="text-body-2">
            {{ t('training_cvat.connectionStep.validationSummary', 'CVAT {version} · {count} 个可用训练模板', { version: props.healthVersion || t('training_cvat.connectionStep.versionDetected', '版本已识别'), count: props.templateCount }) }}
          </div>
        </v-alert>

        <v-alert
          v-else-if="props.validationComplete"
          type="warning"
          variant="tonal"
          class="mt-4"
          role="alert"
        >
          {{ t('training_cvat.connectionStep.noTemplates', '连接正常，但没有匹配当前训练平台的导出格式。请检查 CVAT 的导出格式配置后重试。') }}
        </v-alert>
      </template>
    </div>

    <div v-if="props.connections.length" class="cvat-step-divider" />
    <footer v-if="props.connections.length" class="cvat-step-actions flex-wrap ga-2">
      <v-btn variant="text" prepend-icon="mdi-cog-outline" :to="connectionManagementUrl">
        {{ t('training_cvat.connectionStep.actions.manage', '管理连接') }}
      </v-btn>
      <v-spacer />
      <v-btn
        data-testid="cvat-validate-connection"
        variant="tonal"
        color="primary"
        prepend-icon="mdi-connection"
        :loading="props.checking"
        :disabled="!connectionId || props.busy"
        @click="emit('validate')"
      >
        {{ props.validationComplete ? t('training_cvat.connectionStep.actions.revalidate', '重新验证') : t('training_cvat.connectionStep.actions.validate', '验证连接并加载资源') }}
      </v-btn>
      <v-btn
        v-if="props.validationComplete && props.templateCount > 0"
        color="primary"
        append-icon="mdi-arrow-right"
        @click="emit('next')"
      >
        {{ t('training_cvat.connectionStep.actions.next', '下一步：选择数据') }}
      </v-btn>
    </footer>
  </section>
</template>

<style scoped>
.cvat-step-panel {
  overflow: visible;
  background: transparent;
}

.cvat-step-header {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 0 12px;
}

.cvat-step-body {
  padding: 0 0 16px;
}

.cvat-step-divider {
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}

.cvat-step-actions {
  display: flex;
  align-items: center;
  padding: 16px 0 0;
}

.cvat-empty-state {
  max-width: 620px;
  margin: 8px auto;
  text-align: center;
  background: rgba(var(--v-theme-on-surface), 0.03);
}

.cvat-connection-summary {
  background: rgba(var(--v-theme-on-surface), 0.03);
}

.cvat-error-state {
  background: rgba(var(--v-theme-error), 0.06);
}

@media (max-width: 599px) {
  .cvat-step-actions {
    align-items: stretch;
  }

  .cvat-step-actions :deep(.v-spacer) {
    display: none;
  }

  .cvat-step-actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
