<template>
  <v-container
    fluid
    class="runtime-template-release-manager"
    :class="{ 'runtime-template-release-manager--detail-open': detailDrawerOpen }"
  >
    <header class="runtime-template-release-manager__header">
      <div class="runtime-template-release-manager__heading">
        <nav
          class="runtime-template-release-manager__breadcrumb"
          :aria-label="t('training_workspace.releaseManager.breadcrumbAria', '当前位置')"
        >
          <span>{{ t('training_workspace.releaseManager.breadcrumbTraining', '训练') }}</span>
          <v-icon icon="mdi-chevron-right" size="16" />
          <span>{{ t('training_workspace.releaseManager.breadcrumbWorkspace', '代码工作区') }}</span>
          <v-icon icon="mdi-chevron-right" size="16" />
          <span>{{ t('training_workspace.releaseManager.breadcrumbRuntime', '运行环境模板') }}</span>
        </nav>
        <h1 class="runtime-template-release-manager__title">
          {{ t('training_workspace.releaseManager.title', '运行环境模板发布') }}
        </h1>
      </div>
      <div class="runtime-template-release-manager__header-actions">
        <v-btn
          icon="mdi-refresh"
          variant="text"
          :aria-label="t('training_workspace.releaseManager.refreshAria', '刷新发布列表')"
          :title="t('training_workspace.releaseManager.refreshAria', '刷新发布列表')"
          :loading="busy"
          :disabled="busy"
          data-test="runtime-release-refresh"
          @click="refreshAll"
        />
        <v-btn
          v-if="canManage"
          color="primary"
          prepend-icon="mdi-plus"
          :disabled="busy"
          data-test="runtime-release-new"
          @click="toggleRegistration"
        >
          {{ t('training_workspace.releaseManager.newVersion', '发布新版本') }}
        </v-btn>
      </div>
    </header>

    <v-alert v-if="!canManage" type="warning" variant="tonal" class="runtime-template-release-manager__permission-alert">
      {{ t('training_workspace.releaseManager.noPermission', '没有管理运行环境模板发布的权限。') }}
    </v-alert>

    <template v-else>
      <v-alert v-if="loadError" type="error" variant="tonal" class="runtime-template-release-manager__load-error">
        <div class="runtime-template-release-manager__alert-content">
          <span>{{ loadError }}</span>
          <v-btn
            size="small"
            variant="tonal"
            :aria-label="t('training_workspace.releaseManager.retry', '重试')"
            @click="refreshAll"
          >
            {{ t('training_workspace.releaseManager.retry', '重试') }}
          </v-btn>
        </div>
      </v-alert>

      <v-progress-linear
        v-if="busy && !loadError && !releases.length"
        indeterminate
        color="primary"
        class="runtime-template-release-manager__loading"
      />

      <v-alert
        v-else-if="!busy && !loadError && !templateRows.length"
        type="info"
        variant="tonal"
        class="runtime-template-release-manager__empty"
      >
        {{ t('training_workspace.releaseManager.empty', '尚未登记运行环境模板发布包。') }}
      </v-alert>

      <div v-else-if="!loadError" class="runtime-template-release-manager__workspace">
        <section class="runtime-template-release-manager__list-column" :aria-label="t('training_workspace.releaseManager.listTitle', '模板列表')">
          <v-card variant="outlined" class="runtime-template-release-manager__surface runtime-template-release-manager__list-card sm-list-table--page-frame">
            <v-card-title class="runtime-template-release-manager__card-title">
              {{ t('training_workspace.releaseManager.listTitle', '模板列表') }}
            </v-card-title>

            <v-card-text class="runtime-template-release-manager__template-picker">
              <v-select
                :model-value="selectedTemplateId"
                :items="templateRows"
                item-title="name"
                item-value="id"
                variant="outlined"
                density="comfortable"
                hide-details
                :label="t('training_workspace.releaseManager.selectTemplate', '选择运行环境模板')"
                :disabled="busy"
                data-test="runtime-release-template-select"
                @update:model-value="selectTemplateById"
              >
                <template #item="{ props: itemProps, item }">
                  <v-list-item v-bind="itemProps" :title="item.raw.name">
                    <template #append>
                      <span class="runtime-template-release-manager__select-version">v{{ item.raw.version }}</span>
                    </template>
                  </v-list-item>
                </template>
              </v-select>
            </v-card-text>

            <div class="runtime-template-release-manager__responsive-list sm-page-table__body" role="list">
              <article
                v-for="release in templateRows"
                :key="`responsive-${release.id}`"
                class="runtime-template-release-manager__responsive-item"
                role="listitem"
              >
                <button
                  type="button"
                  class="runtime-template-release-manager__responsive-item-main"
                  :aria-label="t('training_workspace.releaseManager.actions.templateVersionAria', '打开 {name} v{version} 详情', { name: release.name, version: release.version })"
                  @click="selectTemplate(release)"
                >
                  <span class="runtime-template-release-manager__responsive-item-name">{{ release.name }}</span>
                  <span class="runtime-template-release-manager__responsive-item-version">v{{ release.version }}</span>
                </button>
                <div class="runtime-template-release-manager__responsive-item-meta">
                  <span class="text-caption text-medium-emphasis">
                    {{ release.architectures_json.join(', ') }}
                  </span>
                  <v-chip size="small" variant="tonal" :color="stateColor(release.rollout_state)">
                    {{ stateLabel(release.rollout_state) }}
                  </v-chip>
                </div>
                <v-btn
                  size="small"
                  variant="outlined"
                  prepend-icon="mdi-open-in-new"
                  :aria-label="t('training_workspace.releaseManager.actions.open', '查看模板详情')"
                  @click="selectTemplate(release)"
                >
                  {{ t('training_workspace.releaseManager.actions.open', '查看模板详情') }}
                </v-btn>
              </article>
            </div>

            <div class="runtime-template-release-manager__desktop-table sm-page-table__body">
              <v-table density="comfortable" class="runtime-template-release-manager__table">
                <thead>
                  <tr>
                    <th>{{ t('training_workspace.releaseManager.table.template', '模板') }}</th>
                    <th>{{ t('training_workspace.releaseManager.table.currentVersion', '当前版本') }}</th>
                    <th>{{ t('training_workspace.releaseManager.table.architectures', '架构') }}</th>
                    <th>{{ t('training_workspace.releaseManager.table.lifecycle', '生命周期') }}</th>
                    <th>{{ t('training_workspace.releaseManager.table.state', '状态') }}</th>
                    <th>{{ t('training_workspace.releaseManager.table.updatedAt', '更新时间') }}</th>
                    <th class="text-end">{{ t('training_workspace.releaseManager.table.actions', '操作') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="release in templateRows"
                    :key="release.id"
                    class="runtime-template-release-manager__row"
                    :class="{ 'runtime-template-release-manager__row--selected': release.id === selectedTemplateId }"
                    :aria-selected="release.id === selectedTemplateId"
                    @click="selectTemplate(release)"
                  >
                    <td>
                      <button
                        type="button"
                        class="runtime-template-release-manager__template-button"
                        @click.stop="selectTemplate(release)"
                      >
                        <span class="runtime-template-release-manager__template-name">{{ release.name }}</span>
                      </button>
                    </td>
                    <td class="runtime-template-release-manager__nowrap">v{{ release.version }}</td>
                    <td class="runtime-template-release-manager__nowrap">{{ release.architectures_json.join(', ') }}</td>
                    <td class="runtime-template-release-manager__cell-wrap">{{ lifecycleLabel(release) }}</td>
                    <td>
                      <v-chip size="small" variant="tonal" :color="stateColor(release.rollout_state)">
                        {{ stateLabel(release.rollout_state) }}
                      </v-chip>
                    </td>
                    <td class="runtime-template-release-manager__cell-muted">{{ formatDateTime(release.updated_at || release.published_at || release.created_at) }}</td>
                    <td class="text-end">
                      <v-btn
                        icon="mdi-dots-vertical"
                        size="small"
                        variant="text"
                        :aria-label="t('training_workspace.releaseManager.actions.open', '查看模板详情')"
                        :title="t('training_workspace.releaseManager.actions.open', '查看模板详情')"
                        @click.stop="selectTemplate(release)"
                      />
                    </td>
                  </tr>
                </tbody>
              </v-table>
            </div>

            <div class="runtime-template-release-manager__list-footer">
              <span class="text-caption text-medium-emphasis">
                {{ t('training_workspace.releaseManager.pagination.summary', '共 {count} 项', { count: templateRows.length }) }}
              </span>
              <span class="text-caption text-medium-emphasis">
                {{ t('training_workspace.releaseManager.pagination.pageSize', '10 条/页') }}
              </span>
            </div>
          </v-card>
        </section>

      </div>
    </template>

    <WorkspaceResponsivePanel
      v-if="canManage && registrationOpen"
      v-model="registrationOpen"
      :width="520"
      class="runtime-template-release-manager__registration-drawer"
      :label="t('training_workspace.releaseManager.registerTitle', '登记签名发布包')"
      data-test="runtime-release-registration-drawer"
      v-slot="{ mobile }"
    >
      <section class="sm-detail-panel sm-detail-panel--scrollable runtime-template-release-manager__registration-panel">
        <header class="sm-detail-panel__header runtime-template-release-manager__drawer-header">
          <PluginSheetHandle v-if="mobile" :label="t('training_workspace.sheet.close', '向下拖动或点击关闭')" @close="registrationOpen = false" />
          <div class="runtime-template-release-manager__drawer-heading">
            <h2>{{ t('training_workspace.releaseManager.registerTitle', '登记签名发布包') }}</h2>
          </div>
          <v-btn
            icon="mdi-close"
            variant="text"
            :aria-label="t('training_workspace.releaseManager.closeRegistration', '关闭发布登记')"
            :title="t('training_workspace.releaseManager.closeRegistration', '关闭发布登记')"
            data-test="runtime-release-registration-close"
            @click="registrationOpen = false"
          />
        </header>
        <div class="sm-detail-panel__body runtime-template-release-manager__panel-body">
        <v-alert v-if="registrationError" type="error" variant="tonal" density="compact" role="alert">{{ registrationError }}</v-alert>
        <v-card variant="outlined" class="runtime-template-release-manager__surface runtime-template-release-manager__registration-card">
          <v-card-text class="runtime-template-release-manager__registration-content">
            <v-file-input
              v-model="releaseFile"
              @update:model-value="registrationError = ''"
              :disabled="registering"
              accept="application/json,.json"
              variant="outlined"
              density="comfortable"
              hide-details="auto"
              prepend-inner-icon="mdi-file-certificate-outline"
              :label="t('training_workspace.releaseManager.fileLabel', '签名发布包')"
              :hint="t('training_workspace.releaseManager.fileHint', '上传由发布流程生成的签名 JSON 文件')"
              persistent-hint
            />
            <v-btn
              color="primary"
              :aria-label="t('training_workspace.releaseManager.register', '登记发布包')"
              :disabled="!releaseFile || registering"
              :loading="registering"
              data-test="runtime-release-register"
              @click="registerRelease"
            >
              {{ t('training_workspace.releaseManager.register', '登记发布包') }}
            </v-btn>
          </v-card-text>
        </v-card>
        </div>
      </section>
    </WorkspaceResponsivePanel>

    <WorkspaceResponsivePanel
      v-if="canManage && selectedRelease && detailDrawerOpen"
      v-model="detailDrawerOpen"
      :width="720"
      class="runtime-template-release-manager__detail-drawer"
      :label="t('training_workspace.releaseManager.detailAria', '运行环境模板详情')"
      data-test="runtime-release-detail-drawer"
      v-slot="{ mobile }"
    >
      <section class="sm-detail-panel sm-detail-panel--scrollable runtime-template-release-manager__detail-column">
        <header class="sm-detail-panel__header runtime-template-release-manager__drawer-header">
          <PluginSheetHandle v-if="mobile" :label="t('training_workspace.sheet.close', '向下拖动或点击关闭')" @close="detailDrawerOpen = false" />
          <div class="runtime-template-release-manager__drawer-heading">
            <PluginExpandableTitle :title="selectedRelease.name" :reset-key="selectedRelease.id" collapsible :expand-label="t('training_workspace.sheet.expandTitle', '展开完整标题')" :collapse-label="t('training_workspace.sheet.collapseTitle', '收起标题')" />
            <span>{{ t('training_workspace.releaseManager.detailTitle', '发布 v{version}', { version: selectedRelease.version }) }}</span>
          </div>
          <v-btn
            icon="mdi-close"
            variant="text"
            :aria-label="t('training_workspace.releaseManager.closeDetail', '关闭详情')"
            :title="t('training_workspace.releaseManager.closeDetail', '关闭详情')"
            data-test="runtime-release-detail-close"
            @click="detailDrawerOpen = false"
          />
        </header>
        <div class="sm-detail-panel__body runtime-template-release-manager__panel-body">

        <v-progress-linear v-if="detailLoading" indeterminate color="primary" class="runtime-template-release-manager__detail-loading" />

        <v-alert v-if="detailError" type="warning" variant="tonal" density="compact" class="runtime-template-release-manager__detail-error">
          {{ detailError }}
          <template #append>
            <v-btn variant="text" :disabled="detailLoading" @click="loadDetail(selectedTemplateId)">{{ t('training_workspace.releaseManager.retry', '重试') }}</v-btn>
          </template>
        </v-alert>

        <v-card variant="outlined" class="runtime-template-release-manager__surface runtime-template-release-manager__editor-card">
          <v-card-title class="runtime-template-release-manager__editor-heading">
            <span>{{ t('training_workspace.releaseManager.fields.releaseFacts', '发布信息') }}</span>
            <v-chip size="small" variant="tonal" :color="stateColor(selectedRelease.rollout_state)">
              {{ stateLabel(selectedRelease.rollout_state) }}
            </v-chip>
          </v-card-title>
          <v-card-text>
            <dl class="runtime-template-release-manager__fact-grid">
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.templateName', '模板名称') }}</dt>
                <dd>{{ selectedRelease.name }}</dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.version', '版本') }}</dt>
                <dd>v{{ selectedRelease.version }}</dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.runtimePool', '兼容 Runtime Pool') }}</dt>
                <dd>{{ matchingPoolSummary }}</dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.targetKind', '目标实例类型') }}</dt>
                <dd>{{ targetKindSummary }}</dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.architecture', '架构') }}</dt>
                <dd>{{ selectedRelease.architectures_json.join(', ') }}</dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.lifecycle', '生命周期') }}</dt>
                <dd>{{ lifecycleLabel(selectedRelease) }}</dd>
              </div>
              <div class="runtime-template-release-manager__fact runtime-template-release-manager__fact--wide">
                <dt>{{ t('training_workspace.releaseManager.fields.image', '容器镜像摘要') }}</dt>
                <dd>
                  <code
                    class="runtime-template-release-manager__fact-value runtime-template-release-manager__fact-value--mono"
                    :title="selectedRelease.image_digest || notProvidedLabel"
                  >{{ selectedRelease.image_digest || notProvidedLabel }}</code>
                </dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.startupCommand', '启动命令') }}</dt>
                <dd><code class="runtime-template-release-manager__fact-value runtime-template-release-manager__fact-value--mono">{{ runtimeText(selectedRelease, 'startup_command') }}</code></dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.healthPath', '健康检查路径') }}</dt>
                <dd><code class="runtime-template-release-manager__fact-value runtime-template-release-manager__fact-value--mono">{{ runtimeText(selectedRelease, 'health_check_path') }}</code></dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.ide', 'IDE') }}</dt>
                <dd>{{ runtimeText(selectedRelease, 'editor') }}</dd>
              </div>
              <div class="runtime-template-release-manager__fact">
                <dt>{{ t('training_workspace.releaseManager.fields.codeRepository', '代码仓库集成') }}</dt>
                <dd class="runtime-template-release-manager__integration-value">
                  <v-icon :icon="codeRepositoryEnabled === true ? 'mdi-check-circle-outline' : 'mdi-minus-circle-outline'" :color="codeRepositoryEnabled === true ? 'success' : undefined" size="18" />
                  <span>{{ codeRepositoryStateLabel }}</span>
                </dd>
              </div>
            </dl>
            <p class="runtime-template-release-manager__readonly-hint">
              <v-icon icon="mdi-lock-outline" size="15" />
              {{ t('training_workspace.releaseManager.readonlyHint', '字段来自已验证的签名发布包，仅供只读核对。') }}
            </p>
          </v-card-text>
          <v-card-actions class="runtime-template-release-manager__editor-actions">
            <v-btn
              variant="outlined"
              disabled
              :title="t('training_workspace.releaseManager.actions.saveDraftHint', '草稿必须由签名发布包登记生成')"
            >
              {{ t('training_workspace.releaseManager.actions.saveDraft', '保存草稿') }}
            </v-btn>
            <v-btn
              v-if="selectedRelease.rollout_state === 'draft'"
              variant="outlined"
              :loading="transitioning === selectedRelease.id"
              :disabled="busy || Boolean(detailError)"
              @click="transition(selectedRelease, 'canary')"
            >
              {{ t('training_workspace.releaseManager.actions.canary', '进入灰度') }}
            </v-btn>
            <v-btn
              v-else-if="selectedRelease.rollout_state === 'canary'"
              color="primary"
              :loading="transitioning === selectedRelease.id"
              :disabled="busy || Boolean(detailError)"
              @click="transition(selectedRelease, 'active')"
            >
              {{ t('training_workspace.releaseManager.actions.release', '全量发布') }}
            </v-btn>
            <v-btn v-else variant="outlined" disabled>
              {{ t('training_workspace.releaseManager.actions.noAction', '暂无可用操作') }}
            </v-btn>
          </v-card-actions>
        </v-card>

        <v-card variant="outlined" class="runtime-template-release-manager__surface runtime-template-release-manager__checks-card">
          <v-card-title class="runtime-template-release-manager__card-title">
            {{ t('training_workspace.releaseManager.checks.title', '发布校验') }}
          </v-card-title>
          <v-card-text class="runtime-template-release-manager__checks">
            <div v-for="check in releaseChecks" :key="check.key" class="runtime-template-release-manager__check-row">
              <v-icon :icon="check.passed ? 'mdi-check-circle' : 'mdi-alert-circle-outline'" :color="check.passed ? 'success' : 'warning'" size="18" />
              <div class="runtime-template-release-manager__check-copy">
                <span>{{ check.label }}</span>
                <small>{{ check.detail }}</small>
              </div>
              <span class="runtime-template-release-manager__check-result" :class="{ 'runtime-template-release-manager__check-result--pass': check.passed }">
                {{ check.passed ? t('training_workspace.releaseManager.checks.pass', '通过') : t('training_workspace.releaseManager.checks.attention', '需关注') }}
              </span>
            </div>
          </v-card-text>
        </v-card>

        <v-card variant="outlined" class="runtime-template-release-manager__surface runtime-template-release-manager__history-card">
          <v-card-title class="runtime-template-release-manager__card-title">
            {{ t('training_workspace.releaseManager.history.title', '版本历史') }}
          </v-card-title>
          <div class="runtime-template-release-manager__history-table-wrap">
            <v-table density="comfortable" class="runtime-template-release-manager__history-table">
              <thead>
                <tr>
                  <th>{{ t('training_workspace.releaseManager.history.version', '版本') }}</th>
                  <th>{{ t('training_workspace.releaseManager.history.state', '状态') }}</th>
                  <th>{{ t('training_workspace.releaseManager.history.architecture', '架构') }}</th>
                  <th>{{ t('training_workspace.releaseManager.history.lifecycle', '生命周期') }}</th>
                  <th>{{ t('training_workspace.releaseManager.history.releaseTime', '发布时间') }}</th>
                  <th>{{ t('training_workspace.releaseManager.history.publisher', '发布人') }}</th>
                  <th>{{ t('training_workspace.releaseManager.history.note', '备注') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="release in releaseHistory" :key="`history-${release.id}`">
                  <td class="runtime-template-release-manager__nowrap">v{{ release.version }}</td>
                  <td><v-chip size="small" variant="tonal" :color="stateColor(release.rollout_state)">{{ stateLabel(release.rollout_state) }}</v-chip></td>
                  <td class="runtime-template-release-manager__nowrap">{{ release.architectures_json.join(', ') }}</td>
                  <td class="runtime-template-release-manager__cell-wrap">{{ lifecycleLabel(release) }}</td>
                  <td class="runtime-template-release-manager__cell-muted">{{ formatDateTime(release.published_at || release.updated_at || release.created_at) }}</td>
                  <td>{{ t('training_workspace.releaseManager.publisher.system', '发布服务') }}</td>
                  <td class="runtime-template-release-manager__cell-muted">{{ historyNote(release) }}</td>
                </tr>
              </tbody>
            </v-table>
          </div>
          <div class="runtime-template-release-manager__history-mobile" role="list">
            <article v-for="release in releaseHistory" :key="`history-mobile-${release.id}`" class="runtime-template-release-manager__history-item" role="listitem">
              <div class="runtime-template-release-manager__history-item-heading">
                <strong>v{{ release.version }}</strong>
                <v-chip size="small" variant="tonal" :color="stateColor(release.rollout_state)">{{ stateLabel(release.rollout_state) }}</v-chip>
              </div>
              <dl>
                <div><dt>{{ t('training_workspace.releaseManager.history.architecture', '架构') }}</dt><dd>{{ release.architectures_json.join(', ') }}</dd></div>
                <div><dt>{{ t('training_workspace.releaseManager.history.releaseTime', '发布时间') }}</dt><dd>{{ formatDateTime(release.published_at || release.updated_at || release.created_at) }}</dd></div>
                <div><dt>{{ t('training_workspace.releaseManager.history.publisher', '发布人') }}</dt><dd>{{ t('training_workspace.releaseManager.publisher.system', '发布服务') }}</dd></div>
              </dl>
            </article>
          </div>
          <div class="runtime-template-release-manager__list-footer">
            <span class="text-caption text-medium-emphasis">
              {{ t('training_workspace.releaseManager.pagination.summary', '共 {count} 项', { count: releaseHistory.length }) }}
            </span>
            <span class="text-caption text-medium-emphasis">
              {{ t('training_workspace.releaseManager.pagination.pageSize', '10 条/页') }}
            </span>
          </div>
        </v-card>
        </div>
      </section>
    </WorkspaceResponsivePanel>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { PluginSheetHandle, PluginExpandableTitle } from '@tenon/plugin-ui'
import WorkspaceResponsivePanel from './components/WorkspaceResponsivePanel.vue'
import { useRuntimeReleaseDetail } from './composables/useRuntimeReleaseDetail.ts'
import { useWorkspaceApi, workspaceErrorMessage, workspaceErrorStatus } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { workspaceEndpoints } from './composables/workspaceEndpoints.ts'
import {
  parseRuntimePoolCatalog,
  parseRuntimeReleaseList,
  type RuntimePoolOption,
  type RuntimeRelease,
} from './composables/runtimeReleaseParsers.ts'

interface ReleaseCheck {
  key: string
  label: string
  detail: string
  passed: boolean
}

const { apiCall, hasPermission, loading, notify } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const releases = ref<RuntimeRelease[]>([])
const poolOptions = ref<RuntimePoolOption[]>([])
const selectedTemplateId = ref('')
const releaseFile = ref<File | null>(null)
const loadError = ref('')
const poolError = ref('')
const registrationOpen = ref(false)
const detailDrawerOpen = ref(false)
const registering = ref(false)
const registrationError = ref('')
const transitioning = ref('')
const { release: detailRelease, history: releaseHistory, error: detailError, loading: detailLoading, load: loadDetail, clear: clearDetail } = useRuntimeReleaseDetail({
  fetch: id => apiCall<unknown>(client => client.get(workspaceEndpoints.runtimeTemplateRelease(id)), true),
  fallback: id => templateRows.value.find(item => item.id === id) || null,
  history: release => releases.value.filter(item => item.name === release.name).sort((left, right) => right.version - left.version),
  invalidMessage: () => t('training_workspace.releaseManager.invalidDetail', '模板详情响应无效，请重试'),
  errorMessage: error => releaseErrorMessage(error, 'training_workspace.releaseManager.detailError', '无法加载模板详情，当前显示列表中的已知信息'),
})
const busy = computed(() => loading.value > 0 || detailLoading.value)
const canManage = computed(() => hasPermission('plugin.training-workspace.workspace.template.manage'))
const notProvidedLabel = computed(() => t('training_workspace.releaseManager.notProvided', '发布包未提供'))

const templateRows = computed<RuntimeRelease[]>(() => {
  const latest = new Map<string, RuntimeRelease>()
  for (const release of releases.value) {
    const current = latest.get(release.name)
    if (!current || release.version > current.version) latest.set(release.name, release)
  }
  return [...latest.values()].sort((left, right) => left.name.localeCompare(right.name))
})

const selectedTemplate = computed(() => templateRows.value.find(item => item.id === selectedTemplateId.value) || null)
const selectedRelease = computed(() => detailRelease.value?.id === selectedTemplateId.value ? detailRelease.value : selectedTemplate.value)
const matchingPools = computed(() => {
  const releaseArchitectures = new Set(selectedRelease.value?.architectures_json || [])
  return poolOptions.value.filter(pool => pool.architectures.some(architecture => releaseArchitectures.has(architecture)))
})
const matchingPoolSummary = computed(() => {
  if (poolError.value) return t('training_workspace.releaseManager.poolCatalogUnavailable', 'Runtime Pool 目录暂时不可用')
  if (!matchingPools.value.length) return t('training_workspace.releaseManager.noMatchingPools', '没有兼容的 Runtime Pool')
  return t('training_workspace.releaseManager.poolSummary', '{count} 个兼容 Runtime Pool', { count: matchingPools.value.length })
})
const targetKindSummary = computed(() => {
  const targetKinds = [...new Set(matchingPools.value.map(pool => pool.target_kind))]
  if (targetKinds.length === 1) return targetKindLabel(matchingPools.value[0] || null)
  if (targetKinds.length > 1) return t('training_workspace.releaseManager.multipleTargetKinds', '多种目标实例类型')
  return notProvidedLabel.value
})
const codeRepositoryEnabled = computed<boolean | null>(() => {
  const value = runtimeValue(selectedRelease.value, 'code_repository_integration')
  return typeof value === 'boolean' ? value : null
})
const codeRepositoryStateLabel = computed(() => {
  if (codeRepositoryEnabled.value === null) return notProvidedLabel.value
  return codeRepositoryEnabled.value
    ? t('training_workspace.releaseManager.enabled', '已启用')
    : t('training_workspace.releaseManager.disabled', '未启用')
})
const releaseChecks = computed<ReleaseCheck[]>(() => {
  const release = selectedRelease.value
  const hasDefinition = Boolean(release && release.name && release.version > 0 && release.architectures_json.length > 0 && release.verified_at)
  const digestLocked = Boolean(release?.image_digest && /^sha256:[0-9a-f]{64}$/.test(release.image_digest))
  const poolAvailable = matchingPools.value.some(pool => pool.available && !pool.draining)
  const healthConfigured = Boolean(runtimeRawText(release, 'health_check_path'))
  return [
    {
      key: 'definition',
      label: t('training_workspace.releaseManager.checks.definition', '模板定义校验'),
      detail: hasDefinition ? t('training_workspace.releaseManager.checks.definitionPass', '签名包中的名称、版本和架构有效') : t('training_workspace.releaseManager.checks.definitionAttention', '缺少可验证的模板定义'),
      passed: hasDefinition,
    },
    {
      key: 'digest',
      label: t('training_workspace.releaseManager.checks.digest', '镜像摘要锁定'),
      detail: digestLocked ? t('training_workspace.releaseManager.checks.digestPass', '镜像使用 sha256 摘要') : t('training_workspace.releaseManager.checks.digestAttention', '镜像摘要未提供或格式无效'),
      passed: digestLocked,
    },
    {
      key: 'pool',
      label: t('training_workspace.releaseManager.checks.pool', 'Runtime Pool 可用性'),
      detail: poolError.value ? t('training_workspace.releaseManager.checks.poolUnavailable', 'Runtime Pool 目录暂时不可用') : poolAvailable ? t('training_workspace.releaseManager.checks.poolPass', '存在匹配且可用的 Runtime Pool') : t('training_workspace.releaseManager.checks.poolAttention', '没有匹配的可用 Runtime Pool'),
      passed: poolAvailable,
    },
    {
      key: 'health',
      label: t('training_workspace.releaseManager.checks.health', '健康检查配置'),
      detail: healthConfigured ? t('training_workspace.releaseManager.checks.healthPass', '签名包提供健康检查路径') : t('training_workspace.releaseManager.checks.healthAttention', '签名包未提供健康检查路径'),
      passed: healthConfigured,
    },
    {
      key: 'permission',
      label: t('training_workspace.releaseManager.checks.permission', '权限校验'),
      detail: canManage.value ? t('training_workspace.releaseManager.checks.permissionPass', '当前账户具有发布管理权限') : t('training_workspace.releaseManager.checks.permissionAttention', '当前账户没有发布管理权限'),
      passed: canManage.value,
    },
  ]
})

function releaseErrorMessage(error: unknown, fallbackKey: string, fallback: string): string {
  const fallbackMessage = t(fallbackKey, fallback)
  const message = workspaceErrorMessage(error, fallbackMessage)
  const status = workspaceErrorStatus(error)
  return status !== null && status >= 500 ? fallbackMessage : message
}

function stateLabel(value: RuntimeRelease['rollout_state']): string {
  const fallback: Record<RuntimeRelease['rollout_state'], string> = {
    draft: '草稿',
    canary: '灰度中',
    active: '已发布',
    deprecated: '已弃用',
    blocked: '已阻断',
  }
  return t(`training_workspace.releaseManager.states.${value}`, fallback[value])
}

function stateColor(value: RuntimeRelease['rollout_state']): string {
  return ({ draft: 'grey', canary: 'warning', active: 'success', deprecated: 'grey', blocked: 'error' } as Record<RuntimeRelease['rollout_state'], string>)[value]
}

function runtimeValue(release: RuntimeRelease | null, key: string): unknown {
  const definition = release?.template_definition_json
  if (definition && Object.prototype.hasOwnProperty.call(definition, key)) return definition[key as keyof typeof definition]
  const defaults = release?.runtime_defaults_json
  return defaults && Object.prototype.hasOwnProperty.call(defaults, key) ? defaults[key] : undefined
}

function runtimeRawText(release: RuntimeRelease | null, key: string): string {
  const value = runtimeValue(release, key)
  return typeof value === 'string' ? value.trim() : ''
}

function runtimeText(release: RuntimeRelease | null, key: string): string {
  return runtimeRawText(release, key) || notProvidedLabel.value
}

function lifecycleLabel(release: RuntimeRelease): string {
  const value = runtimeRawText(release, 'lifecycle') || runtimeRawText(release, 'storage_mode')
  if (value === 'persistent' || value === 'shared') return t('training_workspace.releaseManager.lifecycle.persistent', '持久化')
  if (value === 'ephemeral' || value === 'node_local') return t('training_workspace.releaseManager.lifecycle.ephemeral', '临时')
  return notProvidedLabel.value
}

function targetKindLabel(pool: RuntimePoolOption | null): string {
  if (!pool) return notProvidedLabel.value
  return t(`training_workspace.releaseManager.targetKinds.${pool.target_kind}`, pool.target_kind)
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return notProvidedLabel.value
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return notProvidedLabel.value
  return new Intl.DateTimeFormat(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }).format(date)
}

function historyNote(release: RuntimeRelease): string {
  if (release.rollout_state === 'blocked' && release.block_reason) return release.block_reason
  return t('training_workspace.releaseManager.history.noNote', '—')
}

function toggleRegistration(): void {
  registrationOpen.value = !registrationOpen.value
  if (registrationOpen.value) detailDrawerOpen.value = false
}

function selectTemplate(release: RuntimeRelease): void {
  if (selectedTemplateId.value === release.id) {
    detailDrawerOpen.value = true
    if (detailLoading.value || (detailRelease.value?.id === release.id && !detailError.value)) return
  }
  selectedTemplateId.value = release.id
  detailDrawerOpen.value = true
  void loadDetail(release.id)
}

function selectTemplateById(value: string | null): void {
  const release = templateRows.value.find(item => item.id === value)
  if (release) selectTemplate(release)
}

async function loadReleases(): Promise<void> {
  if (!canManage.value) return
  loadError.value = ''
  try {
    const result: unknown = await apiCall<unknown>(client => client.get(workspaceEndpoints.runtimeTemplateReleases()), true)
    const parsed = parseRuntimeReleaseList(result)
    if (!parsed) throw new Error(t('training_workspace.releaseManager.invalidResponse', '发布列表响应无效，请重试'))
    releases.value = parsed
    const selected = templateRows.value.find(item => item.id === selectedTemplateId.value)
    if (!selected) {
      selectedTemplateId.value = ''
      clearDetail()
      detailDrawerOpen.value = false
      return
    }
    selectedTemplateId.value = selected.id
    if (detailDrawerOpen.value || detailRelease.value?.id === selected.id) await loadDetail(selected.id)
  } catch (error) {
    loadError.value = releaseErrorMessage(error, 'training_workspace.releaseManager.loadError', '无法加载运行环境模板发布列表，请重试')
  }
}

async function loadPoolCatalog(): Promise<void> {
  if (!canManage.value) return
  poolError.value = ''
  try {
    const result: unknown = await apiCall<unknown>(client => client.get(workspaceEndpoints.runtimeTemplateReleaseCatalog()), true)
    const parsed = parseRuntimePoolCatalog(result)
    if (!parsed) throw new Error(t('training_workspace.releaseManager.invalidCatalog', '工作区资源池目录响应无效'))
    poolOptions.value = parsed
  } catch (error) {
    poolError.value = releaseErrorMessage(error, 'training_workspace.releaseManager.catalogError', '无法加载工作区资源池目录')
    poolOptions.value = []
  }
}

async function refreshAll(): Promise<void> {
  await Promise.all([loadReleases(), loadPoolCatalog()])
}

function rollbackTarget(release: RuntimeRelease): string {
  if (release.rollback_target_id) return release.rollback_target_id
  return releaseHistory.value
    .filter(candidate => candidate.id !== release.id && candidate.name === release.name && candidate.version < release.version && candidate.vulnerability_state === 'clean' && candidate.verified_at && ['active', 'deprecated'].includes(candidate.rollout_state))
    .sort((left, right) => right.version - left.version)[0]?.id || ''
}

async function registerRelease(): Promise<void> {
  const file = releaseFile.value
  if (!file || registering.value || !canManage.value) return
  registrationError.value = ''
  registering.value = true
  try {
    let parsed: unknown
    try {
      parsed = JSON.parse(await file.text())
    } catch {
      registrationError.value = t('training_workspace.releaseManager.invalidPackage', '签名发布包格式无效')
      return
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      registrationError.value = t('training_workspace.releaseManager.invalidPackage', '签名发布包格式无效')
      return
    }
    await apiCall(client => client.post(workspaceEndpoints.runtimeTemplateReleases(), parsed), true)
    releaseFile.value = null
    registrationOpen.value = false
    notify(t('training_workspace.releaseManager.notifications.registered', '运行环境模板发布包已登记'), 'success')
    await loadReleases()
  } catch {
    registrationError.value = t('training_workspace.releaseManager.operationError', '运行环境模板发布操作失败，请重试')
  } finally {
    registering.value = false
  }
}

async function transition(release: RuntimeRelease, targetState: 'canary' | 'active'): Promise<void> {
  if (!canManage.value || detailLoading.value || detailError.value || detailRelease.value?.id !== release.id) return
  transitioning.value = release.id
  try {
    await apiCall(client => client.post(workspaceEndpoints.transitionRuntimeTemplateRelease(release.id), {
      target_state: targetState,
      canary_percent: targetState === 'canary' ? 100 : 0,
      rollback_target_id: rollbackTarget(release),
      block_reason: '',
    }))
    notify(targetState === 'canary'
      ? t('training_workspace.releaseManager.notifications.canary', '运行环境模板已进入灰度')
      : t('training_workspace.releaseManager.notifications.released', '运行环境模板已全量发布'), 'success')
    await loadReleases()
  } catch (error) {
    notify(releaseErrorMessage(error, 'training_workspace.releaseManager.operationError', '运行环境模板发布操作失败，请重试'), 'error')
  } finally {
    transitioning.value = ''
  }
}

onMounted(refreshAll)
</script>

<style scoped>
.runtime-template-release-manager {
  min-height: 0;
  margin: 0;
  padding: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-background));
}

.runtime-template-release-manager__header,
.runtime-template-release-manager__header-actions,
.runtime-template-release-manager__drawer-header,
.runtime-template-release-manager__editor-heading,
.runtime-template-release-manager__editor-actions,
.runtime-template-release-manager__alert-content,
.runtime-template-release-manager__list-footer,
.runtime-template-release-manager__history-item-heading,
.runtime-template-release-manager__integration-value {
  display: flex;
  align-items: center;
}

.runtime-template-release-manager__header {
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 16px;
}

.runtime-template-release-manager__heading,
.runtime-template-release-manager__detail-column,
.runtime-template-release-manager__list-column,
.runtime-template-release-manager__surface,
.runtime-template-release-manager__registration-content,
.runtime-template-release-manager__fact-grid,
.runtime-template-release-manager__check-copy {
  min-width: 0;
}

.runtime-template-release-manager__breadcrumb {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-bottom: 12px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
}

.runtime-template-release-manager__breadcrumb span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.runtime-template-release-manager__title {
  margin: 0;
  color: rgb(var(--v-theme-on-background));
  font-size: 18px;
  font-weight: 700;
  line-height: 1.35;
}


.runtime-template-release-manager__header-actions {
  flex: 0 0 auto;
  gap: 8px;
}

.runtime-template-release-manager__registration-card,
.runtime-template-release-manager__surface,
.runtime-template-release-manager :deep(.v-card--variant-outlined) {
  border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity));
  background: rgb(var(--v-theme-surface));
}

.runtime-template-release-manager__registration-card {
  margin-bottom: 16px;
}

/* 抽屉与底部面板内复用表面不再叠加二层边框 */
.sm-detail-panel__body .runtime-template-release-manager__surface {
  border: 0 !important;
  border-radius: 0;
  box-shadow: none !important;
  background: transparent;
}

.sm-detail-panel__body .runtime-template-release-manager__surface + .runtime-template-release-manager__surface {
  margin-top: 16px;
  padding-top: 16px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity)) !important;
}

.sm-detail-panel__body .runtime-template-release-manager__surface :deep(.v-card-title),
.sm-detail-panel__body .runtime-template-release-manager__surface :deep(.v-card-text),
.sm-detail-panel__body .runtime-template-release-manager__surface :deep(.v-card-actions) {
  padding-inline: 0;
}

.runtime-template-release-manager__card-title {
  padding: 16px 20px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 16px;
  font-weight: 650;
}

.runtime-template-release-manager__registration-content {
  display: flex;
  align-items: flex-start;
  gap: 14px;
}

.runtime-template-release-manager__registration-content :deep(.v-input) {
  flex: 1 1 auto;
}

.runtime-template-release-manager__registration-content > .v-btn {
  flex: 0 0 auto;
  margin-top: 2px;
}

.runtime-template-release-manager__load-error,
.runtime-template-release-manager__permission-alert,
.runtime-template-release-manager__empty,
.runtime-template-release-manager__loading {
  margin-bottom: 16px;
}

.runtime-template-release-manager__alert-content {
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}

.runtime-template-release-manager__workspace {
  display: block;
}

.runtime-template-release-manager__detail-column {
  display: flex;
  flex-direction: column;
  gap: 0;
}

.runtime-template-release-manager__list-column {
  min-width: 0;
}

.runtime-template-release-manager__list-card {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.runtime-template-release-manager__desktop-table {
  min-width: 0;
}

.runtime-template-release-manager__detail-drawer {
  color: rgb(var(--v-theme-on-surface));
}

.runtime-template-release-manager__registration-drawer {
  color: rgb(var(--v-theme-on-surface));
}

.runtime-template-release-manager__registration-drawer :deep(.v-navigation-drawer__content) {
  overflow-x: hidden;
  background: rgb(var(--v-theme-surface));
}

.runtime-template-release-manager__registration-panel {
  min-height: 0;
}

.runtime-template-release-manager__registration-drawer .runtime-template-release-manager__registration-content {
  flex-direction: column;
}

.runtime-template-release-manager__registration-drawer .runtime-template-release-manager__registration-content > .v-btn {
  align-self: flex-end;
  margin-top: 0;
}

.runtime-template-release-manager__detail-drawer :deep(.v-navigation-drawer__content) {
  overflow-x: hidden;
  background: rgb(var(--v-theme-surface));
}

.runtime-template-release-manager__panel-body { display: flex; flex-direction: column; gap: 16px; }
.runtime-template-release-manager__panel-body > * { flex-shrink: 0; }

.runtime-template-release-manager__drawer-header {
  justify-content: space-between;
  gap: 16px;
  padding-right: 20px;
  padding-bottom: 16px;
  padding-left: 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.runtime-template-release-manager__drawer-heading {
  min-width: 0;
}

.runtime-template-release-manager__drawer-heading h2 {
  overflow-wrap: anywhere;
  margin: 3px 0 2px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 19px;
  font-weight: 700;
  line-height: 1.3;
}

.runtime-template-release-manager__drawer-heading > span:last-child {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
}

.runtime-template-release-manager__drawer-kicker {
  color: rgb(var(--v-theme-primary));
  font-size: 12px;
  font-weight: 600;
}

.runtime-template-release-manager__template-picker {
  display: none;
}

.runtime-template-release-manager__responsive-list {
  display: none;
}

.runtime-template-release-manager__table,
.runtime-template-release-manager__history-table {
  width: 100%;
}

.runtime-template-release-manager__table :deep(table),
.runtime-template-release-manager__history-table :deep(table) {
  table-layout: fixed;
}

.runtime-template-release-manager__table :deep(th),
.runtime-template-release-manager__table :deep(td),
.runtime-template-release-manager__history-table :deep(th),
.runtime-template-release-manager__history-table :deep(td) {
  min-width: 0;
  max-width: 0;
  overflow: hidden;
  padding: 12px !important;
  text-overflow: ellipsis;
  vertical-align: middle;
}

.runtime-template-release-manager__table :deep(th:first-child),
.runtime-template-release-manager__table :deep(td:first-child) {
  padding-left: 20px !important;
}

.runtime-template-release-manager__table :deep(th:last-child),
.runtime-template-release-manager__table :deep(td:last-child) {
  padding-right: 20px !important;
}

.runtime-template-release-manager__table :deep(td:last-child .v-btn) {
  margin-inline-end: -8px;
}

.runtime-template-release-manager__history-table :deep(th:first-child),
.runtime-template-release-manager__history-table :deep(td:first-child) {
  padding-left: 16px !important;
}

.runtime-template-release-manager__history-table :deep(th:last-child),
.runtime-template-release-manager__history-table :deep(td:last-child) {
  padding-right: 16px !important;
}

.runtime-template-release-manager__table :deep(tbody tr:last-child td),
.runtime-template-release-manager__history-table :deep(tbody tr:last-child td) {
  border-bottom: 0;
}

.runtime-template-release-manager__table :deep(th),
.runtime-template-release-manager__history-table :deep(th) {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
}

.runtime-template-release-manager__table :deep(th:nth-child(1)),
.runtime-template-release-manager__table :deep(td:nth-child(1)) { width: 24%; }
.runtime-template-release-manager__table :deep(th:nth-child(2)),
.runtime-template-release-manager__table :deep(td:nth-child(2)) { width: 12%; }
.runtime-template-release-manager__table :deep(th:nth-child(3)),
.runtime-template-release-manager__table :deep(td:nth-child(3)) { width: 12%; }
.runtime-template-release-manager__table :deep(th:nth-child(4)),
.runtime-template-release-manager__table :deep(td:nth-child(4)) { width: 14%; }
.runtime-template-release-manager__table :deep(th:nth-child(5)),
.runtime-template-release-manager__table :deep(td:nth-child(5)) { width: 12%; }
.runtime-template-release-manager__table :deep(th:nth-child(6)),
.runtime-template-release-manager__table :deep(td:nth-child(6)) { width: 19%; }
.runtime-template-release-manager__table :deep(th:nth-child(7)),
.runtime-template-release-manager__table :deep(td:nth-child(7)) { width: 7%; }

.runtime-template-release-manager__row {
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.runtime-template-release-manager__row:hover,
.runtime-template-release-manager__row--selected {
  background: rgba(var(--v-theme-primary), 0.07);
}

.runtime-template-release-manager__template-button {
  display: block;
  max-width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-primary));
  cursor: pointer;
  font: inherit;
  text-align: left;
}

.runtime-template-release-manager__template-name,
.runtime-template-release-manager__cell-wrap,
.runtime-template-release-manager__cell-muted {
  overflow-wrap: anywhere;
}

.runtime-template-release-manager__template-name {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.runtime-template-release-manager__cell-muted {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 12px;
}

.runtime-template-release-manager__nowrap {
  white-space: nowrap;
}

.runtime-template-release-manager__list-footer {
  justify-content: space-between;
  gap: 12px;
  min-height: 48px;
  padding: 12px 20px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.sm-detail-panel__body .runtime-template-release-manager__list-footer {
  padding-inline: 0;
}

.runtime-template-release-manager__editor-heading {
  justify-content: space-between;
  gap: 12px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 17px;
  font-weight: 650;
}

.runtime-template-release-manager__detail-loading {
  flex: 0 0 auto;
}

.runtime-template-release-manager__fact-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin: 0;
}

.runtime-template-release-manager__fact {
  min-width: 0;
  padding: 4px 0;
}

.runtime-template-release-manager__fact--wide {
  grid-column: 1 / -1;
}

.runtime-template-release-manager__fact dt {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 11px;
  line-height: 1.35;
}

.runtime-template-release-manager__fact dd {
  min-width: 0;
  margin: 5px 0 0;
  overflow-wrap: anywhere;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  line-height: 1.45;
}

.runtime-template-release-manager__fact-value {
  display: block;
  max-width: 100%;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.runtime-template-release-manager__fact-value--mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', monospace;
  font-size: 12px;
}

.runtime-template-release-manager__integration-value {
  justify-content: flex-start;
  gap: 6px;
}

.runtime-template-release-manager__readonly-hint {
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 14px 0 0;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 12px;
  line-height: 1.5;
}

.runtime-template-release-manager__editor-actions {
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
  padding: 0 16px 16px;
}

.runtime-template-release-manager__checks {
  display: grid;
  gap: 14px;
}

.runtime-template-release-manager__check-row {
  display: grid;
  grid-template-columns: 20px minmax(0, 1fr) auto;
  align-items: start;
  gap: 8px;
}

.runtime-template-release-manager__check-copy {
  display: grid;
  gap: 3px;
}

.runtime-template-release-manager__check-copy span {
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
}

.runtime-template-release-manager__check-copy small {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 11px;
  line-height: 1.4;
}

.runtime-template-release-manager__check-result {
  color: rgb(var(--v-theme-warning));
  font-size: 12px;
  white-space: nowrap;
}

.runtime-template-release-manager__check-result--pass {
  color: rgb(var(--v-theme-success));
}

.runtime-template-release-manager__history-card {
  overflow: hidden;
}

.runtime-template-release-manager__history-table-wrap {
  overflow-x: auto;
}

.runtime-template-release-manager__history-table :deep(th:nth-child(1)),
.runtime-template-release-manager__history-table :deep(td:nth-child(1)) { width: 9%; }
.runtime-template-release-manager__history-table :deep(th:nth-child(2)),
.runtime-template-release-manager__history-table :deep(td:nth-child(2)) { width: 15%; }
.runtime-template-release-manager__history-table :deep(th:nth-child(3)),
.runtime-template-release-manager__history-table :deep(td:nth-child(3)) { width: 14%; }
.runtime-template-release-manager__history-table :deep(th:nth-child(4)),
.runtime-template-release-manager__history-table :deep(td:nth-child(4)) { width: 14%; }
.runtime-template-release-manager__history-table :deep(th:nth-child(5)),
.runtime-template-release-manager__history-table :deep(td:nth-child(5)) { width: 19%; }
.runtime-template-release-manager__history-table :deep(th:nth-child(6)),
.runtime-template-release-manager__history-table :deep(td:nth-child(6)) { width: 14%; }
.runtime-template-release-manager__history-table :deep(th:nth-child(7)),
.runtime-template-release-manager__history-table :deep(td:nth-child(7)) { width: 15%; }

.runtime-template-release-manager__history-table :deep(table) {
  min-width: 640px;
}

.runtime-template-release-manager__history-mobile {
  display: none;
}

.runtime-template-release-manager__history-item {
  display: grid;
  gap: 12px;
  padding: 14px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
}

.runtime-template-release-manager__history-item-heading {
  justify-content: space-between;
  gap: 8px;
}

.runtime-template-release-manager__history-item dl {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 16px;
  margin: 0;
}

.runtime-template-release-manager__history-item dt {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 11px;
}

.runtime-template-release-manager__history-item dd {
  margin: 3px 0 0;
  overflow-wrap: anywhere;
  font-size: 13px;
}

@media (max-width: 1199px) {
  .runtime-template-release-manager__table :deep(th),
  .runtime-template-release-manager__table :deep(td) {
    padding-left: 6px !important;
    padding-right: 6px !important;
  }

  .runtime-template-release-manager__list-column {
    width: 100%;
  }

  .runtime-template-release-manager__template-picker {
    display: block;
    padding: 0 20px 16px;
  }

  .runtime-template-release-manager__desktop-table {
    display: none;
  }

  .runtime-template-release-manager__responsive-list {
    display: grid;
    gap: 10px;
    padding: 0 20px 20px;
  }

  .runtime-template-release-manager__responsive-item {
    display: grid;
    gap: 10px;
    padding: 14px;
    border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity));
    border-radius: var(--sm-radius, 8px);
    background: rgba(var(--v-theme-on-surface), 0.025);
  }

  .runtime-template-release-manager__responsive-item-main {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    min-width: 0;
    padding: 0;
    border: 0;
    background: transparent;
    color: rgb(var(--v-theme-primary));
    cursor: pointer;
    font: inherit;
    text-align: left;
  }

  .runtime-template-release-manager__responsive-item-name {
    min-width: 0;
    overflow-wrap: anywhere;
    font-weight: 650;
  }

  .runtime-template-release-manager__responsive-item-version {
    flex: 0 0 auto;
    color: rgb(var(--v-theme-on-surface-variant));
    font-size: 13px;
  }

  .runtime-template-release-manager__responsive-item-meta {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    min-width: 0;
  }

  .runtime-template-release-manager__responsive-item-meta > span {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .runtime-template-release-manager__responsive-item > .v-btn {
    justify-self: start;
  }

  .runtime-template-release-manager__registration-content {
    flex-direction: column;
  }

  .runtime-template-release-manager__registration-content > .v-btn {
    margin-top: 0;
  }
}

@media (max-width: 959px) {
  .runtime-template-release-manager__header {
    align-items: flex-start;
  }

}

@media (max-width: 600px) {

  .runtime-template-release-manager__header {
    display: grid;
    gap: 14px;
    margin-bottom: 18px;
  }

  .runtime-template-release-manager__header-actions {
    justify-content: flex-end;
  }

  .runtime-template-release-manager__title {
    font-size: 22px;
  }


  .runtime-template-release-manager__fact:first-child {
    grid-column: 1 / -1;
  }


  .runtime-template-release-manager__drawer-header {
    padding-right: 12px;
    padding-left: 12px;
  }


  .runtime-template-release-manager__editor-actions {
    justify-content: stretch;
  }

  .runtime-template-release-manager__editor-actions .v-btn {
    flex: 1 1 100%;
  }

  .runtime-template-release-manager__history-table-wrap {
    display: none;
  }

  .runtime-template-release-manager__history-mobile {
    display: block;
  }
}

@media (prefers-reduced-motion: reduce) {
  .runtime-template-release-manager__row {
    transition: none;
  }
}
</style>
