<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, useTemplateRef, watch } from 'vue'
import { useRouter } from 'vue-router'
import CvatConnectionCard from './components/CvatConnectionCard.vue'
import CvatConnectionTable from './components/CvatConnectionTable.vue'
import CvatConnectionDetailPanel from './components/CvatConnectionDetailPanel.vue'
import { cvatEndpoints } from './composables/cvatEndpoints.ts'
import { useCvatApi } from './composables/useCvatApi.ts'
import { useCvatI18n } from './composables/useCvatI18n.ts'
import { useCvatConnections } from './composables/useCvatConnections.ts'
import { parseCvatConnection, parseCvatConnectionDeletion } from './composables/cvatConnectionParsers.ts'

import type { CvatConnectionSummary as Connection, CvatConnectionTestResult as TestResult } from './cvatConnectionTypes.ts'

const props = defineProps<{ projectId: string; embedded?: boolean }>()
const router = useRouter()
const { apiCall, loading, notify, hasPermission } = useCvatApi()
const { t } = useCvatI18n()

const projectId = computed(() => props.projectId)
const { connections, selectedConnection, detailsOpen, loaded: connectionsLoaded, loadError: connectionsLoadError,
  busy: connectionsBusy, load: loadConnections, openDetails, closeDetails, replaceConnection } = useCvatConnections(projectId)
const dialog = shallowRef(false)
const saving = shallowRef(false)
const rotating = shallowRef<Connection | null>(null)
const deleteTarget = shallowRef<Connection | null>(null)
const deleteDialog = shallowRef(false)
const token = shallowRef('')
const testingConnectionId = shallowRef('')
const testResults = shallowRef<Record<string, { version: string; templates: number }>>({})
const testErrors = shallowRef<Record<string, true>>({})
const searchQuery = shallowRef<string | null>('')
const statusFilter = shallowRef<'all' | 'enabled' | 'disabled' | 'attention'>('all')
const isNarrowPhone = ref(false)
const connectionForm = useTemplateRef<{ validate: () => Promise<{ valid: boolean }> }>('connectionForm')
const draft = reactive({ name: '', baseUrl: '', organizationSlug: '' })
let pageGeneration = 0

const busy = computed(() => loading.value > 0 || connectionsBusy.value)
const canWrite = computed(() => hasPermission('plugin.training-cvat.connection.write'))
const canAdmin = computed(() => hasPermission('plugin.training-cvat.connection.admin'))
const requiredRules = [(value: string) => Boolean(value?.trim()) || t('training_cvat.connections.validation.required', '此项不能为空')]
const statusOptions = computed(() => [
  { title: t('training_cvat.connections.filters.all', '全部'), value: 'all' },
  { title: t('training_cvat.connections.filters.enabled', '已启用'), value: 'enabled' },
  { title: t('training_cvat.connections.filters.disabled', '已停用'), value: 'disabled' },
  { title: t('training_cvat.connections.filters.attention', '需要处理'), value: 'attention' },
])

function testResultFor(connection: Connection): TestResult | undefined {
  const localResult = testResults.value[connection.id]
  if (localResult) return localResult
  if (connection.last_test_status !== 'connected' || !connection.last_test_version) return undefined
  return {
    version: connection.last_test_version,
    templates: Math.max(Number(connection.last_test_template_count) || 0, 0),
  }
}

function testStatusFor(connection: Connection): 'never' | 'connected' | 'failed' {
  if (testErrors.value[connection.id]) return 'failed'
  if (testResults.value[connection.id]) return 'connected'
  if (connection.last_test_status === 'connected') return 'connected'
  if (connection.last_test_status === 'failed') return 'failed'
  return 'never'
}

function testFailedFor(connection: Connection): boolean {
  return testStatusFor(connection) === 'failed'
}

/** 模板中展示已验证摘要（模板运行在浏览器 JS 环境，避免使用 TS 非空断言）。 */
function verifiedSummaryParams(connection: Connection): { version: string; count: number } {
  const result = testResultFor(connection)
  return { version: result?.version ?? '', count: result?.templates ?? 0 }
}

function needsAttention(connection: Connection): boolean {
  return !connection.token_configured || testFailedFor(connection)
}

const filteredConnections = computed(() => {
  // Vuetify clearable 清空时把 model 置为 null（非 ''），读取前需归一为字符串
  const query = (searchQuery.value ?? '').trim().toLocaleLowerCase()
  return connections.value.filter((connection) => {
    const matchesQuery = !query || [connection.name, connection.base_url, connection.organization_slug]
      .some(value => value.toLocaleLowerCase().includes(query))
    const matchesStatus = statusFilter.value === 'all'
      || (statusFilter.value === 'enabled' && connection.enabled)
      || (statusFilter.value === 'disabled' && !connection.enabled)
      || (statusFilter.value === 'attention' && needsAttention(connection))
    return matchesQuery && matchesStatus
  })
})
const metrics = computed(() => [
  {
    icon: 'mdi-format-list-bulleted',
    color: 'primary',
    label: t('training_cvat.connections.metrics.total', '总数'),
    value: connections.value.length,
  },
  {
    icon: 'mdi-check-circle-outline',
    color: 'success',
    label: t('training_cvat.connections.metrics.connected', '已连接'),
    value: connections.value.filter(connection => connection.enabled && testStatusFor(connection) === 'connected').length,
  },
  {
    icon: 'mdi-alert-circle-outline',
    color: 'warning',
    label: t('training_cvat.connections.metrics.failed', '验证失败'),
    value: connections.value.filter(connection => connection.enabled && testStatusFor(connection) === 'failed').length,
  },
  {
    icon: 'mdi-pause-circle-outline',
    color: 'secondary',
    label: t('training_cvat.connections.metrics.disabled', '已停用'),
    value: connections.value.filter(connection => !connection.enabled).length,
  },
])
const onboardingSteps = computed(() => [
  { icon: 'mdi-plus-circle-outline', title: t('training_cvat.connections.onboarding.connect.title', '添加连接'), copy: t('training_cvat.connections.onboarding.connect.copy', '填写 CVAT 地址和 Personal Access Token。') },
  { icon: 'mdi-connection', title: t('training_cvat.connections.onboarding.test.title', '测试连接'), copy: t('training_cvat.connections.onboarding.test.copy', '确认地址、凭据和可用导出格式。') },
  { icon: 'mdi-database-import-outline', title: t('training_cvat.connections.onboarding.import.title', '导入数据'), copy: t('training_cvat.connections.onboarding.import.copy', '选择 Project 或 Task，再选择训练模板。') },
])

function importUrl(connectionId?: string) {
  const base = `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports/new`
  return connectionId ? `${base}?connectionId=${encodeURIComponent(connectionId)}` : base
}

function importRunsUrl(): string {
  return `/plugins/training-cvat/projects/${encodeURIComponent(projectId.value)}/imports`
}

async function load(options: { preserveOnError?: boolean; force?: boolean } = {}): Promise<void> {
  const scope = projectId.value
  const loaded = await loadConnections(options)
  if (loaded && projectId.value === scope && !options.preserveOnError) {
    testResults.value = {}
    testErrors.value = {}
  }
}

function resetDraft() {
  draft.name = ''
  draft.baseUrl = ''
  draft.organizationSlug = ''
  token.value = ''
}

function openCreate() {
  if (!canWrite.value || saving.value) return
  rotating.value = null
  resetDraft()
  dialog.value = true
}

function openRotate(connection: Connection) {
  if (!canAdmin.value || saving.value || !connections.value.some(item => item.id === connection.id)) return
  rotating.value = connection
  token.value = ''
  dialog.value = true
}


function closeDialog() {
  token.value = ''
  dialog.value = false
  rotating.value = null
}


async function save() {
  if (!dialog.value || saving.value || (rotating.value ? !canAdmin.value : !canWrite.value)) return
  const scope = projectId.value
  const generation = pageGeneration
  let submitted = false
  saving.value = true
  try {
    const validation = await connectionForm.value?.validate()
    if (pageGeneration !== generation || projectId.value !== scope || !dialog.value || (validation && !validation.valid)) return
    submitted = true
    if (rotating.value) {
      const result = await apiCall<unknown>(client => client.post(
        cvatEndpoints.rotateToken(scope, rotating.value!.id),
        { token: token.value },
      ), true)
      if (pageGeneration !== generation) return
      const updated = parseCvatConnection(result, scope)
      if (updated.id !== rotating.value?.id) throw new Error('CVAT connection rotation response unavailable')
      notify(t('training_cvat.connections.messages.tokenRotated', 'Token 已轮换，可以重新测试连接'), 'success')
    } else {
      const result = await apiCall<unknown>(client => client.post(cvatEndpoints.connections(scope), {
        name: draft.name.trim(),
        base_url: draft.baseUrl.trim(),
        token: token.value,
        organization_slug: draft.organizationSlug.trim(),
        enabled: true,
      }), true)
      if (pageGeneration !== generation) return
      parseCvatConnection(result, scope)
      notify(t('training_cvat.connections.messages.created', 'CVAT 连接已创建，下一步请测试连接'), 'success')
    }
    closeDialog()
    await load({ force: true })
  } catch {
    if (pageGeneration === generation) notify(t('training_cvat.errors.requestFailed', '操作失败，请稍后重试'), 'error')
  } finally {
    if (submitted && pageGeneration === generation) token.value = ''
    saving.value = false
  }
}

async function test(connection: Connection) {
  if (!canWrite.value || testingConnectionId.value || !connection.enabled
    || !connections.value.some(item => item.id === connection.id)) return
  const scope = projectId.value
  const generation = pageGeneration
  testingConnectionId.value = connection.id
  try {
    const result = await apiCall<{ health: { version: string }, templates: unknown[], connection?: Connection }>(client =>
      client.post(cvatEndpoints.connectionTest(scope, connection.id), {}), true,
    )
    if (pageGeneration !== generation) return
    if (!result || !result.health || typeof result.health.version !== 'string' || !Array.isArray(result.templates)) {
      throw new Error('CVAT connection test response unavailable')
    }
    const updated = parseCvatConnection(result.connection, scope)
    if (updated.id !== connection.id || updated.last_test_status !== 'connected'
      || updated.last_test_version !== result.health.version || updated.last_test_template_count !== result.templates.length) {
      throw new Error('CVAT connection test receipt unavailable')
    }
    replaceConnection(updated)
    testResults.value = {
      ...testResults.value,
      [connection.id]: { version: updated.last_test_version, templates: updated.last_test_template_count },
    }
    const nextErrors = { ...testErrors.value }
    delete nextErrors[connection.id]
    testErrors.value = nextErrors
    notify(t('training_cvat.connections.messages.tested', '连接成功：CVAT {version}，可用模板 {count} 个', { version: result.health.version, count: result.templates.length }), 'success')
  } catch {
    if (pageGeneration !== generation) return
    const nextResults = { ...testResults.value }
    delete nextResults[connection.id]
    testResults.value = nextResults
    await load({ preserveOnError: true, force: true })
    if (pageGeneration !== generation) return
    if (connections.value.find(item => item.id === connection.id)?.last_test_status === 'failed') {
      testErrors.value = { ...testErrors.value, [connection.id]: true }
    } else {
      const errors = { ...testErrors.value }
      delete errors[connection.id]
      testErrors.value = errors
      notify(t('training_cvat.errors.requestFailed', '操作失败，请稍后重试'), 'error')
    }
  } finally {
    testingConnectionId.value = ''
  }
}

function requestDelete(connection: Connection): void {
  if (!canAdmin.value || !connections.value.some(item => item.id === connection.id)) return
  deleteTarget.value = connection
  deleteDialog.value = true
}

async function remove(): Promise<void> {
  const connection = deleteTarget.value
  if (!connection || !canAdmin.value || !deleteDialog.value) return
  const scope = projectId.value
  const generation = pageGeneration
  deleteDialog.value = false
  try {
    const result = await apiCall<unknown>(client => client.post(cvatEndpoints.deleteConnection(scope, connection.id), {}), true)
    if (pageGeneration !== generation) return
    parseCvatConnectionDeletion(result, connection.id)
    notify(t('training_cvat.connections.messages.deleted', '连接已删除'), 'success')
    deleteTarget.value = null
    await load({ force: true })
  } catch {
    if (pageGeneration === generation) notify(t('training_cvat.errors.requestFailed', '操作失败，请稍后重试'), 'error')
  }
}

function clearFilters(): void {
  searchQuery.value = ''
  statusFilter.value = 'all'
}

function updateResponsiveMode(): void {
  isNarrowPhone.value = typeof window !== 'undefined' && window.innerWidth < 600
}

onMounted(() => {
  updateResponsiveMode()
  window.addEventListener('resize', updateResponsiveMode)
})

onBeforeUnmount(() => {
  pageGeneration += 1
  window.removeEventListener('resize', updateResponsiveMode)
})

watch(projectId, () => {
  pageGeneration += 1
  closeDialog()
  deleteTarget.value = null
  deleteDialog.value = false
  testResults.value = {}
  testErrors.value = {}
  clearFilters()
}, { flush: 'sync' })
</script>

<template>
  <v-container fluid class="cvat-connections pa-0" :class="{ 'cvat-connections--embedded': props.embedded }">
    <header class="cvat-page-header mb-6">
      <div>
        <component :is="props.embedded ? 'h2' : 'h1'" :class="props.embedded ? 'text-subtitle-1 font-weight-bold mb-0' : 'text-h4 mb-0'">{{ t('training_cvat.connections.title', 'CVAT 数据源') }}</component>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn variant="tonal" prepend-icon="mdi-refresh" :loading="busy" :disabled="busy" @click="load">{{ t('training_cvat.common.actions.refresh', '刷新') }}</v-btn>
        <v-btn variant="text" prepend-icon="mdi-history" :to="importRunsUrl()">
          {{ t('training_cvat.connections.actions.viewRuns', '导入记录') }}
        </v-btn>
        <v-btn
          v-if="!props.embedded && connections.length && canWrite"
          color="primary"
          prepend-icon="mdi-database-import"
          :to="importUrl()"
        >
          {{ t('training_cvat.connections.actions.startImport', '开始导入') }}
        </v-btn>
        <v-btn v-if="canWrite" :variant="props.embedded ? 'flat' : 'outlined'" :color="props.embedded ? 'primary' : undefined" prepend-icon="mdi-plus" @click="openCreate">{{ t('training_cvat.connections.actions.add', '添加连接') }}</v-btn>
      </div>
    </header>

    <v-skeleton-loader v-if="!connectionsLoaded" type="article" />

    <section v-else-if="connectionsLoadError" class="cvat-state-panel" role="alert">
      <v-icon icon="mdi-cloud-alert-outline" color="error" size="40" class="mb-3" />
      <h2 class="text-h6 text-wrap mb-2">{{ t('training_cvat.connections.loadError.title', '暂时无法读取 CVAT 连接') }}</h2>
      <p class="text-body-2 text-medium-emphasis mb-4">{{ t('training_cvat.connections.loadError.description', '加载失败，请稍后重试') }}</p>
      <v-btn color="primary" variant="tonal" prepend-icon="mdi-refresh" :loading="busy" :disabled="busy" @click="load">
        {{ t('training_cvat.connections.loadError.retry', '重新加载') }}
      </v-btn>
    </section>

    <div v-else-if="!connections.length && props.embedded" class="cvat-settings-empty text-medium-emphasis">
      <StateIllustration name="no-cvat-connections" :width="112" />
      <span>{{ t('training_cvat.connections.filters.emptyTitle', '暂无 CVAT 连接') }}</span>
    </div>
    <section v-else-if="!connections.length" class="cvat-onboarding-panel" aria-labelledby="cvat-onboarding-title">
      <h2 id="cvat-onboarding-title" class="text-h6 text-wrap mb-4">{{ t('training_cvat.connections.onboarding.title', '第一次使用？按这 3 步完成') }}</h2>
      <div class="cvat-onboarding-grid">
        <div v-for="item in onboardingSteps" :key="item.title" class="cvat-onboarding-step">
          <v-icon :icon="item.icon" color="primary" size="30" class="mb-3" />
          <h3 class="text-subtitle-1 mb-1">{{ item.title }}</h3>
          <p class="text-body-2 text-medium-emphasis mb-0">{{ item.copy }}</p>
        </div>
      </div>
      <div class="cvat-onboarding-actions">
        <v-btn v-if="canWrite" color="primary" size="large" prepend-icon="mdi-plus" @click="openCreate">
          {{ t('training_cvat.connections.onboarding.addFirst', '添加第一个 CVAT 连接') }}
        </v-btn>
        <div v-else class="cvat-permission-note" role="note">
          <v-icon icon="mdi-shield-alert-outline" color="warning" size="20" />
          {{ t('training_cvat.connections.onboarding.readOnly', '你可以查看数据源，但没有添加连接的权限。请联系当前项目管理员。') }}
        </div>
      </div>
    </section>

    <section v-else class="cvat-table-panel" :aria-label="t('training_cvat.connections.listAria', 'CVAT 连接列表')">
      <div v-if="!props.embedded" class="cvat-metrics" :aria-label="t('training_cvat.connections.metrics.aria', '连接摘要')">
        <article v-for="metric in metrics" :key="metric.label" class="cvat-metric-card">
          <v-icon :icon="metric.icon" :color="metric.color" size="30" />
          <div>
            <div class="text-body-2 text-medium-emphasis">{{ metric.label }}</div>
            <div class="text-h5 font-weight-bold">{{ metric.value }}</div>
          </div>
        </article>
      </div>

      <div class="cvat-filter-toolbar">
        <v-text-field
          v-model="searchQuery"
          class="cvat-filter-toolbar__search"
          density="comfortable"
          hide-details
          clearable
          prepend-inner-icon="mdi-magnify"
          :label="t('training_cvat.connections.filters.search', '搜索连接名称或地址')"
        />
        <v-select
          v-model="statusFilter"
          class="cvat-filter-toolbar__status"
          density="comfortable"
          hide-details
          item-title="title"
          item-value="value"
          :items="statusOptions"
          :label="t('training_cvat.connections.filters.status', '状态')"
        />
        <v-btn variant="text" :disabled="!searchQuery && statusFilter === 'all'" @click="clearFilters">
          {{ t('training_cvat.connections.filters.clear', '重置') }}
        </v-btn>
      </div>

      <div v-if="!filteredConnections.length" class="cvat-filter-empty" role="status">
        <StateIllustration name="no-search-results" :width="136" />
        <div class="text-subtitle-1">{{ t('training_cvat.connections.filters.emptyTitle', '没有匹配的连接') }}</div>
        <div class="text-body-2 text-medium-emphasis mb-3">{{ t('training_cvat.connections.filters.emptyDescription', '调整搜索词或状态筛选后重试。') }}</div>
        <v-btn variant="tonal" @click="clearFilters">{{ t('training_cvat.connections.filters.clear', '重置') }}</v-btn>
      </div>

      <CvatConnectionTable
        v-else
        :connections="filteredConnections"
        :embedded="props.embedded"
        :busy="busy"
        :can-write="canWrite"
        :can-admin="canAdmin"
        :testing-connection-id="testingConnectionId"
        :import-url="importUrl"
        :test-result-for="testResultFor"
        :test-failed-for="testFailedFor"
        :test-status-for="testStatusFor"
        :verified-summary-params="verifiedSummaryParams"
        @details="openDetails"
        @test="test"
        @rotate="openRotate"
        @delete="requestDelete"
      />
      <div class="cvat-connections__mobile-list" :aria-label="t('training_cvat.connections.listAria', 'CVAT 连接列表')">
        <CvatConnectionCard
          v-for="item in filteredConnections"
          :key="item.id"
          :connection="item"
          :import-href="importUrl(item.id)"
          :test-result="testResultFor(item)"
          :test-error="testFailedFor(item)"
          :testing="testingConnectionId === item.id"
          :test-busy="Boolean(testingConnectionId)"
          :can-write="canWrite"
          :can-admin="canAdmin"
          @test="test(item)"
          @details="openDetails(item)"
          @rotate="openRotate(item)"
          @delete="requestDelete(item)"
        />
      </div>
    </section>

    <v-navigation-drawer v-if="!isNarrowPhone" v-model="detailsOpen" location="right" temporary width="440" class="cvat-details-drawer">
      <CvatConnectionDetailPanel
        v-if="selectedConnection"
        :connection="selectedConnection"
        :test-result="testResultFor(selectedConnection)"
        :test-error="testFailedFor(selectedConnection)"
        :testing="testingConnectionId === selectedConnection.id"
        :test-busy="Boolean(testingConnectionId)"
        :can-write="canWrite"
        :can-admin="canAdmin"
        @test="test(selectedConnection)"
        @import="router.push(importUrl(selectedConnection.id))"
        @rotate="openRotate(selectedConnection)"
        @delete="requestDelete(selectedConnection)"
        @close="closeDetails"
      />
    </v-navigation-drawer>

    <v-bottom-sheet
      v-else
      v-model="detailsOpen"
      location="bottom"
      class="cvat-details-sheet sm-bottom-sheet"
      :aria-label="t('training_cvat.connections.detail.aria', 'CVAT 连接详情')"
    >
      <div class="cvat-details-sheet__card sm-bottom-sheet__surface">
        <CvatConnectionDetailPanel
          compact-mobile
          v-if="selectedConnection"
          :connection="selectedConnection"
          :test-result="testResultFor(selectedConnection)"
          :test-error="testFailedFor(selectedConnection)"
          :testing="testingConnectionId === selectedConnection.id"
          :test-busy="Boolean(testingConnectionId)"
          :can-write="canWrite"
          :can-admin="canAdmin"
          @test="test(selectedConnection)"
          @import="router.push(importUrl(selectedConnection.id))"
          @rotate="openRotate(selectedConnection)"
          @delete="requestDelete(selectedConnection)"
          @close="closeDetails"
        />
      </div>
    </v-bottom-sheet>

    <v-dialog v-model="dialog" max-width="680">
      <v-card>
        <v-card-title class="text-wrap">{{ rotating ? t('training_cvat.connections.dialog.rotateTitle', '轮换 {name} 的 Token', { name: rotating.name }) : t('training_cvat.connections.dialog.createTitle', '添加 CVAT 连接') }}</v-card-title>
        <v-card-text>
          <v-form ref="connectionForm" @submit.prevent="save">
            <template v-if="!rotating">
              <v-text-field
                v-model="draft.name"
                :label="t('training_cvat.connections.dialog.name', '连接名称')"
                :rules="requiredRules"
                variant="outlined"
                density="comfortable"
                hide-details="auto"
                required
                class="mb-3"
              />
              <v-text-field
                v-model="draft.baseUrl"
                :label="t('training_cvat.connections.dialog.url', 'CVAT 地址')"
                :placeholder="t('training_cvat.connections.dialog.urlPlaceholder', 'https://cvat.example.com')"
                :rules="requiredRules"
                variant="outlined"
                density="comfortable"
                hide-details="auto"
                required
                class="mb-3"
              />
              <v-text-field
                v-model="draft.organizationSlug"
                :label="t('training_cvat.connections.dialog.organization', 'Organization slug（可选）')"
                variant="outlined"
                density="comfortable"
                hide-details="auto"
                class="mb-3"
              />
            </template>
            <v-text-field
              v-model="token"
              type="password"
              :label="t('training_cvat.connections.dialog.token', 'CVAT Personal Access Token')"
              autocomplete="new-password"
              :hint="t('training_cvat.connections.dialog.tokenHint', '在 CVAT 个人设置中创建')"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              required
              persistent-hint
              :rules="requiredRules"
            />
          </v-form>
        </v-card-text>
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn @click="closeDialog">{{ t('training_cvat.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" :loading="saving" @click="save">
            {{ rotating ? t('training_cvat.connections.actions.saveToken', '保存新 Token') : t('training_cvat.connections.actions.save', '保存连接') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="deleteDialog" max-width="520">
      <v-card>
        <v-card-title>{{ t('training_cvat.connections.deleteDialog.title', '删除连接') }}</v-card-title>
        <v-card-text>{{ t('training_cvat.connections.deleteDialog.body', '确定删除连接“{name}”吗？删除后不能再用它发起新导入。', { name: deleteTarget?.name || '' }) }}</v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn :disabled="busy" @click="deleteDialog = false">{{ t('training_cvat.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="error" :loading="busy" @click="remove">{{ t('training_cvat.connections.actions.delete', '删除连接') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-container>
</template>

<style scoped>
.cvat-connections--embedded { container: cvat-settings / inline-size; width: 100%; }
.cvat-connections--embedded .cvat-page-header { margin-bottom: 12px !important; align-items: center; gap: 12px; flex-wrap: wrap; }
.cvat-connections--embedded :deep(.v-btn) { min-height: 32px; }
.cvat-connections--embedded .cvat-filter-toolbar { padding: 12px; }
.cvat-settings-empty { display: flex; flex-direction: column; padding: 20px 12px; align-items: center; justify-content: center; gap: 10px; min-height: 112px; }
@container cvat-settings (max-width: 760px) {
  .cvat-connections--embedded :deep(.cvat-connections__table) { display: none; }
  .cvat-connections--embedded .cvat-connections__mobile-list { display: grid; }
}

.cvat-connections {
  width: min(100%, var(--sm-page-max-width, 1600px));
  margin-inline: auto;
}

.cvat-connections :deep(.v-btn) {
  min-height: 44px;
  text-transform: none;
}

.cvat-connections :deep(.v-btn__content) {
  text-transform: none !important;
}

.cvat-page-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
}

.cvat-inline-note,
.cvat-token-help,
.cvat-permission-note {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}

.cvat-inline-note {
  padding: 10px 12px;
  border-radius: 6px;
  background: rgba(var(--v-theme-primary), 0.08);
  color: rgb(var(--v-theme-primary));
  font-size: 0.925rem;
}

.cvat-token-help {
  padding: 10px 12px;
  border-radius: 6px;
  background: rgba(var(--v-theme-warning), 0.1);
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.875rem;
  line-height: 1.45;
}

.cvat-permission-note {
  color: rgb(var(--v-theme-warning));
  font-size: 0.875rem;
}

.cvat-onboarding-panel {
  overflow: hidden;
  border-radius: 8px;
}

.cvat-onboarding-panel {
  padding: 20px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  background: rgb(var(--v-theme-surface));
}

.cvat-state-panel {
  display: grid;
  justify-items: center;
  padding: 32px 20px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
  text-align: center;
}

.cvat-onboarding-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
}

.cvat-onboarding-step {
  height: 100%;
  min-height: 142px;
  padding: 16px;
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), 0.06);
}

.cvat-onboarding-actions {
  display: flex;
  align-items: center;
  min-height: 40px;
  margin-top: 18px;
}

.cvat-table-panel {
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
}

.cvat-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  padding: 16px 16px 0;
}

.cvat-metric-card {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  padding: 16px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface));
}

.cvat-filter-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 16px;
}

.cvat-filter-toolbar__search {
  flex: 1 1 320px;
  min-width: 200px;
}

.cvat-filter-toolbar__status {
  flex: 0 1 180px;
  min-width: 150px;
}

.cvat-filter-empty {
  display: grid;
  justify-items: center;
  padding: 48px 20px;
  text-align: center;
}


.cvat-details-drawer :deep(.v-navigation-drawer__content) {
  background: rgb(var(--v-theme-surface));
}

.cvat-connections__mobile-list {
  display: none;
}


@media (max-width: 959px) {
  .cvat-page-header {
    flex-direction: column;
  }

  .cvat-onboarding-grid {
    grid-template-columns: 1fr;
  }

  .cvat-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 599px) {
  .cvat-connections__table {
    display: none;
  }

  .cvat-connections__mobile-list {
    display: grid;
    gap: 12px;
    padding: 12px;
  }

  .cvat-table-panel {
    border: 0;
    background: transparent;
  }

  .cvat-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    padding: 0 0 12px;
  }

  .cvat-metric-card {
    padding: 12px;
  }

  .cvat-filter-toolbar {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    padding: 0 0 12px;
  }

  .cvat-filter-toolbar__search,
  .cvat-filter-toolbar__status {
    min-width: 0;
  }

  .cvat-filter-toolbar__search {
    grid-column: 1 / -1;
  }

  .cvat-filter-toolbar > .v-btn {
    justify-self: end;
  }

}
</style>
