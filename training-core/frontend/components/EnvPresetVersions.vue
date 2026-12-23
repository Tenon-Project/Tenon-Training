<template>
  <section
    class="env-preset-versions"
    :aria-label="t('training_core.envPresetVersions.aria.label', '环境预设版本详情')"
  >
    <div v-if="!preset" class="env-preset-versions__placeholder text-center text-medium-emphasis">
      <v-icon icon="mdi-package-variant-closed" size="32" />
      <p>{{ t('training_core.envPresetVersions.placeholder.selectPreset', '从列表中选择一个环境预设以查看版本详情') }}</p>
    </div>

    <template v-else>
      <header v-if="!hidePresetTitle" class="env-preset-versions__header">
        <div>
          <div class="env-preset-versions__title-row">
            <v-icon :icon="preset.archived ? 'mdi-archive-outline' : 'mdi-package-variant'" />
            <h3>{{ preset.name || emptyText }}</h3>
            <v-chip size="small" :color="presetStatusColor" variant="tonal" data-test="env-preset-status-chip">
              {{ presetStatusLabel }}
            </v-chip>
          </div>
        </div>
        <v-btn
          v-if="canWrite"
          size="small"
          variant="tonal"
          prepend-icon="mdi-plus"
          :disabled="busy"
          data-test="env-preset-new-version"
          @click="publishVersion"
        >
          {{ t('training_core.envPresetVersions.actions.publishVersion', '发布新版本') }}
        </v-btn>
      </header>

      <v-alert v-if="referencedJobCount > 0" type="warning" variant="tonal" density="compact" class="mb-4" data-test="env-preset-referenced-warning">
        {{ t('training_core.envPresetVersions.referencedWarning', '已被 {count} 个训练任务引用。版本不可编辑，如需修改请创建并发布新版本。', { count: referencedJobCount }) }}
      </v-alert>
      <v-alert v-else type="info" variant="tonal" density="compact" class="mb-4">
        {{ t('training_core.envPresetVersions.immutableHint', '环境预设版本不可编辑。若要调整配置，请发布新版本；被训练任务引用的版本无法删除。') }}
      </v-alert>
      <v-alert v-if="versionUnavailable" type="warning" variant="tonal" class="mb-4">{{ t('training_core.envPresetVersions.errors.linkUnavailable') }}</v-alert>
      <v-btn v-if="linkSelection && (linkedPage > 1 || versionUnavailable)" variant="text" :disabled="loading" @click="versionNavigation?.latest()">{{ t('training_core.envPresetVersions.actions.latest') }}</v-btn>

      <div v-if="loading && !versions.length" class="env-preset-versions__loading" aria-live="polite">
        <v-progress-circular indeterminate color="primary" size="24" />
        <span>{{ t('training_core.envPresetVersions.loading', '加载版本...') }}</span>
      </div>

      <div v-else-if="loadError && !versions.length" class="env-preset-versions__placeholder env-preset-versions__error" role="alert">
        <v-icon icon="mdi-cloud-alert-outline" size="32" />
        <p>{{ t('training_core.envPresetVersions.errors.load', '版本加载失败，请重试。') }}</p>
        <v-btn variant="outlined" prepend-icon="mdi-refresh" @click="load()">
          {{ t('training_core.envPresetVersions.actions.retry', '重试') }}
        </v-btn>
      </div>

      <div v-else-if="versions.length === 0" class="env-preset-versions__placeholder">
        <v-icon icon="mdi-package-variant-closed" size="32" />
        <p>{{ t('training_core.envPresetVersions.empty', '此预设还没有版本') }}</p>
        <v-btn v-if="hidePresetTitle && canWrite" color="primary" variant="tonal" prepend-icon="mdi-plus" :disabled="busy" @click="publishVersion">
          {{ t('training_core.envPresetVersions.actions.publishVersion', '发布新版本') }}
        </v-btn>
      </div>

      <div v-else class="env-preset-versions__content">
        <nav class="env-preset-versions__version-nav" :aria-label="t('training_core.envPresetVersions.aria.versionList', '版本列表')">
          <p class="text-subtitle-2 mb-2">{{ t('training_core.envPresetVersions.sections.versions', '版本') }}</p>
          <v-btn
            v-for="version in versions"
            :key="version.id"
            block
            class="env-preset-versions__version-button"
            :variant="selectedVersionId === version.id ? 'tonal' : 'text'"
            :color="selectedVersionId === version.id ? 'primary' : undefined"
            :aria-pressed="selectedVersionId === version.id"
            @click="selectVersion(version)"
          >
            <span class="env-preset-versions__version-button-content">
              <strong>{{ versionLabel(version) }}</strong>
              <small>{{ formatTime(version.created_at) }}</small>
            </span>
          </v-btn>
          <v-alert v-if="loadError" type="error" variant="tonal" density="compact" class="mt-2">
            {{ t('training_core.envPresetVersions.errors.load', '版本加载失败，请重试。') }}
          </v-alert>
          <v-btn v-if="hasMore" block variant="text" :loading="loading" :disabled="loading" @click="load(true)">
            {{ t('training_core.envPresetVersions.actions.loadMore', '加载更多版本') }}
          </v-btn>
        </nav>

        <article v-if="selectedVersion" class="env-preset-versions__detail">
          <header class="env-preset-versions__detail-header">
            <div class="env-preset-versions__detail-top">
              <div class="d-flex align-center ga-2 flex-wrap env-preset-versions__detail-title">
                <h4>{{ versionLabel(selectedVersion) }}</h4>
                <v-chip size="small" :color="selectedVersion.kind === 'docker' ? 'primary' : 'amber-darken-2'" variant="tonal">
                  <v-icon start size="x-small">{{ selectedVersion.kind === 'docker' ? 'mdi-docker' : 'mdi-language-python' }}</v-icon>
                  {{ kindLabel(selectedVersion.kind) }}
                </v-chip>
                <v-chip
                  v-if="selectedVersion.kind === 'venv'"
                  size="small"
                  :color="wheelhouseColor(selectedVersion.wheelhouse?.status)"
                  variant="tonal"
                  data-test="env-preset-wheelhouse-chip"
                >
                  <v-icon start size="x-small">{{ wheelhouseIcon(selectedVersion.wheelhouse?.status) }}</v-icon>
                  {{ wheelhouseText(selectedVersion.wheelhouse?.status) }}
                </v-chip>
              </div>
              <EnvPresetVersionActions class="flex-shrink-0" :can-write="canWrite" :can-delete="canDelete"
                :can-build="selectedVersion.kind === 'venv'" :build-disabled="!canBuild(selectedVersion)" :busy="busy"
                :can-view-log="selectedVersion.kind === 'venv' && hasWheelhouse(selectedVersion)"
                @delete="onDelete(selectedVersion)" @copy="copySelectedVersion" @build="onBuildWheelhouse(selectedVersion)"
                @view-log="openBuildLog(selectedVersion)" />
            </div>
            <v-btn
              v-if="selectedVersion.kind === 'venv' && hasWheelhouse(selectedVersion)"
              size="small"
              variant="text"
              density="compact"
              class="env-preset-versions__build-log-btn"
              prepend-icon="mdi-console-line"
              data-test="env-preset-wheelhouse-log"
              @click="openBuildLog(selectedVersion)"
            >
              {{ t('training_core.envPresetVersions.actions.viewBuildLog', '构建日志') }}
            </v-btn>
          </header>

          <h5 class="env-preset-versions__basic-info-title">
            {{ t('training_core.envPresetVersions.sections.basicInfo', '基本信息') }}
          </h5>
          <dl class="env-preset-versions__facts">
            <template v-for="field in specFields" :key="field.key">
              <dt>{{ field.label }}</dt>
              <dd>{{ field.value }}</dd>
            </template>
            <dt>{{ t('training_core.envPresetVersions.fields.createdAt', '创建时间') }}</dt>
            <dd>{{ formatTime(selectedVersion.created_at) }}</dd>
          </dl>

          <div class="env-preset-versions__detail-grid">
            <section class="env-preset-versions__info-block">
              <h5>{{ t('training_core.envPresetVersions.sections.description', '版本说明') }}</h5>
              <p v-if="descriptionText" class="env-preset-versions__long-text">{{ descriptionText }}</p>
              <p v-else class="text-body-2 text-medium-emphasis mb-0">
                {{ t('training_core.envPresetVersions.emptyDescription', '暂无版本说明') }}
              </p>
            </section>

            <section class="env-preset-versions__info-block">
              <h5>{{ t('training_core.envPresetVersions.sections.environmentVariables', '环境变量') }}</h5>
              <div v-if="environmentVariableNames.length" class="env-preset-versions__chips">
                <v-chip v-for="name in environmentVariableNames" :key="name" size="small" variant="tonal">
                  {{ name }}
                </v-chip>
              </div>
              <p v-else class="text-body-2 text-medium-emphasis mb-0">
                {{ t('training_core.envPresetVersions.emptyEnvironmentVariables', '未声明环境变量名称') }}
              </p>
            </section>
          </div>

          <section
            v-if="selectedVersion.kind === 'docker' && (imageReference || imageDigest)"
            class="env-preset-versions__image-block"
          >
            <h5>{{ t('training_core.envPresetVersions.sections.imageInfo', '镜像信息') }}</h5>
            <div class="env-preset-versions__image-reference">
              <v-icon icon="mdi-docker" size="20" aria-hidden="true" />
              <span class="env-preset-versions__image-reference-text">
                {{ imageReference || emptyText }}
              </span>
              <v-btn
                v-if="imageReference"
                icon="mdi-content-copy"
                size="small"
                variant="text"
                :aria-label="t('training_core.envPresetVersions.actions.copyImageReference', '复制镜像引用')"
                :title="t('training_core.envPresetVersions.actions.copyImageReference', '复制镜像引用')"
                @click="copyImageReference"
              />
            </div>
            <p v-if="imageDigest" class="env-preset-versions__image-digest">
              {{ t('training_core.envPresetVersions.fields.imageDigest', '镜像 digest') }}：{{ imageDigest }}
            </p>
          </section>

          <div v-if="requirementsSummary" class="env-preset-versions__requirements">
            <p class="text-subtitle-2 mb-1">{{ t('training_core.envPresetVersions.fields.requirements', '依赖') }}</p>
            <p class="text-body-2 text-medium-emphasis mb-2">{{ requirementsSummary }}</p>
            <ul
              v-if="requirementLines.length"
              class="env-preset-versions__requirements-list"
              data-test="env-preset-requirements-list"
            >
              <li
                v-for="(line, index) in requirementLines"
                :key="`${index}-${line}`"
                class="env-preset-versions__requirement-line"
              >{{ line }}</li>
            </ul>
          </div>

          <footer v-if="canWrite" class="env-preset-versions__actions">
            <v-btn color="primary" variant="tonal" prepend-icon="mdi-plus" :disabled="busy" @click="publishVersion">
              {{ t('training_core.envPresetVersions.actions.publishVersion', '发布新版本') }}
            </v-btn>
          </footer>
        </article>
      </div>

      <WheelhouseBuildLogDialog
        v-if="buildLogOpen && selectedVersion && selectedVersion.wheelhouse?.id"
        v-model="buildLogOpen"
        :preset-id="props.preset?.id ?? ''"
        :version-id="selectedVersion.id"
        :build-id="selectedVersion.wheelhouse.id"
        :version-number="selectedVersion.version"
        @finished="onBuildLogFinished"
      />
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, toRef } from 'vue'
import { useRoute } from 'vue-router'
import { queryPage } from '../composables/useEnvPresetNavigation.ts'
import { useEnvPresetVersionNavigation } from '../composables/useEnvPresetVersionNavigation.ts'
import { useEnvPresetVersions } from '../composables/useEnvPresetVersions.ts'
import { useWheelhouseBuildLog } from '../composables/useWheelhouseBuildLog.ts'
import EnvPresetVersionActions from './EnvPresetVersionActions.vue'
import WheelhouseBuildLogDialog from './WheelhouseBuildLogDialog.vue'
import type { EnvPresetSummary, EnvPresetVersionItem } from '../types/envPresetVersions.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'

import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { formatFramework } from '../composables/useFormatting.ts'

interface DetailField {
  key: string
  label: string
  value: string
}

const props = withDefaults(defineProps<{
  preset: EnvPresetSummary | null
  projectId: string
  canWrite: boolean
  canDelete: boolean
  refreshKey: number
  referencedJobCount?: number
  hidePresetTitle?: boolean
  linkSelection?: boolean
}>(), {
  referencedJobCount: 0,
  hidePresetTitle: false,
  linkSelection: false,
})

const emit = defineEmits<{
  (event: 'newVersion', preset: EnvPresetSummary): void
  (event: 'copyVersion', payload: { preset: EnvPresetSummary; spec: Record<string, unknown> }): void
  (event: 'changed'): void
}>()

const { showSuccess, showError } = useTrainingApi()
const { t } = useTrainingI18n()

const emptyText = '-'
const buildLogOpen = ref(false)
const versionRoute = props.linkSelection ? useRoute() : null
const linkedPage = computed(() => queryPage(versionRoute?.query.versionPage))
const strictSelection = computed(() => Boolean(props.linkSelection && versionRoute?.query.versionId !== undefined))
const { versions, selectedVersionId, selectedVersion, loading, loadError, busy, hasMore, page, load, onDelete, onBuildWheelhouse, canBuild, readGeneration } = useEnvPresetVersions({
  projectId: toRef(props, 'projectId'), presetId: computed(() => props.preset?.id ?? ''),
  refreshKey: toRef(props, 'refreshKey'), canWrite: toRef(props, 'canWrite'), canDelete: toRef(props, 'canDelete'),
  changed: () => emit('changed'),
  initialPage: linkedPage, strictSelection,
  // 构建提交后立刻打开日志弹窗，用户能马上看到实时输出。
  onBuildSubmitted: row => { selectedVersionId.value = row.id; buildLogOpen.value = true },
})
const versionNavigation = props.linkSelection ? useEnvPresetVersionNavigation({ items: versions, selectedId: selectedVersionId, loading, failed: loadError,
  projectId: toRef(props, 'projectId'), presetId: computed(() => props.preset?.id ?? ''), page }) : null
const versionUnavailable = versionNavigation?.unavailable ?? ref(false)

const presetStatusLabel = computed(() => {
  const status = props.preset?.status
  if (status === 'building') return t('training_core.envPresetList.status.building', '构建中')
  if (status === 'failed') return t('training_core.envPresetList.status.failed', '构建失败')
  if (status === 'not_built') return t('training_core.envPresetList.status.notBuilt', '未构建')
  if (status === 'archived' || props.preset?.archived) return t('training_core.envPresetList.status.archived', '已归档')
  return t('training_core.envPresetList.status.available', '可用')
})

const presetStatusColor = computed(() => {
  const status = props.preset?.status
  if (status === 'building') return 'info'
  if (status === 'failed') return 'error'
  if (status === 'not_built' || status === 'archived' || props.preset?.archived) return 'grey'
  return 'success'
})
function selectVersion(row: EnvPresetVersionItem): void {
  if (versionNavigation) void versionNavigation.select(row)
  else selectedVersionId.value = row.id
}

const specFields = computed<DetailField[]>(() => {
  const version = selectedVersion.value
  if (!version) return []
  const spec = asSpecRecord(version.spec_json)
  const fields: DetailField[] = [
    {
      key: 'framework',
      label: t('training_core.envPresetVersions.fields.framework', '训练框架'),
      value: formatFramework(readSpecString(spec, 'framework'), t),
    },
  ]
  if (version.kind === 'docker') {
    fields.push(
      {
        key: 'imageSource',
        label: t('training_core.envPresetVersions.fields.imageSource', '镜像来源'),
        value: imageSourceLabel(readSpecString(spec, 'image_source_type')),
      },
      {
        key: 'runtime',
        label: t('training_core.envPresetVersions.fields.runtime', '运行时'),
        value: readSpecString(spec, 'runtime') || emptyText,
      },
    )
    return fields
  }
  fields.push(
    {
      key: 'python',
      label: t('training_core.envPresetVersions.fields.pythonVersion', 'Python 版本'),
      value: readSpecString(spec, 'python_version') || emptyText,
    },
    {
      key: 'platform',
      label: t('training_core.envPresetVersions.fields.platform', '目标平台'),
      value: readSpecString(spec, 'platform') || emptyText,
    },
    {
      key: 'architecture',
      label: t('training_core.envPresetVersions.fields.architecture', '目标架构'),
      value: readSpecString(spec, 'architecture') || emptyText,
    },
    {
      key: 'cuda',
      label: t('training_core.envPresetVersions.fields.cudaVersion', 'CUDA 版本'),
      value: readSpecString(spec, 'cuda_version') || emptyText,
    },
  )
  return fields
})

const descriptionText = computed(() => readSpecString(
  asSpecRecord(selectedVersion.value?.spec_json), 'description',
))

const environmentVariableNames = computed(() => readSpecStringList(
  asSpecRecord(selectedVersion.value?.spec_json), 'environment_variable_names',
))

const imageReference = computed(() => {
  const spec = asSpecRecord(selectedVersion.value?.spec_json)
  return readSpecString(spec, 'docker_image') || readSpecString(spec, 'image')
})

const imageDigest = computed(() => {
  const spec = asSpecRecord(selectedVersion.value?.spec_json)
  return readSpecString(spec, 'image_digest') || readSpecString(spec, 'docker_image_digest')
})

const requirementLines = computed(() => {
  const text = readSpecString(asSpecRecord(selectedVersion.value?.spec_json), 'requirements_text')
  if (!text) return []
  return text.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
})

const requirementsSummary = computed(() => {
  if (!requirementLines.value.length) return ''
  return t('training_core.envPresetVersions.requirementsSummary', '已配置 {count} 条 requirements.txt 依赖', { count: requirementLines.value.length })
})

function publishVersion(): void {
  if (!props.canWrite || !props.preset || busy.value) return
  emit('newVersion', props.preset)
}

/** 该版本是否已有构建记录（决定「构建日志」入口是否可用）。 */
function hasWheelhouse(version: EnvPresetVersionItem): boolean {
  return Boolean(version.wheelhouse && version.wheelhouse.status)
}

function openBuildLog(version: EnvPresetVersionItem): void {
  if (!hasWheelhouse(version)) return
  if (selectedVersionId.value !== version.id) selectedVersionId.value = version.id
  buildLogOpen.value = true
}

/** 构建结束：回读版本列表，让状态 chip 与轮询状态同步刷新。 */
function onBuildLogFinished(_status: string): void {
  void load()
}

// 常驻终态监听：弹窗关闭后构建仍可能完成，此时也必须收到推送并刷新
// 状态 chip，否则用户会一直看到「构建中」。
const activeBuildId = computed(() => {
  const status = selectedVersion.value?.wheelhouse?.status
  const id = selectedVersion.value?.wheelhouse?.id
  return id && (status === 'pending' || status === 'building') ? id : ''
})
useWheelhouseBuildLog({
  buildId: activeBuildId,
  enabled: computed(() => Boolean(activeBuildId.value)),
  loadSnapshot: false,
  ticketPath: () => ({
    presetId: props.preset?.id ?? '',
    versionId: selectedVersion.value?.id ?? '',
  }),
  onFinished: () => { void load() },
})

function copySelectedVersion(): void {
  if (!props.canWrite || !props.preset || !selectedVersion.value || busy.value) return
  const spec = asSpecRecord(selectedVersion.value.spec_json)
  emit('copyVersion', {
    preset: props.preset,
    spec: {
      ...spec,
      environment_variable_names: readSpecStringList(spec, 'environment_variable_names'),
    },
  })
}

async function copyImageReference(): Promise<void> {
  if (!imageReference.value) return
  const generation = readGeneration()
  const reference = imageReference.value
  try {
    if (typeof navigator === 'undefined' || !navigator.clipboard) throw new Error('Clipboard unavailable')
    await navigator.clipboard.writeText(reference)
    if (generation === readGeneration()) showSuccess(t('training_core.envPresetVersions.messages.imageReferenceCopied', '镜像引用已复制'))
  } catch {
    if (generation === readGeneration()) showError(t('training_core.envPresetVersions.messages.imageReferenceCopyFailed', '复制镜像引用失败，请重试'))
  }
}

function versionLabel(version: EnvPresetVersionItem): string {
  return t('training_core.envPresetVersions.versionLabel', 'v{version}', { version: version.version })
}

function kindLabel(kind: string): string {
  if (kind === 'docker') return t('training_core.envPresetVersions.kinds.docker', 'Docker')
  if (kind === 'venv') return t('training_core.envPresetVersions.kinds.venv', 'Python venv')
  return kind ? t('training_core.envPresetVersions.kinds.unknown', '未知运行环境') : emptyText
}

function imageSourceLabel(source: string): string {
  if (source === 'manual') return t('training_core.envPresetVersions.imageSources.manual', '手动上传')
  if (source === 'public_pull') return t('training_core.envPresetVersions.imageSources.publicPull', '公网拉取')
  if (source === 'docker_push') return t('training_core.envPresetVersions.imageSources.dockerPush', 'Docker Push')
  if (source === 'docker_build') return t('training_core.envPresetVersions.imageSources.dockerBuild', 'Docker Build')
  return emptyText
}

function wheelhouseText(status: string | null | undefined): string {
  if (status === 'ready') return t('training_core.envPresetVersions.wheelhouse.ready', '已缓存')
  if (status === 'building') return t('training_core.envPresetVersions.wheelhouse.building', '构建中')
  if (status === 'pending') return t('training_core.envPresetVersions.wheelhouse.pending', '等待中')
  if (status === 'failed') return t('training_core.envPresetVersions.wheelhouse.failed', '失败')
  return t('training_core.envPresetVersions.wheelhouse.notBuilt', '未构建')
}

function wheelhouseColor(status: string | null | undefined): string {
  if (status === 'ready') return 'success'
  if (status === 'building' || status === 'pending') return 'info'
  if (status === 'failed') return 'error'
  return 'grey'
}

function wheelhouseIcon(status: string | null | undefined): string {
  if (status === 'ready') return 'mdi-check-circle'
  if (status === 'failed') return 'mdi-alert-circle'
  if (status === 'building' || status === 'pending') return 'mdi-progress-clock'
  return 'mdi-package-variant'
}

function asSpecRecord(value: Record<string, unknown> | null | undefined): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
}

function readSpecString(spec: Record<string, unknown>, key: string): string {
  const value = spec[key]
  return typeof value === 'string' ? value.trim() : ''
}

function readSpecStringList(spec: Record<string, unknown>, key: string): string[] {
  const value = spec[key]
  if (!Array.isArray(value)) return []
  return value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    .map((item) => item.trim())
}

function formatTime(value: string | null | undefined): string {
  if (!value) return emptyText
  const date = new Date(value)
  return Number.isNaN(date.getTime())
    ? value
    : date.toLocaleString(undefined, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

</script>

<style scoped>
.env-preset-versions {
  container: env-versions / inline-size;
  min-height: 100%;
}

.env-preset-versions__header,
.env-preset-versions__detail-header,
.env-preset-versions__actions,
.env-preset-versions__title-row,
.env-preset-versions__loading {
  display: flex;
  align-items: center;
}

.env-preset-versions__header,
.env-preset-versions__detail-header,
.env-preset-versions__actions {
  justify-content: space-between;
  gap: 12px;
}

.env-preset-versions__detail-header {
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

.env-preset-versions__detail-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
}

.env-preset-versions__detail-title {
  min-width: 0;
}

.env-preset-versions__build-log-btn {
  padding-inline: 4px;
}

.env-preset-versions__header {
  margin-bottom: 16px;
}

.env-preset-versions__title-row {
  flex-wrap: wrap;
  gap: 8px;
}

.env-preset-versions__title-row h3,
.env-preset-versions__detail-header h4 {
  margin: 0;
}

.env-preset-versions__placeholder,
.env-preset-versions__loading {
  min-height: 180px;
  justify-content: center;
  flex-direction: column;
  gap: 10px;
  padding: 24px;
  border: 1px dashed rgba(var(--v-border-color), 0.24);
  border-radius: var(--sm-radius, 8px);
  text-align: center;
}

.env-preset-versions__placeholder p {
  max-width: 280px;
  margin: 0;
}

.env-preset-versions__error {
  border-color: rgba(var(--v-theme-error), 0.38);
  color: rgb(var(--v-theme-error));
}

.env-preset-versions__content {
  display: grid;
  grid-template-columns: minmax(116px, 0.36fr) minmax(0, 1fr);
  gap: 16px;
}

.env-preset-versions__version-nav {
  display: flex;
  flex-direction: column;
  align-self: start;
  gap: 4px;
  padding-right: 12px;
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
}

.env-preset-versions__version-button {
  min-height: 54px;
  justify-content: flex-start;
  text-align: left;
}

.env-preset-versions__version-button-content {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-width: 0;
}

.env-preset-versions__version-button-content small {
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
}

.env-preset-versions__detail {
  min-width: 0;
}

.env-preset-versions__facts {
  display: grid;
  grid-template-columns: minmax(112px, 0.42fr) minmax(0, 1fr);
  row-gap: 12px;
  column-gap: 16px;
  margin: 20px 0;
}

.env-preset-versions__basic-info-title {
  margin: 20px 0 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.95rem;
  font-weight: 700;
}

.env-preset-versions__facts dt {
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
}

.env-preset-versions__facts dd {
  min-width: 0;
  margin: 0;
  overflow-wrap: anywhere;
}

.env-preset-versions__detail-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin-top: 16px;
}

.env-preset-versions__info-block {
  min-width: 0;
  padding: 14px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 8px;
  background: rgb(var(--v-theme-surface-variant));
}

.env-preset-versions__info-block h5 {
  margin: 0 0 8px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.875rem;
  font-weight: 700;
}

.env-preset-versions__image-block {
  min-width: 0;
  margin-top: 16px;
}

.env-preset-versions__image-block h5 {
  margin: 0 0 8px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.875rem;
  font-weight: 700;
}

.env-preset-versions__image-reference {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 8px 10px;
  border-radius: 8px;
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-surface-variant), 0.68);
}

.env-preset-versions__image-reference-text {
  min-width: 0;
  flex: 1;
  overflow-wrap: anywhere;
  font-family: 'JetBrains Mono', 'Menlo', monospace;
  font-size: 0.8rem;
}

.env-preset-versions__image-digest {
  margin: 8px 0 0;
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-family: 'JetBrains Mono', 'Menlo', monospace;
  font-size: 0.75rem;
  overflow-wrap: anywhere;
}

.env-preset-versions__long-text {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  line-height: 1.55;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.env-preset-versions__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.env-preset-versions__requirements {
  margin-top: 20px;
  padding-top: 16px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
}

.env-preset-versions__requirements-list {
  display: grid;
  gap: 2px;
  margin: 0;
  padding: 8px 10px;
  list-style: none;
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.68);
}

.env-preset-versions__requirement-line {
  padding: 2px 0;
  color: rgb(var(--v-theme-on-surface));
  font-family: 'JetBrains Mono', 'Menlo', monospace;
  font-size: 0.78rem;
  line-height: 1.5;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.env-preset-versions__actions {
  flex-wrap: wrap;
  justify-content: flex-start;
  margin-top: 20px;
}

@container env-versions (max-width: 600px) {
  .env-preset-versions__header {
    align-items: flex-start;
    flex-direction: column;
  }

  .env-preset-versions__content {
    display: block;
  }

  .env-preset-versions__version-nav {
    display: flex;
    overflow-x: auto;
    flex-direction: row;
    flex-wrap: wrap;
    padding: 0 0 12px;
    margin-bottom: 16px;
    border-right: 0;
    border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  }

  .env-preset-versions__version-nav > p {
    flex: 0 0 100%;
    margin: 0 0 4px;
  }

  .env-preset-versions__version-button {
    flex: 0 0 auto;
    min-width: 92px;
    min-height: 48px;
  }

  .env-preset-versions__facts {
    grid-template-columns: minmax(96px, 0.4fr) minmax(0, 1fr);
    row-gap: 10px;
  }

  .env-preset-versions__detail-grid {
    margin-top: 20px;
  }

  .env-preset-versions__info-block {
    padding: 0;
    border: 0;
    background: transparent;
  }

  .env-preset-versions__image-block {
    margin-top: 20px;
  }

  .env-preset-versions__detail-grid {
    grid-template-columns: 1fr;
  }

  .env-preset-versions__facts dd {
    margin-bottom: 0;
  }

  .env-preset-versions__actions {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .env-preset-versions__actions :deep(.v-btn) {
    width: 100%;
    min-width: 0;
  }

  .env-preset-versions__actions :deep(.v-btn:last-child) {
    grid-column: 1 / -1;
  }
}

</style>
