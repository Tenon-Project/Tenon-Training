<template>
  <v-dialog
    :model-value="modelValue"
    max-width="700"
    persistent
    scrollable
    @update:model-value="handleDialogModelUpdate"
  >
    <v-card class="env-preset-dialog">
      <v-card-title class="env-preset-dialog__header">
        <span class="env-preset-dialog__header-icon" aria-hidden="true">
          <v-icon icon="mdi-package-variant" size="18" />
        </span>
        <div class="env-preset-dialog__title">
          <PluginExpandableTitle :title="dialogTitle" :collapsible="mode !== 'create'" :reset-key="String(modelValue)"
            :expand-label="t('training_core.sheet.expandTitle', '展开完整标题')" :collapse-label="t('training_core.sheet.collapseTitle', '收起标题')" />
        </div>
        <v-btn
          icon="mdi-close"
          variant="text"
          size="small"
          class="env-preset-dialog__close"
          :disabled="saving"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="env-preset-close"
          @click="cancel"
        />
      </v-card-title>

      <v-divider />

      <v-card-text class="env-preset-dialog__body">
        <!-- 1. 基本配置 -->
        <section class="env-preset-dialog__section" :aria-label="t('training_core.envPresetEdit.sections.basic', '基本配置')">
          <div class="env-preset-dialog__fields" :class="{ 'env-preset-dialog__fields--single': mode !== 'create' }">
            <div v-if="mode === 'create'" class="env-preset-dialog__field">
              <label for="env-preset-name">{{ t('training_core.envPresetEdit.fields.name', '预设名称') }} <span aria-hidden="true">*</span></label>
              <v-text-field
                id="env-preset-name"
                v-model="form.name"
                density="compact"
                variant="outlined"
                :placeholder="t('training_core.envPresetEdit.placeholders.name', '例如 pytorch-cuda12')"
                hide-details="auto"
                :disabled="saving"
                :error-messages="nameErrorMessages"
                data-test="env-preset-name"
                @update:model-value="onNameInput"
              />
            </div>
            <div v-else class="env-preset-dialog__field">
              <label>{{ t('training_core.envPresetEdit.fields.preset', '环境预设') }}</label>
              <div class="env-preset-dialog__readonly" data-test="env-preset-name-readonly">
                {{ preset?.name || t('training_core.envPresetEdit.currentPreset', '当前环境预设') }}
              </div>
            </div>

            <div class="env-preset-dialog__field">
              <label>{{ t('training_core.envPresetEdit.fields.kind', '运行环境类型') }}</label>
              <v-btn-toggle
                v-if="availableRunnerKinds.length"
                v-model="form.kind"
                mandatory
                color="primary"
                variant="outlined"
                density="compact"
                rounded="lg"
                divided
                class="env-preset-dialog__kind-toggle"
                :disabled="saving"
              >
                <v-btn v-if="availableRunnerKinds.includes('docker')" value="docker" size="small" :disabled="saving"><v-icon start size="16">mdi-docker</v-icon>{{ t('training_core.envPresetEdit.kinds.docker', 'Docker 容器') }}</v-btn>
                <v-btn v-if="availableRunnerKinds.includes('venv')" value="venv" size="small" :disabled="saving"><v-icon start size="16">mdi-language-python</v-icon>{{ t('training_core.envPresetEdit.kinds.venv', 'Python venv') }}</v-btn>
              </v-btn-toggle>
              <div v-else class="env-preset-dialog__readonly" role="status" data-test="env-preset-runner-state">
                {{ loadingRunnerKinds ? t('training_core.envPresetEdit.runnerLoading', '正在读取运行环境…') : runnerKindsLoadError ? t('training_core.envPresetEdit.runnerLoadFailed', '无法读取运行环境，请重新打开对话框重试') : t('training_core.envPresetEdit.noRunners', '暂无可用运行环境，请先启用运行器插件') }}
              </div>
            </div>
          </div>

          <div class="env-preset-dialog__fields">
            <div class="env-preset-dialog__field">
              <label for="env-preset-framework">{{ t('training_core.envPresetEdit.fields.framework', '训练框架') }}</label>
              <v-select
                id="env-preset-framework"
                v-model="form.metadata.framework"
                :items="frameworkOptions"
                item-title="title"
                item-value="value"
                :placeholder="t('training_core.envPresetEdit.placeholders.framework', '选择训练框架（可选）')"
                density="compact"
                variant="outlined"
                :clearable="Boolean(form.metadata.framework)"
                hide-details="auto"
                :disabled="saving"
                data-test="env-preset-framework"
              />
            </div>
            <div v-if="form.kind === 'docker'" class="env-preset-dialog__field">
              <label for="env-preset-docker-runtime">{{ t('training_core.envPresetEdit.fields.runtime', '运行时') }}</label>
              <v-text-field
                id="env-preset-docker-runtime"
                v-model="form.docker.runtime"
                density="compact"
                variant="outlined"
                :placeholder="t('training_core.envPresetEdit.placeholders.runtime', '例如 nvidia（可选）')"
                hide-details="auto"
                :disabled="saving"
                data-test="env-preset-docker-runtime"
              />
            </div>
            <div v-else-if="form.kind === 'venv'" class="env-preset-dialog__field">
              <div class="env-preset-dialog__label-row">
                <label for="env-preset-python-version">{{ t('training_core.envPresetEdit.fields.pythonVersion', 'Python 版本') }} <span aria-hidden="true">*</span></label>
                <div class="env-preset-dialog__quick-chips">
                  <v-chip
                    v-for="ver in pythonVersionPresets"
                    :key="ver"
                    size="x-small"
                    :variant="form.venv.python_version === ver ? 'tonal' : 'outlined'"
                    :color="form.venv.python_version === ver ? 'primary' : undefined"
                    :disabled="saving"
                    @click="selectPythonVersion(ver)"
                  >{{ ver }}</v-chip>
                </div>
              </div>
              <v-text-field
                id="env-preset-python-version"
                v-model="form.venv.python_version"
                density="compact"
                variant="outlined"
                :placeholder="t('training_core.envPresetEdit.placeholders.pythonVersion', '例如 3.11')"
                hide-details="auto"
                :disabled="saving"
                :error-messages="pythonVersionErrorMessages"
                data-test="env-preset-python-version"
                @update:model-value="pythonVersionTouched = true"
              />
            </div>
          </div>
        </section>

        <!-- 2. 核心运行环境配置 -->
        <section v-if="form.kind === 'docker'" class="env-preset-dialog__section env-preset-dialog__surface-block" :aria-label="t('training_core.envPresetEdit.sections.dockerAria', 'Docker 配置')">
          <div class="env-preset-dialog__section-heading">
            <h3>{{ t('training_core.envPresetEdit.sections.containerImage', '容器镜像') }}</h3>
            <div class="env-preset-dialog__image-actions">
              <v-btn
                icon="mdi-refresh"
                variant="text"
                size="small"
                :loading="loadingContainerImages"
                :disabled="saving"
                :aria-label="t('training_core.envPresetEdit.actions.refreshImages', '刷新镜像')"
                data-test="env-preset-refresh-images"
                @click="loadContainerImages"
              />
              <v-btn
                prepend-icon="mdi-hammer-wrench"
                variant="tonal"
                color="primary"
                size="small"
                rounded="lg"
                :disabled="saving"
                data-test="env-preset-build-image"
                @click="openContainerImageBuild"
              >
                {{ t('training_core.envPresetEdit.actions.buildImage', '构建新镜像') }}
              </v-btn>
            </div>
          </div>

          <v-select
            v-model="selectedContainerImageId"
            :items="containerImageOptions"
            :label="t('training_core.envPresetEdit.fields.containerImageManager', '容器镜像管理')"
            density="compact"
            variant="outlined"
            item-title="title"
            item-value="value"
            :loading="loadingContainerImages"
            :disabled="saving"
            :error-messages="containerImageLoadError ? [t('training_core.envPresetEdit.errors.imagesLoad', '镜像目录加载失败，请重试。')] : []"
            :clearable="Boolean(selectedContainerImageId)"
            hide-details="auto"
            data-test="env-preset-container-image-select"
            @update:model-value="onContainerImageSelection"
          />

          <v-alert
            v-if="containerImageLoadError"
            type="error"
            variant="tonal"
            density="compact"
            data-test="env-preset-images-error"
          >
            {{ t('training_core.envPresetEdit.errors.imagesLoad', '镜像目录加载失败，请重试。') }}
            <template #append>
              <v-btn size="small" variant="text" :disabled="loadingContainerImages" @click="loadContainerImages">
                {{ t('training_core.envPresetEdit.actions.retryImages', '重试') }}
              </v-btn>
            </template>
          </v-alert>
          <div v-else-if="!loadingContainerImages && containerImages.length === 0" class="env-preset-dialog__empty-catalog">
            <v-icon icon="mdi-image-off-outline" size="18" />
            <span>{{ t('training_core.envPresetEdit.empty.images', '暂无可用的已发布镜像，请先在容器镜像管理中完成发布。') }}</span>
          </div>

          <div v-if="showDockerImageReferenceField" class="env-preset-dialog__field">
            <label for="env-preset-docker-image">{{ t('training_core.envPresetEdit.fields.dockerImage', 'Docker 镜像引用') }} <span aria-hidden="true">*</span></label>
            <v-text-field
              id="env-preset-docker-image"
              :model-value="form.docker.image"
              density="compact"
              variant="outlined"
              readonly
              class="env-preset-dialog__mono-field"
              :placeholder="t('training_core.envPresetEdit.placeholders.dockerImage', '选择镜像后自动填充')"
              hide-details="auto"
              :disabled="saving"
              :error-messages="dockerImageErrorMessages"
              data-test="env-preset-docker-image"
            />
          </div>
        </section>

        <section v-else-if="form.kind === 'venv'" class="env-preset-dialog__section env-preset-dialog__surface-block" :aria-label="t('training_core.envPresetEdit.sections.venvAria', 'Python venv 配置')">
          <div class="env-preset-dialog__field">
            <label for="env-preset-architecture">{{ t('training_core.envPresetEdit.fields.architecture', '目标架构') }} <span aria-hidden="true">*</span></label>
            <v-text-field
              id="env-preset-architecture"
              v-model="form.venv.architecture"
              required
              :error-messages="!validArchitecture && (submitAttempted || form.venv.architecture.length > 0) ? [t('training_core.envPresetEdit.fields.architectureRequired', '请填写目标节点架构')] : []"
              density="compact"
              variant="outlined"
              :placeholder="t('training_core.envPresetEdit.placeholders.architecture', '例如 x86_64')"
              hide-details="auto"
              :disabled="saving"
              data-test="env-preset-architecture"
            />
          </div>
          <div class="env-preset-dialog__field">
            <div class="env-preset-dialog__label-row">
              <label for="env-preset-requirements">{{ t('training_core.envPresetEdit.fields.requirements', 'requirements.txt') }} <span aria-hidden="true">*</span></label>
              <div class="env-preset-dialog__quick-chips">
                <v-chip
                  v-for="tpl in requirementTemplates"
                  :key="tpl.key"
                  size="x-small"
                  variant="tonal"
                  prepend-icon="mdi-plus"
                  :disabled="saving"
                  @click="applyRequirementTemplate(tpl.lines)"
                >{{ tpl.label }}</v-chip>
              </div>
            </div>
            <v-file-input
              v-model="requirementsFile"
              :label="t('training_core.envPresetEdit.fields.uploadRequirements', '上传 requirements.txt')"
              density="compact"
              variant="outlined"
              accept=".txt,text/plain"
              prepend-icon=""
              prepend-inner-icon="mdi-file-upload-outline"
              clearable
              show-size
              hide-details="auto"
              :disabled="saving"
              data-test="env-preset-requirements-file"
              @update:model-value="onRequirementsFileChange"
            />
            <PluginCodeEditor
              id="env-preset-requirements"
              v-model="form.venv.requirements_text"
              language="requirements"
              :height="180"
              :read-only="saving"
              :error-messages="requirementsErrorMessages"
              data-test="env-preset-requirements"
              @update:model-value="requirementsTouched = true"
            />
          </div>
        </section>

        <!-- 3. 高级与可选配置（默认折叠，减少首次填写视觉噪音） -->
        <section class="env-preset-dialog__advanced" :aria-label="t('training_core.envPresetEdit.sections.metadataAria', '版本元数据')">
          <button
            type="button"
            class="env-preset-dialog__advanced-toggle"
            :aria-expanded="advancedOpen"
            data-test="env-preset-advanced-toggle"
            @click="advancedOpen = !advancedOpen"
          >
            <span class="env-preset-dialog__advanced-title">
              <v-icon :icon="advancedOpen ? 'mdi-chevron-down' : 'mdi-chevron-right'" size="18" aria-hidden="true" />
              <span>{{ t('training_core.envPresetEdit.sections.advanced', '高级与可选配置') }}</span>
            </span>
            <span class="env-preset-dialog__advanced-right">
              <span v-if="configuredOptionalCount > 0" class="env-preset-dialog__advanced-badge">
                {{ t('training_core.envPresetEdit.sections.optionalSummary', '已填写 {count} 项', { count: configuredOptionalCount }) }}
              </span>
              <span v-else class="env-preset-dialog__advanced-hint">
                {{ t('training_core.envPresetEdit.sections.optionalHint', '环境变量、说明与平台选项') }}
              </span>
            </span>
          </button>

          <div v-show="advancedOpen" class="env-preset-dialog__advanced-body">
            <template v-if="form.kind === 'venv'">
              <div class="env-preset-dialog__fields env-preset-dialog__fields--triple">
                <div class="env-preset-dialog__field">
                  <label for="env-preset-platform">{{ t('training_core.envPresetEdit.fields.platform', '目标平台') }}</label>
                  <v-text-field
                    id="env-preset-platform"
                    v-model="form.venv.platform"
                    density="compact"
                    variant="outlined"
                    :placeholder="t('training_core.envPresetEdit.placeholders.platform', '例如 linux')"
                    hide-details="auto"
                    :disabled="saving"
                    data-test="env-preset-platform"
                  />
                </div>
                <div class="env-preset-dialog__field">
                  <label for="env-preset-cuda-version">{{ t('training_core.envPresetEdit.fields.cudaVersion', 'CUDA 版本') }}</label>
                  <v-text-field
                    id="env-preset-cuda-version"
                    v-model="form.venv.cuda_version"
                    density="compact"
                    variant="outlined"
                    :placeholder="t('training_core.envPresetEdit.placeholders.cudaVersion', '例如 12.4')"
                    hide-details="auto"
                    :disabled="saving"
                    data-test="env-preset-cuda-version"
                  />
                </div>
              </div>

              <div class="env-preset-dialog__isolation">
                <label>{{ t('training_core.envPresetEdit.fields.securityIsolation', '安全隔离') }}</label>
                <v-text-field
                  v-model="form.venv.isolation.env_allowlist"
                  data-test="env-preset-env-allowlist"
                  :label="t('training_core.envPresetEdit.fields.envAllowlist', '允许传入的环境变量名（逗号分隔）')"
                  :error-messages="allowlistErrors"
                  density="compact"
                  variant="outlined"
                  hide-details="auto"
                  :disabled="saving"
                />
                <v-checkbox
                  v-model="form.venv.isolation.allow_insecure_fallback"
                  density="compact"
                  hide-details="auto"
                  :disabled="saving"
                  :label="t('training_core.envPresetEdit.fields.allowInsecureFallback', '缺少 systemd-run 时允许 setpriv 回退')"
                  data-test="env-preset-allow-insecure-fallback"
                />
                <p class="env-preset-dialog__helper">
                  {{ t('training_core.envPresetEdit.hints.insecureFallback', '默认关闭。启用后只允许项目管理员或所有者保存，且节点无法提供 cgroup 级 CPU / 内存 / PID / 磁盘隔离；仅 Linux 节点支持 setpriv 回退，macOS 节点不生效。') }}
                </p>
                <v-checkbox
                  v-model="form.venv.venv_persistent_home"
                  density="compact"
                  hide-details="auto"
                  :disabled="saving"
                  :label="t('training_core.envPresetEdit.fields.venvPersistentHome', '为任务创建隔离持久家目录（需节点支持系统用户隔离）')"
                  data-test="env-preset-venv-persistent-home"
                />
                <p class="env-preset-dialog__helper">
                  {{ t('training_core.envPresetEdit.hints.venvPersistentHome', '默认开启。关闭后将跳过用户级持久家目录账户（panel-user-*）并改用任务临时目录；单任务级隔离账户（sm-work-*）仍需具备 root 权限的 Linux 节点。') }}
                </p>
              </div>
            </template>

            <div class="env-preset-dialog__field">
              <div class="env-preset-dialog__label-row">
                <label for="env-preset-environment-variable-names">{{ t('training_core.envPresetEdit.fields.environmentVariableNames', '环境变量名称') }}</label>
              </div>
              <div v-if="projectSecretNames.length > 0 || commonEnvVarPresets.length > 0" class="env-preset-dialog__ref-bar">
                <template v-if="projectSecretNames.length > 0">
                  <span class="env-preset-dialog__ref-label">{{ t('training_core.envPresetEdit.references.projectSecrets', '引用项目 Secret') }}</span>
                  <div class="env-preset-dialog__quick-chips">
                    <v-chip
                      v-for="secretName in projectSecretNames"
                      :key="`secret-${secretName}`"
                      size="x-small"
                      prepend-icon="mdi-key-variant"
                      :color="hasEnvironmentVariableName(secretName) ? 'primary' : undefined"
                      :variant="hasEnvironmentVariableName(secretName) ? 'tonal' : 'outlined'"
                      :disabled="saving"
                      @click="toggleEnvironmentVariableName(secretName)"
                    >{{ secretName }}</v-chip>
                  </div>
                </template>
                <span class="env-preset-dialog__ref-label">{{ t('training_core.envPresetEdit.references.commonEnvVars', '常用环境变量') }}</span>
                <div class="env-preset-dialog__quick-chips">
                  <v-chip
                    v-for="envName in commonEnvVarPresets"
                    :key="`env-${envName}`"
                    size="x-small"
                    :color="hasEnvironmentVariableName(envName) ? 'primary' : undefined"
                    :variant="hasEnvironmentVariableName(envName) ? 'tonal' : 'outlined'"
                    :disabled="saving"
                    @click="toggleEnvironmentVariableName(envName)"
                  >{{ envName }}</v-chip>
                </div>
              </div>
              <v-textarea
                id="env-preset-environment-variable-names"
                v-model="form.metadata.environment_variable_names"
                density="compact"
                variant="outlined"
                rows="2"
                auto-grow
                :placeholder="t('training_core.envPresetEdit.placeholders.environmentVariableNames', '每行填写一个名称，例如 HF_HOME')"
                :hint="t('training_core.envPresetEdit.hints.environmentVariableNames', '仅登记名称，不填写密钥值。')"
                persistent-hint
                :disabled="saving"
                :error-messages="environmentVariableNamesErrorMessages"
                data-test="env-preset-environment-variable-names"
              />
            </div>

            <div class="env-preset-dialog__field">
              <label for="env-preset-description">{{ t('training_core.envPresetEdit.fields.description', '版本说明') }}</label>
              <v-textarea
                id="env-preset-description"
                v-model="form.metadata.description"
                density="compact"
                variant="outlined"
                rows="2"
                auto-grow
                :placeholder="t('training_core.envPresetEdit.placeholders.description', '说明适用任务、主要依赖或运行注意事项')"
                hide-details="auto"
                :disabled="saving"
                data-test="env-preset-description"
              />
            </div>
          </div>
        </section>
      </v-card-text>

      <v-divider />

      <v-card-actions class="env-preset-dialog__actions">
        <v-btn
          variant="text"
          size="small"
          rounded="lg"
          :disabled="saving"
          data-test="env-preset-cancel"
          @click="cancel"
        >
          {{ t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          :loading="saving"
          :disabled="!canSave || saving"
          data-test="env-preset-save"
          @click="save"
        >
          {{ t('training_core.envPresetEdit.actions.save', '保存预设') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { PluginCodeEditor, PluginExpandableTitle } from '@tenon/plugin-ui'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

type EnvPresetKind = 'docker' | 'venv'

interface EnvPresetSummary {
  id: string | number
  name?: string | null
  kind?: EnvPresetKind | string | null
}

interface ContainerImageItem {
  id: string | number
  name?: string | null
  push_reference?: string | null
  repository?: string | null
  tag?: string | null
  architecture?: string | null
  digest?: string | null
  source_type?: string | null
}

interface ContainerImageOption {
  title: string
  value: string
}

interface ListResponse<TItem> {
  list?: TItem[]
}

interface DockerEnvPresetSpec {
  docker_image: string
  image_digest?: string
  runtime?: string
  framework?: string
  description?: string
  image_source_type?: string
  image_name?: string
  image_tag?: string
  environment_variable_names?: string[]
}

interface VenvEnvPresetSpec {
  python_version: string
  requirements_text?: string
  platform?: string
  architecture?: string
  cuda_version?: string
  venv_persistent_home?: boolean
  framework?: string
  description?: string
  environment_variable_names?: string[]
  isolation?: {
    env_allowlist?: string[]
    allow_insecure_fallback?: true
  }
}

type EnvPresetSpecJson = DockerEnvPresetSpec | VenvEnvPresetSpec

interface EnvPresetForm {
  name: string
  kind: EnvPresetKind | null
  metadata: {
    framework: string
    description: string
    environment_variable_names: string
  }
  docker: {
    image: string
    image_digest: string
    runtime: string
    image_source_type: string
    image_name: string
    image_tag: string
  }
  venv: {
    python_version: string
    requirements_text: string
    platform: string
    architecture: string
    cuda_version: string
    venv_persistent_home: boolean
    isolation: {
      env_allowlist: string
      allow_insecure_fallback: boolean
    }
  }
}

interface SelectOption {
  title: string
  value: string
}

interface EnvPresetSaveResponse {
  id?: string | number
  version_id?: string | number
  state?: string
}

const props = defineProps<{
  modelValue: boolean
  mode: 'create' | 'new-version'
  preset: EnvPresetSummary | null
  initialSpec?: Record<string, unknown> | null
  projectId: string
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', v: boolean): void
  (e: 'saved', payload: EnvPresetSaveResponse | null): void
  (e: 'openContainerImageBuild'): void
}>()

const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const form = ref<EnvPresetForm>({
  name: '',
  kind: null,
  metadata: { framework: '', description: '', environment_variable_names: '' },
  docker: {
    image: '', image_digest: '', runtime: '', image_source_type: '', image_name: '', image_tag: '',
  },
  venv: {
    python_version: '3.11',
    requirements_text: '',
    platform: 'linux',
    architecture: '',
    cuda_version: '',
    venv_persistent_home: true,
    isolation: {
      env_allowlist: '',
      allow_insecure_fallback: false,
    },
  },
})
const validArchitecture = computed(() => !['', 'any'].includes(form.value.venv.architecture.trim().toLowerCase()))
const allowlistErrors = computed(() => {
  const names = form.value.venv.isolation.env_allowlist
  return invalidEnvironmentVariableNames(names).length || normalizedEnvironmentVariableNames(names).length > 64 || normalizedEnvironmentVariableNames(names).some(name => name.length > 128)
    ? [t('training_core.envPresetEdit.fields.invalidAllowlist', '最多填写 64 个有效变量名，每个不超过 128 个字符')]
    : []
})
const saving = ref(false)
const availableRunnerKinds = ref<EnvPresetKind[]>([])
const loadingRunnerKinds = ref(false)
const runnerKindsLoadError = ref(false)
let runnerKindsRequest = 0
const loadingContainerImages = ref(false)
const selectedContainerImageId = ref<string | null>(null)
const requirementsFile = ref<File | File[] | null>(null)
const containerImages = ref<ContainerImageItem[]>([])
const projectSecretNames = ref<string[]>([])
const containerImageLoadError = ref(false)
const nameTouched = ref(false)
const nameManuallyEdited = ref(false)
const containerImageTouched = ref(false)
const pythonVersionTouched = ref(false)
const requirementsTouched = ref(false)
const submitAttempted = ref(false)
const advancedOpen = ref(false)

const pythonVersionPresets = ['3.10', '3.11', '3.12'] as const
const commonEnvVarPresets = ['HF_HOME', 'HF_ENDPOINT', 'CUDA_VISIBLE_DEVICES', 'NCCL_DEBUG', 'PYTORCH_CUDA_ALLOC_CONF'] as const
const requirementTemplates = computed(() => [
  { key: 'pytorch', label: 'PyTorch', lines: ['torch>=2.2.0', 'torchvision', 'numpy'] },
  { key: 'transformers', label: 'Transformers', lines: ['transformers>=4.40.0', 'datasets', 'accelerate'] },
])

const showDockerImageReferenceField = computed(() =>
  containerImages.value.length > 0
  || Boolean(form.value.docker.image?.trim())
  || dockerImageErrorMessages.value.length > 0
)

const configuredOptionalCount = computed(() => {
  let count = 0
  if (form.value.metadata.description.trim()) count += 1
  if (form.value.metadata.environment_variable_names.trim()) count += 1
  if (form.value.kind === 'venv') {
    if (form.value.venv.isolation.env_allowlist.trim()) count += 1
    if (form.value.venv.cuda_version.trim()) count += 1
    if (form.value.venv.platform.trim() && form.value.venv.platform.trim() !== 'linux') count += 1
    if (form.value.venv.isolation.allow_insecure_fallback) count += 1
    if (form.value.venv.venv_persistent_home === false) count += 1
  }
  return count
})

const frameworkOptions = computed<SelectOption[]>(() => [
  { value: 'pytorch', title: t('training_core.envPresetEdit.frameworks.pytorch', 'PyTorch') },
  { value: 'tensorflow', title: t('training_core.envPresetEdit.frameworks.tensorflow', 'TensorFlow') },
  { value: 'jax', title: t('training_core.envPresetEdit.frameworks.jax', 'JAX') },
  { value: 'mindspore', title: t('training_core.envPresetEdit.frameworks.mindspore', 'MindSpore') },
  { value: 'other', title: t('training_core.envPresetEdit.frameworks.other', '其他') },
])

const dialogTitle = computed(() =>
  props.mode === 'create'
    ? t('training_core.envPresetEdit.title.create', '新建环境预设')
    : t('training_core.envPresetEdit.title.newVersion', '新版本 - {name}', { name: props.preset?.name || t('training_core.envPresetEdit.currentPreset', '当前环境预设') })
)
const dialogSubtitle = computed(() =>
  props.mode === 'create'
    ? t('training_core.envPresetEdit.subtitle.create', '配置训练运行环境和默认依赖')
    : t('training_core.envPresetEdit.subtitle.newVersion', '为当前环境预设追加新的运行环境版本')
)

const containerImageOptions = computed<ContainerImageOption[]>(() => containerImages.value.map((image: ContainerImageItem) => ({
  title: `${image.push_reference || `${image.repository || ''}:${image.tag || ''}`} · ${image.architecture || t('training_core.envPresetEdit.unknownArchitecture', '未知架构')}`,
  value: String(image.id),
})))

const selectedContainerImage = computed(() => containerImages.value.find(
  (image) => String(image.id) === String(selectedContainerImageId.value || ''),
) || null)

const canSave = computed(() => {
  if (loadingRunnerKinds.value || !form.value.kind || !availableRunnerKinds.value.includes(form.value.kind)) return false
  if (props.mode === 'create' && !form.value.name?.trim()) return false
  if (form.value.kind === 'docker' && (!selectedContainerImage.value || !form.value.docker.image?.trim())) return false
  if (form.value.kind === 'venv') {
    if (!validArchitecture.value || allowlistErrors.value.length) return false
    if (!form.value.venv.python_version?.trim()) return false
    if (!form.value.venv.requirements_text?.trim()) return false
  }
  if (invalidEnvironmentVariableNames(form.value.metadata.environment_variable_names).length > 0) return false
  return true
})

const nameErrorMessages = computed(() =>
  props.mode === 'create' && (nameTouched.value || submitAttempted.value) && !form.value.name?.trim()
    ? [t('training_core.envPresetEdit.validation.nameRequired', '名称必填')]
    : []
)
const dockerImageErrorMessages = computed(() =>
  form.value.kind === 'docker' && (containerImageTouched.value || submitAttempted.value)
    && (!selectedContainerImage.value || !form.value.docker.image?.trim())
    ? [t('training_core.envPresetEdit.validation.imageRequired', '请选择已发布镜像')]
    : []
)

const environmentVariableNamesErrorMessages = computed(() => {
  const invalid = invalidEnvironmentVariableNames(form.value.metadata.environment_variable_names)
  return invalid.length > 0 && (submitAttempted.value || form.value.metadata.environment_variable_names.length > 0)
    ? [t('training_core.envPresetEdit.validation.environmentVariableNamesInvalid', '环境变量名称只能包含字母、数字和下划线，且不能以数字开头')]
    : []
})
const pythonVersionErrorMessages = computed(() =>
  form.value.kind === 'venv' && (pythonVersionTouched.value || submitAttempted.value) && !form.value.venv.python_version?.trim()
    ? [t('training_core.envPresetEdit.validation.pythonVersionRequired', 'Python 版本必填')]
    : []
)
const requirementsErrorMessages = computed(() =>
  form.value.kind === 'venv' && (requirementsTouched.value || submitAttempted.value) && !form.value.venv.requirements_text?.trim()
    ? [t('training_core.envPresetEdit.validation.requirementsRequired', 'requirements.txt 必填')]
    : []
)

watch(() => props.modelValue, (show) => {
  if (show) {
    availableRunnerKinds.value = []
    runnerKindsLoadError.value = false
    form.value = createInitialForm(null, asSpecRecord(props.initialSpec))
    selectedContainerImageId.value = null
    requirementsFile.value = null
    containerImageLoadError.value = false
    nameTouched.value = false
    nameManuallyEdited.value = false
    containerImageTouched.value = false
    pythonVersionTouched.value = false
    requirementsTouched.value = false
    submitAttempted.value = false
    advancedOpen.value = configuredOptionalCount.value > 0
    containerImages.value = []
    void loadRunnerKinds()
    void loadProjectSecrets()
  } else {
    runnerKindsRequest += 1
    loadingRunnerKinds.value = false
    availableRunnerKinds.value = []
  }
}, { immediate: true })

async function loadRunnerKinds(): Promise<void> {
  const request = ++runnerKindsRequest
  loadingRunnerKinds.value = true
  try {
    const resp = await apiCall<{ available_runner_kinds?: unknown }>(c =>
      c.get<{ available_runner_kinds?: unknown }>(
        trainingEndpoints.projects.envPresets(props.projectId, { page: 1, pageSize: 1 }),
      ), { silent: true },
    )
    if (request !== runnerKindsRequest || !props.modelValue) return
    if (!Array.isArray(resp?.available_runner_kinds)) {
      runnerKindsLoadError.value = true
      return
    }
    availableRunnerKinds.value = (['docker', 'venv'] as const).filter(kind =>
      (resp.available_runner_kinds as unknown[]).includes(kind),
    )
    const previous = props.preset?.kind
    if (props.mode === 'new-version' && (previous === 'docker' || previous === 'venv')) {
      form.value.kind = availableRunnerKinds.value.includes(previous) ? previous : null
    } else {
      form.value.kind = availableRunnerKinds.value[0] || null
    }
  } catch {
    if (request === runnerKindsRequest) runnerKindsLoadError.value = true
  } finally {
    if (request === runnerKindsRequest) loadingRunnerKinds.value = false
  }
}


function onNameInput(value: string): void {
  nameTouched.value = true
  nameManuallyEdited.value = Boolean(String(value || '').trim())
}

function selectPythonVersion(version: string): void {
  form.value.venv.python_version = version
  pythonVersionTouched.value = true
}

function applyRequirementTemplate(lines: string[]): void {
  const existing = form.value.venv.requirements_text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
  const existingPkgs = new Set(existing.map((line) => line.split(/[=<>!~\s]/)[0]?.toLowerCase() || ''))
  const toAdd = lines.filter((line) => {
    const pkg = line.split(/[=<>!~\s]/)[0]?.toLowerCase() || ''
    return pkg && !existingPkgs.has(pkg)
  })
  if (toAdd.length === 0) return
  form.value.venv.requirements_text = [...existing, ...toAdd].join('\n')
  requirementsTouched.value = true
}

function hasEnvironmentVariableName(name: string): boolean {
  return normalizedEnvironmentVariableNames(form.value.metadata.environment_variable_names).includes(name)
}

function toggleEnvironmentVariableName(name: string): void {
  const current = normalizedEnvironmentVariableNames(form.value.metadata.environment_variable_names)
  const next = current.includes(name)
    ? current.filter((item) => item !== name)
    : [...current, name]
  form.value.metadata.environment_variable_names = next.join('\n')
}

async function loadProjectSecrets(): Promise<void> {
  if (!props.projectId) {
    projectSecretNames.value = []
    return
  }
  try {
    const resp = await apiCall<ListResponse<{ name?: unknown; host_secret_ref?: unknown }>>(
      c => c.get<ListResponse<{ name?: unknown; host_secret_ref?: unknown }>>(
        trainingEndpoints.projects.secrets(props.projectId),
      ),
      { silent: true },
    )
    const list = Array.isArray(resp?.list) ? resp.list : []
    projectSecretNames.value = list
      .filter((item) => typeof item?.host_secret_ref === 'string' && typeof item?.name === 'string')
      .map((item) => String(item.name).trim())
      .filter((name) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(name))
  } catch {
    projectSecretNames.value = []
  }
}

watch(environmentVariableNamesErrorMessages, (errors) => {
  if (errors.length > 0) advancedOpen.value = true
})

watch(() => form.value.kind, (kind) => {
  if (props.modelValue && kind === 'docker' && containerImages.value.length === 0) {
    void loadContainerImages()
  }
})

/** 同步对话框开关状态，保存中禁止关闭。 */
function handleDialogModelUpdate(value: boolean): void {
  if (!value && saving.value) return
  emit('update:modelValue', value)
}

/** 取消编辑环境预设。 */
function cancel(): void {
  if (saving.value) return
  emit('update:modelValue', false)
}

/** 打开宿主容器镜像构建入口。 */
function openContainerImageBuild(): void {
  emit('update:modelValue', false)
  emit('openContainerImageBuild')
}

function createInitialForm(kind: EnvPresetKind | null, spec: Record<string, unknown>): EnvPresetForm {
  const isolation = spec.isolation
  const isolationRecord = isolation && typeof isolation === 'object' && !Array.isArray(isolation)
    ? isolation as Record<string, unknown>
    : {}
  return {
    name: '',
    kind,
    metadata: {
      framework: readSpecString(spec, 'framework'),
      description: readSpecString(spec, 'description'),
      environment_variable_names: readSpecStringList(spec, 'environment_variable_names').join('\n'),
    },
    docker: {
      image: readSpecString(spec, 'docker_image') || readSpecString(spec, 'image'),
      image_digest: readSpecString(spec, 'image_digest') || readSpecString(spec, 'docker_image_digest'),
      runtime: readSpecString(spec, 'runtime'),
      image_source_type: readSpecString(spec, 'image_source_type'),
      image_name: readSpecString(spec, 'image_name'),
      image_tag: readSpecString(spec, 'image_tag'),
    },
    venv: {
      python_version: readSpecString(spec, 'python_version') || '3.11',
      requirements_text: readSpecString(spec, 'requirements_text'),
      platform: readSpecString(spec, 'platform') || 'linux',
      architecture: readSpecString(spec, 'architecture'),
      cuda_version: readSpecString(spec, 'cuda_version'),
      venv_persistent_home: spec?.venv_persistent_home !== false,
      isolation: {
        env_allowlist: Array.isArray(isolationRecord.env_allowlist) ? isolationRecord.env_allowlist.join(', ') : '',
        allow_insecure_fallback: isolationRecord.allow_insecure_fallback === true,
      },
    },
  }
}

/** 根据当前表单构造后端 EnvPreset spec_json。 */
function buildSpecJson(): EnvPresetSpecJson {
  const metadata = metadataSpecFields()
  if (form.value.kind === 'docker') {
    const image = form.value.docker.image.trim()
    const spec: DockerEnvPresetSpec = { docker_image: image }
    Object.assign(spec, metadata)
    const imageDigest = normalizeImageDigest(image, form.value.docker.image_digest)
    if (imageDigest) spec.image_digest = imageDigest
    if (form.value.docker.runtime) spec.runtime = form.value.docker.runtime.trim()
    if (form.value.docker.image_source_type) spec.image_source_type = form.value.docker.image_source_type
    if (form.value.docker.image_name) spec.image_name = form.value.docker.image_name
    if (form.value.docker.image_tag) spec.image_tag = form.value.docker.image_tag
    return spec
  }
  const spec: VenvEnvPresetSpec = { python_version: form.value.venv.python_version.trim() }
  Object.assign(spec, metadata)
  if (form.value.venv.requirements_text) spec.requirements_text = form.value.venv.requirements_text.trim()
  if (form.value.venv.platform) spec.platform = form.value.venv.platform.trim()
  if (form.value.venv.architecture) spec.architecture = form.value.venv.architecture.trim()
  if (form.value.venv.cuda_version) spec.cuda_version = form.value.venv.cuda_version.trim()
  if (form.value.venv.venv_persistent_home === false) spec.venv_persistent_home = false
  const isolation = form.value.venv.isolation
  const names = normalizedEnvironmentVariableNames(isolation.env_allowlist)
  if (names.length || isolation.allow_insecure_fallback) {
    spec.isolation = {
      ...(names.length ? { env_allowlist: names } : {}),
      ...(isolation.allow_insecure_fallback ? { allow_insecure_fallback: true as const } : {}),
    }
  }
  return spec
}

function metadataSpecFields(): Pick<EnvPresetSpecJson, 'framework' | 'description' | 'environment_variable_names'> {
  const fields: Pick<EnvPresetSpecJson, 'framework' | 'description' | 'environment_variable_names'> = {}
  const framework = form.value.metadata.framework.trim()
  const description = form.value.metadata.description.trim()
  const names = normalizedEnvironmentVariableNames(form.value.metadata.environment_variable_names)
  if (framework) fields.framework = framework
  if (description) fields.description = description
  if (names.length > 0) fields.environment_variable_names = names
  return fields
}

/** 读取上传的 requirements.txt 内容并写入表单。 */
async function onRequirementsFileChange(value: File | File[] | null): Promise<void> {
  const file = Array.isArray(value) ? value[0] : value
  if (!file) return
  form.value.venv.requirements_text = await file.text()
}

/** 加载已发布的容器镜像注册表条目。 */
async function loadContainerImages(): Promise<void> {
  loadingContainerImages.value = true
  containerImageLoadError.value = false
  try {
    const resp = await apiCall<ListResponse<ContainerImageItem>>(
      c => c.get<ListResponse<ContainerImageItem>>(
        trainingEndpoints.envPresets.containerImages(props.projectId, { limit: 100 }),
      ),
      { silent: true },
    )
    containerImages.value = extractImageList(resp)
    restoreSelectedContainerImage()
  } catch {
    containerImages.value = []
    selectedContainerImageId.value = null
    containerImageLoadError.value = true
  } finally {
    loadingContainerImages.value = false
  }
}

/** 从列表响应中提取容器镜像数组。 */
function extractImageList(resp: ListResponse<ContainerImageItem> | null): ContainerImageItem[] {
  return Array.isArray(resp?.list) ? resp.list : []
}

/** 应用已发布容器镜像目录中的只读字段。 */
function applySelectedContainerImage(imageId: string | null): void {
  selectedContainerImageId.value = imageId
  if (!imageId) {
    form.value.docker.image = ''
    form.value.docker.image_digest = ''
    form.value.docker.image_source_type = ''
    form.value.docker.image_name = ''
    form.value.docker.image_tag = ''
    return
  }
  const image = containerImages.value.find((item: ContainerImageItem) => String(item.id) === String(imageId))
  if (!image) return
  const imageRef = image.push_reference || [image.repository, image.tag].filter(Boolean).join(':')
  if (!imageRef) return
  form.value.docker.image = imageRef
  form.value.docker.image_digest = image.digest
    ? normalizeImageDigest(imageRef, String(image.digest))
    : ''
  form.value.docker.image_source_type = image.source_type || ''
  form.value.docker.image_name = image.name || ''
  form.value.docker.image_tag = image.tag || ''
}

function detectFrameworkFromImage(image: ContainerImageItem): string {
  const haystack = `${image.name || ''} ${image.repository || ''} ${image.tag || ''} ${image.push_reference || ''}`.toLowerCase()
  if (haystack.includes('pytorch') || haystack.includes('torch')) return 'pytorch'
  if (haystack.includes('tensorflow') || /\btf[-_0-9]/.test(haystack)) return 'tensorflow'
  if (haystack.includes('jax')) return 'jax'
  if (haystack.includes('mindspore')) return 'mindspore'
  return ''
}

function suggestNameFromImage(image: ContainerImageItem): string {
  const base = (image.name || image.repository?.split('/').pop() || '').trim()
  const tag = (image.tag || '').trim()
  if (!base) return ''
  return tag && !base.includes(tag) ? `${base}-${tag}` : base
}

function onContainerImageSelection(imageId: string | null): void {
  containerImageTouched.value = true
  applySelectedContainerImage(imageId)
  if (!imageId) return
  const image = containerImages.value.find((item: ContainerImageItem) => String(item.id) === String(imageId))
  if (!image) return
  if (props.mode === 'create' && !nameTouched.value && !form.value.name.trim()) {
    const suggested = suggestNameFromImage(image)
    if (suggested) form.value.name = suggested
  }
  if (!form.value.metadata.framework) {
    const detected = detectFrameworkFromImage(image)
    if (detected) form.value.metadata.framework = detected
  }
  if (!form.value.docker.runtime) {
    const refText = `${image.push_reference || ''} ${image.tag || ''} ${image.name || ''}`.toLowerCase()
    if (refText.includes('cuda') || refText.includes('nvidia') || refText.includes('gpu')) {
      form.value.docker.runtime = 'nvidia'
    }
  }
}

function restoreSelectedContainerImage(): void {
  if (form.value.kind !== 'docker' || !form.value.docker.image) return
  const target = form.value.docker.image
  const image = containerImages.value.find((item) => imageReference(item) === target)
  if (image) applySelectedContainerImage(String(image.id))
}

/** 标准化镜像 digest，支持裸 sha256 与完整 image@sha256 两种输入。 */
function normalizeImageDigest(image: string, digest: string): string {
  const value = digest.trim()
  if (!value) return ''
  if (value.includes('@sha256:')) return value
  if (/^sha256:[a-fA-F0-9]{64}$/.test(value)) return `${image}@${value.toLowerCase()}`
  if (/^[a-fA-F0-9]{64}$/.test(value)) return `${image}@sha256:${value.toLowerCase()}`
  return value
}

function imageReference(image: ContainerImageItem): string {
  return image.push_reference || [image.repository, image.tag].filter(Boolean).join(':')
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

function normalizedEnvironmentVariableNames(value: string): string[] {
  return [...new Set(value.split(/\r?\n|,/).map((item) => item.trim()).filter(Boolean))]
}

function invalidEnvironmentVariableNames(value: string): string[] {
  return normalizedEnvironmentVariableNames(value).filter((item) => !/^[A-Za-z_][A-Za-z0-9_]*$/.test(item))
}

/** 保存环境预设或追加新版本。 */
async function save(): Promise<void> {
  if (!canSave.value || saving.value) {
    submitAttempted.value = true
    return
  }
  saving.value = true
  try {
    const spec_json = buildSpecJson()
    if (props.mode === 'create') {
      if (!props.projectId) return
      const resp = await apiCall<EnvPresetSaveResponse>(c => c.post<EnvPresetSaveResponse>(
        trainingEndpoints.envPresets.create(props.projectId),
        {
          name: form.value.name.trim(),
          kind: form.value.kind,
          spec_json,
        },
        { headers: { 'Idempotency-Key': `ui-env-preset-${props.projectId}-${crypto.randomUUID()}` } },
      ))
      emit('saved', resp)
    } else {
      const presetId = props.preset?.id
      if (!presetId) return
      const resp = await apiCall<EnvPresetSaveResponse>(c => c.post<EnvPresetSaveResponse>(
        trainingEndpoints.envPresets.createVersion(String(presetId)),
        {
          kind: form.value.kind,
          spec_json,
        },
        { headers: { 'Idempotency-Key': `ui-env-version-${presetId}-${crypto.randomUUID()}` } },
      ))
      emit('saved', resp)
    }
  } catch { /* handled */ }
  finally { saving.value = false }
}
</script>

<style scoped>
.env-preset-dialog {
  border-radius: var(--sm-radius, 8px);
}

.env-preset-dialog__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 10px 18px;
  overflow: visible;
  white-space: normal;
}

.env-preset-dialog__header-icon {
  display: inline-flex;
  flex: 0 0 28px;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
}

.env-preset-dialog__title {
  flex: 1 1 auto;
  min-width: 0;
}

.env-preset-dialog__close {
  flex: 0 0 auto;
  margin-inline-start: auto;
}

.env-preset-dialog__title h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  letter-spacing: 0;
}

.env-preset-dialog__title p {
  margin: 2px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  line-height: 1.35;
  overflow-wrap: anywhere;
  white-space: normal;
}

.env-preset-dialog__body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px 18px;
}

.env-preset-dialog__fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-items: start;
  gap: 14px;
}

.env-preset-dialog__fields--triple {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

.env-preset-dialog__fields--single {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
}

.env-preset-dialog__field {
  display: grid;
  grid-template-rows: auto auto;
  align-content: start;
  gap: 6px;
  min-width: 0;
}

.env-preset-dialog__field :deep(.v-input) {
  align-self: start;
}

.env-preset-dialog__label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.env-preset-dialog__quick-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.env-preset-dialog__ref-bar {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border-radius: 6px;
  background: rgba(var(--v-theme-surface-variant), 0.24);
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
}

.env-preset-dialog__ref-label {
  font-size: 11.5px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.env-preset-dialog__field label,
.env-preset-dialog__isolation > label {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
}

.env-preset-dialog__field label span {
  margin-left: 3px;
  color: rgb(var(--v-theme-error));
}

.env-preset-dialog__readonly {
  min-height: 40px;
  padding: 8px 12px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.4);
  color: rgb(var(--v-theme-on-surface));
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.env-preset-dialog__mono-field :deep(input) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
}

.env-preset-dialog__kind-toggle {
  width: 100%;
  border-radius: var(--sm-radius, 8px) !important;
}

.env-preset-dialog :deep(.v-btn-group > .v-btn) {
  border-radius: 0 !important;
}

.env-preset-dialog :deep(.v-btn-group--horizontal > .v-btn:first-child) {
  border-start-start-radius: inherit !important;
  border-end-start-radius: inherit !important;
}

.env-preset-dialog :deep(.v-btn-group--horizontal > .v-btn:last-child) {
  border-start-end-radius: inherit !important;
  border-end-end-radius: inherit !important;
}

.env-preset-dialog__kind-toggle :deep(.v-btn) {
  flex: 1 1 0;
  min-width: 0;
}

.env-preset-dialog__section {
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  gap: 12px;
}

.env-preset-dialog__surface-block {
  padding: 14px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
}

.env-preset-dialog__section-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.env-preset-dialog__section-heading h3 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13.5px;
  font-weight: 700;
  line-height: 1.35;
}

.env-preset-dialog__advanced {
  flex-shrink: 0;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 8px);
}

.env-preset-dialog__advanced-toggle {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  min-height: 42px;
  padding: 10px 14px;
  border: 0;
  border-radius: var(--sm-radius, 8px);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 28%, rgb(var(--v-theme-surface)));
  color: rgba(var(--v-theme-on-surface), 0.88);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
  cursor: pointer;
  text-align: left;
}

.env-preset-dialog__advanced-toggle:hover {
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 48%, rgb(var(--v-theme-surface)));
}

.env-preset-dialog__advanced-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.env-preset-dialog__advanced-right {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.env-preset-dialog__advanced-hint {
  font-size: 12px;
  font-weight: 400;
  color: rgba(var(--v-theme-on-surface), 0.54);
}

.env-preset-dialog__advanced-badge {
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
  font-size: 11.5px;
  font-weight: 600;
}

.env-preset-dialog__advanced-body {
  display: grid;
  gap: 14px;
  padding: 14px 16px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}

.env-preset-dialog__isolation {
  display: grid;
  gap: 4px;
  padding: 10px 12px;
  border-radius: 6px;
  background: rgba(var(--v-theme-warning), 0.06);
  border: 1px solid rgba(var(--v-theme-warning), 0.22);
}

.env-preset-dialog__helper {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.64);
  font-size: 12px;
  line-height: 1.45;
}

.env-preset-dialog__empty-catalog {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border: 1px dashed rgba(var(--v-border-color), 0.55);
  border-radius: 6px;
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: 12.5px;
  line-height: 1.45;
}

.env-preset-dialog__image-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.env-preset-dialog__actions {
  justify-content: flex-end;
  gap: 8px;
  padding: 12px 20px;
}

@media (max-width: 640px) {
  .env-preset-dialog__header {
    padding: 14px 16px;
  }

  .env-preset-dialog__body {
    gap: 14px;
    padding: 16px;
  }

  .env-preset-dialog__fields,
  .env-preset-dialog__fields--triple,
  .env-preset-dialog__fields--single {
    grid-template-columns: 1fr;
  }

  .env-preset-dialog__section-heading,
  .env-preset-dialog__image-actions {
    align-items: stretch;
    flex-direction: column;
  }

  .env-preset-dialog__image-actions :deep(.v-btn) {
    width: 100%;
  }

  .env-preset-dialog__actions {
    flex-direction: column-reverse;
    padding: 12px 16px;
  }

  .env-preset-dialog__actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
