<template>
  <v-dialog
    :model-value="modelValue"
    max-width="680"
    persistent
    scrollable
    @update:model-value="handleDialogModelUpdate"
  >
    <v-card class="dataset-upload">
      <v-card-title class="dataset-upload__header">
        <div class="dataset-upload__title-wrap">
          <span class="dataset-upload__header-icon" aria-hidden="true">
            <v-icon icon="mdi-database-plus-outline" size="18" />
          </span>
          <h2 class="dataset-upload__title">{{ dialogTitle }}</h2>
        </div>
        <v-btn
          icon="mdi-close"
          variant="text"
          size="small"
          class="dataset-upload__close"
          :disabled="isBusy"
          :aria-label="t('training_core.common.actions.close', '关闭')"
          data-test="dataset-upload-close"
          @click="cancel"
        />
      </v-card-title>

      <v-divider />

      <v-card-text class="dataset-upload__body">
        <p v-if="resume" class="text-body-2 mb-0">{{ t('training_core.datasetUpload.resumeSelection', '重新选择原文件或目录，已完成分块会自动跳过。') }}</p>
        <v-alert v-if="submissionError || availabilityError" type="error" variant="tonal" density="compact" data-test="dataset-upload-submit-error">
          {{ submissionError || availabilityError }}
          <v-btn v-if="availabilityError" variant="text" size="small" @click="scheduleAvailabilityCheck">{{ t('training_core.datasetUpload.validation.recheck', '重新检查') }}</v-btn>
        </v-alert>
        <div class="dataset-upload__fields" :class="{ 'dataset-upload__fields--single': mode !== 'create' }">
          <div v-if="mode === 'create'" class="dataset-upload__field">
            <label for="dataset-upload-name">{{ t('training_core.datasetUpload.fields.name', '数据集名称') }} <span aria-hidden="true">*</span></label>
            <v-text-field
              id="dataset-upload-name"
              v-model="form.name"
              density="compact"
              variant="outlined"
              :placeholder="t('training_core.datasetUpload.placeholders.name', '请输入数据集名称')"
              hide-details="auto"
              autofocus
              :disabled="isBusy || (uploadType === 'sftp' && !!ticket)"
              :loading="checkingAvailability"
              :error-messages="nameErrorMessages"
              data-test="dataset-upload-name"
              @blur="nameTouched = true"
              @update:model-value="nameTouched = true"
            />
          </div>
          <div v-else class="dataset-upload__field">
            <label>{{ t('training_core.datasetUpload.fields.dataset', '数据集') }}</label>
            <div class="dataset-upload__dataset-name" data-test="dataset-upload-dataset-name">
              {{ dataset?.name || t('training_core.datasetUpload.currentDataset', '当前数据集') }}
            </div>
          </div>

          <div class="dataset-upload__field">
            <label for="dataset-upload-version">{{ t('training_core.datasetUpload.fields.version', '版本号') }} <span aria-hidden="true">*</span></label>
            <v-text-field
              id="dataset-upload-version"
              v-model="form.version"
              :placeholder="t('training_core.datasetUpload.placeholders.version', '请输入版本号（如：v1.0.0）')"
              density="compact"
              variant="outlined"
              hide-details="auto"
              :disabled="isBusy || (uploadType === 'sftp' && !!ticket)"
              :loading="checkingAvailability"
              :error-messages="versionErrorMessages"
              data-test="dataset-upload-version"
              @blur="versionTouched = true"
              @update:model-value="versionTouched = true"
            />
          </div>
        </div>

        <section class="dataset-upload__section" :aria-label="t('training_core.datasetUpload.sections.uploadMethod', '上传方式')">
          <div class="dataset-upload__section-title">{{ t('training_core.datasetUpload.sections.uploadMethod', '上传方式') }}</div>
          <v-btn-toggle
            v-model="uploadType"
            mandatory
            color="primary"
            variant="outlined"
            density="compact"
            rounded="lg"
            divided
            class="dataset-upload__method-toggle"
            :disabled="isBusy"
          >
            <v-btn value="web" size="small" :disabled="isBusy"><v-icon start size="16">mdi-cloud-upload-outline</v-icon>{{ t('training_core.datasetUpload.methods.web', 'Web 直传') }}</v-btn>
            <v-btn value="sftp" size="small" :disabled="isBusy"><v-icon start size="16">mdi-server-network</v-icon>SFTP</v-btn>
            <v-btn value="git" size="small" :disabled="isBusy"><v-icon start size="16">mdi-git</v-icon>Git</v-btn>
          </v-btn-toggle>
        </section>

        <div v-if="uploadType === 'web'" class="dataset-upload__web">
          <div class="dataset-upload__web-tools">
            <span>{{ t('training_core.datasetUpload.fields.sourceType', '来源类型') }}</span>
            <v-btn-toggle
              v-model="webSourceMode"
              mandatory
              color="primary"
              variant="outlined"
              density="compact"
              rounded="lg"
              divided
              class="dataset-upload__source-toggle"
              :disabled="isBusy"
            >
              <v-btn value="file" size="small" :disabled="isBusy"><v-icon start size="15">mdi-file-outline</v-icon>{{ t('training_core.datasetUpload.source.file', '文件') }}</v-btn>
              <v-btn value="directory" size="small" :disabled="isBusy"><v-icon start size="15">mdi-folder-open-outline</v-icon>{{ t('training_core.datasetUpload.source.directory', '目录') }}</v-btn>
            </v-btn-toggle>
          </div>

          <input ref="fileInput" type="file" class="d-none" @change="onFileChosen" />
          <input ref="directoryInput" type="file" class="d-none" webkitdirectory multiple @change="onDirectoryChosen" />
          <div
            class="dataset-upload__dropzone"
            :class="{
              'dataset-upload__dropzone--active': dragOver,
              'dataset-upload__dropzone--disabled': isBusy,
            }"
            :aria-disabled="isBusy"
            @click="openPicker"
            @dragover.prevent="dragOver = true"
            @dragleave="dragOver = false"
            @drop.prevent="onDrop"
          >
            <v-icon :icon="webSourceMode === 'directory' ? 'mdi-folder-upload-outline' : 'mdi-cloud-upload-outline'" size="32" />
            <p class="text-body-2 mb-0">{{ selectedSummary }}</p>
            <p v-if="selectedTotalBytes > 0" class="text-caption text-medium-emphasis mb-0">
              {{ formatSize(selectedTotalBytes) }}
            </p>
          </div>

          <div v-if="selectedEntries.length" class="dataset-upload__selected">
            <div class="dataset-upload__selected-summary">
              <span>{{ t('training_core.datasetUpload.selectedCount', '已选择 {count} 个文件', { count: selectedEntries.length }) }}</span>
              <span>{{ formatSize(selectedTotalBytes) }}</span>
            </div>
            <div class="dataset-upload__file-list">
              <div v-for="entry in selectedEntries.slice(0, 8)" :key="entry.path" class="dataset-upload__file-row">
                <span>{{ entry.path }}</span>
                <span class="text-medium-emphasis">{{ formatSize(entry.file.size) }}</span>
              </div>
            </div>
          </div>

          <v-progress-linear
            v-if="uploadProgress > 0 || uploading"
            :model-value="uploadProgress"
            :indeterminate="uploading && uploadProgress === 0"
            color="primary"
            height="6"
            rounded
            class="mt-2"
          />
          <p v-if="uploadStatusText" class="text-caption text-medium-emphasis mt-1 mb-0">{{ uploadStatusText }}</p>
        </div>

        <div v-if="uploadType === 'sftp' && !ticket" class="dataset-upload__hint">
          <v-icon class="mt-1" icon="mdi-server-network" size="20" />
          <div class="flex-grow-1">
            <div class="text-body-2 font-weight-medium">{{ t('training_core.datasetUpload.sftp.title', 'SFTP 直传') }}</div>
            <p class="text-caption text-medium-emphasis mt-1 mb-2">
              {{ t('training_core.datasetUpload.sftp.intro', '生成临时账号后，用 FileZilla、WinSCP 或终端连接并上传数据集文件或目录。') }}
            </p>
            <v-progress-linear v-if="sftpChecking" indeterminate color="primary" height="3" rounded class="mb-2" />
            <v-alert
              v-else-if="sftpUnavailableText"
              type="warning"
              variant="tonal"
              density="compact"
              class="mb-0"
              data-test="dataset-sftp-unavailable"
            >
              <div class="d-flex align-center justify-space-between flex-wrap ga-2">
                <span>{{ sftpUnavailableText }}</span>
                <v-btn variant="text" size="small" @click="checkSftpStatus">
                  {{ t('training_core.datasetUpload.validation.recheck', '重新检查') }}
                </v-btn>
              </div>
            </v-alert>
          </div>
        </div>

        <div v-if="uploadType === 'git' && !ticket" class="dataset-upload__hint">
          <v-icon class="mt-1" :icon="uploadTypeIcon" size="20" />
          <div class="flex-grow-1">
            <div class="text-body-2 font-weight-medium">{{ uploadTypeTitle }}</div>
            <p class="text-caption text-medium-emphasis mt-1 mb-3">{{ uploadTypeHint }}</p>
            <v-text-field
              v-model="externalFileName"
              density="compact"
              variant="outlined"
              :label="t('training_core.datasetUpload.fields.externalFileName', '目标文件名')"
              :placeholder="externalFileNamePlaceholder"
              hide-details="auto"
              :disabled="isBusy"
              data-test="dataset-upload-external-file-name"
            />
          </div>
        </div>

        <div v-if="uploadType === 'sftp' && ticket" class="dataset-upload__credentials">
          <DatasetSftpCredentials
            :host="String(asRecord(ticket).host || '')"
            :port="Number(asRecord(ticket).port || 0)"
            :username="String(asRecord(ticket).username || '')"
            :password="String(asRecord(ticket).password || '')"
            :expires-in-seconds="Number(asRecord(ticket).expires_in_seconds || 0)"
            :refreshing="preparing"
            @refresh="refreshSftp"
          />
        </div>

        <div v-if="uploadType === 'git' && ticket" class="dataset-upload__credentials">
          <section v-if="ticketS3Fields.destination.length" class="dataset-upload__destination">
            <div class="dataset-upload__credentials-heading">
              <v-icon icon="mdi-cloud-upload-outline" size="18" aria-hidden="true" />
              <span>{{ t('training_core.datasetUpload.credentials.destinationTitle', '上传目标') }}</span>
            </div>
            <CredField
              v-for="field in ticketS3Fields.destination"
              :key="field.label"
              :label="field.label"
              :value="field.value"
              compact
            />
          </section>

          <details
            v-if="ticketS3Fields.access.length"
            class="dataset-upload__access"
            data-test="dataset-upload-access-details"
          >
            <summary>
              <span>{{ t('training_core.datasetUpload.credentials.accessTitle', '临时访问凭证') }}</span>
              <span class="dataset-upload__access-hint">{{ t('training_core.datasetUpload.credentials.accessHint', '仅在上传时使用') }}</span>
            </summary>
            <div class="dataset-upload__access-fields">
              <CredField
                v-for="field in ticketS3Fields.access"
                :key="field.label"
                :label="field.label"
                :value="field.value"
                :sensitive="field.sensitive"
                compact
              />
            </div>
          </details>

          <div v-if="ticketOtherFields.length" class="dataset-upload__other-fields">
            <CredField
              v-for="field in ticketOtherFields"
              :key="field.label"
              :label="field.label"
              :value="field.value"
              :sensitive="field.sensitive"
              compact
            />
          </div>
          <p class="dataset-upload__credential-hint">
            {{ t('training_core.datasetUpload.credentialNotice', '使用上方信息通过客户端上传文件，完成后返回此处确认。') }}
          </p>
        </div>

      </v-card-text>

      <v-divider />

      <v-card-actions class="dataset-upload__actions">
        <v-btn
          variant="outlined"
          size="small"
          rounded="lg"
          :disabled="isBusy"
          data-test="dataset-upload-cancel"
          @click="cancel"
        >
          {{ t('training_core.common.actions.cancel', '取消') }}
        </v-btn>
        <v-btn
          v-if="uploadType === 'web'"
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          :loading="preparing || uploading || committing"
          :disabled="!canUploadWeb"
          data-test="dataset-upload-web-submit"
          @click="onWebUpload"
        >{{ t('training_core.datasetUpload.actions.uploadAndSubmit', '上传并提交') }}</v-btn>
        <v-btn
          v-if="uploadType !== 'web' && !ticket"
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          :loading="preparing"
          :disabled="uploadType === 'sftp' ? !canPrepareSftp : !canPrepareExternal"
          data-test="dataset-upload-external-prepare"
          @click="prepareExternal"
        >{{ uploadType === 'sftp'
          ? t('training_core.datasetUpload.sftp.generate', '生成 SFTP 连接信息')
          : t('training_core.datasetUpload.actions.next', '下一步：获取上传凭证') }}</v-btn>
        <v-btn
          v-if="uploadType !== 'web' && ticket"
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          :loading="committing"
          :disabled="!canPrepare || (isBusy && !committing)"
          data-test="dataset-upload-external-commit"
          @click="commit"
        >{{ t('training_core.datasetUpload.actions.confirm', '确认上传完成') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { trainingApiErrorMessage, useTrainingApi } from '../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { formatSize } from '../composables/useFormatting.ts'
import CredField from './CredField.vue'
import DatasetSftpCredentials from './DatasetSftpCredentials.vue'
import { useTrainingPolling } from '../composables/useTrainingPolling.ts'
import { groupUploadFiles, runDatasetUploadPipeline } from '../composables/datasetUploadPipeline.ts'
import { DatasetHashWorkerPool } from '../composables/datasetHashWorkerPool.ts'

type UploadType = 'web' | 'sftp' | 'git'
type WebSourceMode = 'file' | 'directory'

interface UploadOperation {
  operation_id: string
  state: 'queued' | 'running' | 'completed' | 'failed'
  processed_files: number
  total_files: number
  result?: UploadTicket | null
  error_message?: string
}

interface UploadEntry {
  file: File
  path: string
  contentType: string
  sha256: string
  skipUpload: boolean
}

interface DirectoryFileSpec {
  path: string
  size_bytes: number
  content_type: string
  sha256?: string
}

interface DatasetUploadDataset {
  id?: string
  name?: string
}

interface DatasetReserveResponse {
  id?: string
}

interface S3Credential {
  endpoint?: string
  bucket?: string
  access_key?: string
  secret_key?: string
  session_token?: string
}

type PresignedHeaderTuples = Array<[string, string] | [string, number]>
type PresignedHeaders = Record<string, string | number | boolean | null | undefined> | PresignedHeaderTuples

interface PresignedUrlObject {
  url?: string
  headers?: PresignedHeaders
  object_key?: string
}

type PresignedUrlValue = string | PresignedUrlObject

interface PresignedUploadTarget {
  url: string
  headers: Record<string, string>
}

interface DirectoryUploadSessionFile {
  path?: string
  size_bytes?: number
  content_type?: string
  sha256?: string
  chunk_count?: number
  object_key?: string
  file_id?: string
  skip_upload?: boolean
  upload_required?: boolean
  dedupe_object_key?: string
}

interface DirectoryChunk {
  index: number | string
  skip_upload?: boolean
  offset?: number | string
  size_bytes?: number | string
  object_key?: string
  presigned_put_url?: PresignedUrlValue
  headers?: PresignedHeaders
  expires_at?: number
}

interface DirectoryFilePrepareResponse {
  chunks?: DirectoryChunk[]
}

interface UploadTicket {
  chunk_size_bytes?: number
  _dataset_id?: string
  upload_type?: UploadType
  upload_mode?: string
  credential_type?: string
  session_id?: string
  s3?: S3Credential
  endpoint?: string
  bucket?: string
  access_key?: string
  secret_key?: string
  session_token?: string
  storage_object_key?: string
  manifest_object_key?: string
  object_key?: string
  s3_uri?: string
  repo_url?: string
  url?: string
  branch?: string
  host?: string
  port?: string | number
  username?: string
  password?: string
  expires_at?: number
  expires_in_seconds?: number
  s3_key_prefix?: string
  staging_prefix?: string
  remote_path?: string
  path?: string
  content_hash?: string
  total_size_bytes?: number
  files?: DirectoryUploadSessionFile[]
  presigned_put_url?: PresignedUrlValue
  headers?: PresignedHeaders
}

interface CommitUploadPayload {
  version: string
  upload_type: UploadType
  manifest_object_key: string
  branch_id?: string
  content_hash?: string
  total_size_bytes?: number
}

type CommitUploadResponse = Record<string, unknown>

interface CredentialFieldModel {
  label: string
  value: string
  sensitive?: boolean
}

interface UploadWasmBridge {
  sha256File?: (
    file: File,
    options?: {
      chunkSizeBytes?: number
      onProgress?: (loadedBytes: number) => void
    },
  ) => Promise<string> | string
}

interface BuiltInSha256Wasm {
  memory: WebAssembly.Memory
  sha256Compress: (statePtr: number, blocksPtr: number, blockCount: number) => void
}

interface UploadWasmGlobal {
  TenonUploadWasm?: unknown
  serverManagerUploadWasm?: unknown
}

interface BrowserFile extends File {
  webkitRelativePath: string
}

const S3_PROXY_PREFIX = '/s3'
const S3_SIGNED_HOST_HEADER = 'X-S3-Presigned-Host'
const HASH_CHUNK_SIZE_BYTES = 4 * 1024 * 1024
const HASH_CONCURRENCY = 2
const PREPARE_CONCURRENCY = 6
const UPLOAD_CONCURRENCY = 6
const UPLOAD_RETRY_ATTEMPTS = 3
const SHA256_WASM_STATE_PTR = 0
const SHA256_WASM_BLOCKS_PTR = 8192
const SHA256_WASM_BASE64 = [
  'AGFzbQEAAAABDAJgAX8Bf2ADf39/AAMDAgABBQMBAAEHHAIGbWVtb3J5AgAPc2hhMjU2X2NvbXByZXNzAAEK5wQCIgAgAC0A',
  'AEEYdCAALQABQRB0ciAALQACQQh0IAAtAANycgvBBAEOfwJAA0AgAkUNAUEAIQMCQANAIANBEE8NAUGACCADQQJ0aiEQIBAg',
  'ASADQQJ0ahAANgIAIANBAWohAwwACwtBECEDAkADQCADQcAATw0BQYAIIANBD2tBAnRqIRAgECgCAEEHeCAQKAIAQRJ4cyAQ',
  'KAIAQQN2cyEMQYAIIANBAmtBAnRqIRAgECgCAEEReCAQKAIAQRN4cyAQKAIAQQp2cyENQYAIIANBAnRqQYAIIANBEGtBAnRq',
  'KAIAIAxqQYAIIANBB2tBAnRqKAIAIA1qajYCACADQQFqIQMMAAsLIAAoAgAhBCAAKAIEIQUgACgCCCEGIAAoAgwhByAAKAIQ',
  'IQggACgCFCEJIAAoAhghCiAAKAIcIQtBACEDAkADQCADQcAATw0BIAhBBnggCEELeHMgCEEZeHMhDSALIA1qIAggCXEgCEF/',
  'cyAKcXNqQYAgIANBAnRqKAIAakGACCADQQJ0aigCAGohDiAEQQJ4IARBDXhzIARBFnhzIQwgDCAEIAVxIAQgBnFzIAUgBnFz',
  'aiEPIAohCyAJIQogCCEJIAcgDmohCCAGIQcgBSEGIAQhBSAOIA9qIQQgA0EBaiEDDAALCyAAIAAoAgAgBGo2AgAgACAAKAIE',
  'IAVqNgIEIAAgACgCCCAGajYCCCAAIAAoAgwgB2o2AgwgACAAKAIQIAhqNgIQIAAgACgCFCAJajYCFCAAIAAoAhggCmo2Ahgg',
  'ACAAKAIcIAtqNgIcIAFBwABqIQEgAkEBayECDAALCwsLiAIBAEGAIAuAApgvikKRRDdxz/vAtaXbtelbwlY58RHxWaSCP5LV',
  'XhyrmKoH2AFbgxK+hTEkw30MVXRdvnL+sd6Apwbcm3Txm8HBaZvkhke+78adwQ/MoQwkbyzpLaqEdErcqbBc2oj5dlJRPpht',
  'xjGoyCcDsMd/Wb/zC+DGR5Gn1VFjygZnKSkUhQq3JzghGy78bSxNEw04U1RzCmW7Cmp2LsnCgYUscpKh6L+iS2YaqHCLS8Kj',
  'UWzHGeiS0SQGmdaFNQ70cKBqEBbBpBkIbDceTHdIJ7W8sDSzDBw5SqrYTk/KnFvzby5o7oKPdG9jpXgUeMiECALHjPr/vpDr',
  'bFCk96P5vvJ4ccY=',
].join('')

let builtInSha256WasmPromise: Promise<BuiltInSha256Wasm> | null = null

const props = defineProps<{
  modelValue: boolean
  mode: 'create' | 'new-version'
  dataset: DatasetUploadDataset | null
  projectId: string
  branchId?: string
  resume?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', v: boolean): void
  (e: 'committed', payload: CommitUploadResponse | null): void
}>()

const { apiCall, showError } = useTrainingApi()
const { t } = useTrainingI18n()

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function fieldAsString(source: Record<string, unknown>, key: string): string {
  const value = source[key]
  return value === undefined || value === null ? '' : String(value)
}

function errorMessage(err: unknown): string {
  return trainingApiErrorMessage(err, t('training_core.datasetUpload.errors.uploadFailed', '上传失败，请重试'))
}

function mergeTicket(value: unknown, datasetId: string): UploadTicket {
  return {
    ...asRecord(value),
    _dataset_id: datasetId,
  } as UploadTicket
}

const effectiveProjectId = computed(() => props.projectId)

const form = ref({ name: '', version: 'v1' })
const uploadType = ref<UploadType>('web')
const webSourceMode = ref<WebSourceMode>('file')
const ticket = ref<UploadTicket | null>(null)
const preparing = ref(false)
const uploading = ref(false)
const committing = ref(false)
const uploadProgress = ref(0)
const uploadStatusText = ref('')
const submissionError = ref('')
const chosenFile = ref<File | null>(null)
const selectedEntries = ref<UploadEntry[]>([])
const externalFileName = ref('')
const dragOver = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const directoryInput = ref<HTMLInputElement | null>(null)
const nameTouched = ref(false)
const versionTouched = ref(false)
const submitAttempted = ref(false)
const isBusy = computed(() => preparing.value || uploading.value || committing.value)
const reservedDatasets = new Map<string, string>()
const checkingAvailability = ref(false)
const nameConflict = ref(false)
const versionConflict = ref(false)
const availabilityError = ref('')
const sftpChecking = ref(false)
const sftpUnavailableReason = ref('')
let sftpStatusSerial = 0
let availabilitySerial = 0
let availabilityTimer: ReturnType<typeof setTimeout> | undefined
let availabilityController: AbortController | undefined

function reservationKey(): string {
  return JSON.stringify([effectiveProjectId.value, form.value.name.trim()])
}

function cancelAvailabilityCheck(): void {
  ++availabilitySerial
  clearTimeout(availabilityTimer)
  availabilityController?.abort()
  checkingAvailability.value = false
}

function scheduleAvailabilityCheck(): void {
  cancelAvailabilityCheck()
  if (!isBusy.value) {
    ticket.value = null
    uploadProgress.value = 0
    uploadStatusText.value = ''
  }
  nameConflict.value = false
  versionConflict.value = false
  availabilityError.value = ''
  if (!props.modelValue || !effectiveProjectId.value || !form.value.version.trim()) return
  if (props.mode === 'create' && !form.value.name.trim()) return
  const serial = availabilitySerial
  const controller = new AbortController()
  availabilityController = controller
  checkingAvailability.value = true
  availabilityTimer = setTimeout(async () => {
    try {
      const result = await apiCall<{ name_available: boolean; version_available: boolean }>(client => client.get(
        trainingEndpoints.datasets.availability(effectiveProjectId.value, {
          name: props.mode === 'create' ? form.value.name.trim() : undefined,
          version: form.value.version.trim(),
          dataset_id: props.mode === 'create' ? reservedDatasets.get(reservationKey()) : props.dataset?.id,
        }), { signal: controller.signal },
      ), { silent: true })
      if (serial !== availabilitySerial) return
      if (!result || typeof result.name_available !== 'boolean' || typeof result.version_available !== 'boolean') {
        throw new Error('invalid_availability_response')
      }
      nameConflict.value = !result.name_available
      versionConflict.value = !result.version_available
    } catch {
      if (serial !== availabilitySerial || controller.signal.aborted) return
      availabilityError.value = t('training_core.datasetUpload.validation.checkFailed', '无法检查名称和版本，请重新检查')
    } finally {
      if (serial === availabilitySerial) checkingAvailability.value = false
    }
  }, 300)
}

watch(() => [props.modelValue, effectiveProjectId.value, props.mode, props.dataset?.id, form.value.name, form.value.version], scheduleAvailabilityCheck, { immediate: true })
onBeforeUnmount(cancelAvailabilityCheck)

let operationWaiter: { projectId: string; datasetId: string; operationId: string; resolve: (value: UploadTicket) => void; reject: (error: Error) => void } | null = null
let operationController: AbortController | null = null
let transferController: AbortController | null = null
let hashWorkerPool: DatasetHashWorkerPool | null = null
const operationPolling = useTrainingPolling(async () => {
  const current = operationWaiter
  if (!current) return
  const controller = new AbortController()
  operationController = controller
  try {
    const state = await apiCall<UploadOperation>(client => client.get(
      trainingEndpoints.datasets.uploadOperation(current.projectId, current.datasetId, current.operationId),
      { signal: controller.signal },
    ), { silent: true })
    if (operationWaiter !== current) return
    if (!state || state.operation_id !== current.operationId || !['queued', 'running', 'completed', 'failed'].includes(state.state)) {
      throw new Error(t('training_core.datasetUpload.errors.uploadFailed', '上传失败，请重试'))
    }
    if (state.state === 'completed' && state.result) {
      operationWaiter = null
      operationPolling.cancel()
      current.resolve(state.result)
    } else if (state.state === 'failed') {
      throw new Error(state.error_message || t('training_core.datasetUpload.errors.uploadFailed', '上传失败，请重试'))
    } else {
      uploadStatusText.value = t('training_core.datasetUpload.status.processingFiles', '处理文件 {current}/{total}', { current: state.processed_files, total: state.total_files })
      operationPolling.schedule(true)
    }
  } catch (error) {
    if (operationWaiter !== current) return
    if (controller.signal.aborted) { operationPolling.schedule(true); return }
    operationWaiter = null
    operationPolling.cancel()
    current.reject(new Error(errorMessage(error)))
  }
}, { baseDelayMs: 1000, maxDelayMs: 5000, onInactive: () => operationController?.abort() })

function awaitUploadOperation(value: UploadTicket | UploadOperation | null, datasetId: string): Promise<UploadTicket> {
  if (!value) return Promise.reject(new Error(t('training_core.datasetUpload.errors.uploadFailed', '上传失败，请重试')))
  if (!('operation_id' in value)) return Promise.resolve(value)
  if (value.state === 'completed' && value.result) return Promise.resolve(value.result)
  return new Promise((resolve, reject) => {
    operationWaiter = { projectId: effectiveProjectId.value, datasetId, operationId: value.operation_id, resolve, reject }
    operationPolling.restart()
  })
}

onBeforeUnmount(() => {
  transferController?.abort()
  hashWorkerPool?.dispose()
  operationController?.abort()
  operationPolling.cancel()
  operationWaiter?.reject(new Error(t('training_core.datasetUpload.errors.uploadFailed', '上传失败，请重试')))
  operationWaiter = null
})

const dialogTitle = computed(() => props.mode === 'create'
  ? t('training_core.datasetUpload.title.create', '新建数据集')
  : props.resume ? t('training_core.datasetList.actions.resumeUpload', '继续上传')
  : t('training_core.datasetUpload.title.newVersion', '新版本 - {name}', {
    name: props.dataset?.name || t('training_core.datasetUpload.currentDataset', '当前数据集'),
  }))

const selectedTotalBytes = computed(() =>
  selectedEntries.value.reduce((sum, entry) => sum + entry.file.size, 0)
)

const selectedSummary = computed(() => {
  if (selectedEntries.value.length === 0) {
    return webSourceMode.value === 'directory'
      ? t('training_core.datasetUpload.dropzone.directory', '点击选择本地目录，或拖拽目录/文件到此')
      : t('training_core.datasetUpload.dropzone.file', '点击或拖拽文件到此')
  }
  if (webSourceMode.value === 'directory') {
    return t('training_core.datasetUpload.dropzone.selectedDirectory', '{count} 个文件，目录上传', {
      count: selectedEntries.value.length,
    })
  }
  return selectedEntries.value[0]?.file.name || t('training_core.datasetUpload.dropzone.selectedFile', '已选择文件')
})

const canPrepare = computed(() => {
  if (checkingAvailability.value || nameConflict.value || versionConflict.value || availabilityError.value) return false
  if (props.mode === 'create' && !form.value.name?.trim()) return false
  return !!form.value.version?.trim()
})

const canUploadWeb = computed(() => canPrepare.value && selectedEntries.value.length > 0 && !isBusy.value)
const externalFileNamePlaceholder = computed(() => uploadType.value === 'git' ? `${form.value.version || 'v1'}.bundle` : `${form.value.version || 'v1'}.tar.gz`)
const resolvedExternalFileName = computed(() => normalizeExternalFileName(externalFileName.value || externalFileNamePlaceholder.value))
const canPrepareExternal = computed(() => canPrepare.value && !!resolvedExternalFileName.value && !isBusy.value)
const canPrepareSftp = computed(() =>
  canPrepare.value && !isBusy.value && !sftpChecking.value && !sftpUnavailableReason.value
)
const sftpUnavailableText = computed(() => {
  const reason = sftpUnavailableReason.value
  if (!reason) return ''
  const messages: Record<string, string> = {
    disabled: t('training_core.datasetUpload.sftp.unavailableReasons.disabled', 'SFTP 上传已停用'),
    s3_not_configured: t('training_core.datasetUpload.sftp.unavailableReasons.s3NotConfigured', '对象存储未配置，暂不支持 SFTP 上传'),
    s3_degraded: t('training_core.datasetUpload.sftp.unavailableReasons.s3Degraded', '对象存储暂不可用，请稍后重试'),
    binary_missing: t('training_core.datasetUpload.sftp.unavailableReasons.binaryMissing', 'SFTP 服务组件未安装，请联系管理员'),
    unsupported_arch: t('training_core.datasetUpload.sftp.unavailableReasons.unsupportedArch', '当前平台暂不支持内置 SFTP 服务，请联系管理员'),
    starting: t('training_core.datasetUpload.sftp.unavailableReasons.starting', 'SFTP 服务正在启动，请稍后重试'),
    process_exited: t('training_core.datasetUpload.sftp.unavailableReasons.failed', 'SFTP 服务启动失败，请联系管理员'),
    permission_pending: t('training_core.datasetUpload.sftp.unavailableReasons.permissionPending', 'SFTP 上传能力待管理员审批'),
  }
  return messages[reason] || t('training_core.datasetUpload.sftp.unavailableReasons.generic', 'SFTP 上传暂不可用')
})
const uploadTypeIcon = computed(() => 'mdi-git')
const uploadTypeTitle = computed(() => t('training_core.datasetUpload.external.title.git', 'Git 数据包直传'))
const uploadTypeHint = computed(() =>
  t('training_core.datasetUpload.external.hint.git', '后端完成 Django 鉴权后签发 S3存储 临时账号；将 git bundle 或归档上传到指定对象。')
)
const ticketS3 = computed(() => {
  const s3 = ticket.value?.s3 || {}
  return {
    endpoint: String(s3.endpoint || ticket.value?.endpoint || ''),
    bucket: String(s3.bucket || ticket.value?.bucket || ''),
    access_key: String(s3.access_key || ''),
    secret_key: String(s3.secret_key || ''),
    session_token: String(s3.session_token || ''),
  }
})
const ticketS3Fields = computed(() => {
  const raw = asRecord(ticket.value)
  const s3 = ticketS3.value
  if (s3.endpoint || s3.bucket || s3.access_key || s3.session_token) {
    return {
      destination: [
        { label: t('training_core.datasetUpload.credentials.endpoint', 'Endpoint'), value: s3.endpoint },
        { label: t('training_core.datasetUpload.credentials.bucket', 'Bucket'), value: s3.bucket },
        { label: t('training_core.datasetUpload.credentials.targetObject', '目标对象'), value: fieldAsString(raw, 'storage_object_key') || fieldAsString(raw, 'object_key') },
        { label: t('training_core.datasetUpload.credentials.s3Uri', 'S3 URI'), value: fieldAsString(raw, 's3_uri') },
      ].filter(field => field.value),
      access: [
        { label: t('training_core.datasetUpload.credentials.accessKey', 'Access Key'), value: s3.access_key },
        { label: t('training_core.datasetUpload.credentials.secretKey', 'Secret Key'), value: s3.secret_key, sensitive: true },
        { label: t('training_core.datasetUpload.credentials.sessionToken', 'Session Token'), value: s3.session_token, sensitive: true },
      ].filter(field => field.value),
    }
  }
  return { destination: [], access: [] }
})
const ticketOtherFields = computed<CredentialFieldModel[]>(() => {
  if (ticketS3Fields.value.destination.length || ticketS3Fields.value.access.length) return []
  const raw = asRecord(ticket.value)
  if (uploadType.value === 'git') {
    return [
      { label: t('training_core.datasetUpload.credentials.repoUrl', 'Repo URL'), value: fieldAsString(raw, 'repo_url') || fieldAsString(raw, 'url') },
      { label: t('training_core.datasetUpload.credentials.branch', 'Branch'), value: fieldAsString(raw, 'branch') },
      { label: t('training_core.datasetUpload.credentials.targetObject', '目标对象'), value: fieldAsString(raw, 'manifest_object_key') || fieldAsString(raw, 'object_key') },
    ].filter(field => field.value)
  }
  return [
    { label: t('training_core.datasetUpload.credentials.host', 'Host'), value: fieldAsString(raw, 'host') || fieldAsString(raw, 'endpoint') },
    { label: t('training_core.datasetUpload.credentials.port', 'Port'), value: raw.port === undefined || raw.port === null ? '' : String(raw.port) },
    { label: t('training_core.datasetUpload.credentials.username', 'Username'), value: fieldAsString(raw, 'username') },
    { label: t('training_core.datasetUpload.credentials.password', 'Password'), value: fieldAsString(raw, 'password'), sensitive: true },
    { label: t('training_core.datasetUpload.credentials.targetPath', '目标路径'), value: fieldAsString(raw, 'remote_path') || fieldAsString(raw, 'path') },
    { label: t('training_core.datasetUpload.credentials.targetObject', '目标对象'), value: fieldAsString(raw, 'manifest_object_key') || fieldAsString(raw, 'object_key') },
  ].filter(field => field.value)
})
const nameErrorMessages = computed(() =>
  props.mode === 'create' && (nameTouched.value || submitAttempted.value) && !form.value.name?.trim()
    ? [t('training_core.datasetUpload.validation.nameRequired', '名称必填')]
    : nameConflict.value ? [t('training_core.datasetUpload.validation.nameConflict', '名称已存在')] : []
)
const versionErrorMessages = computed(() =>
  (versionTouched.value || submitAttempted.value) && !form.value.version?.trim()
    ? [t('training_core.datasetUpload.validation.versionRequired', '版本号必填')]
    : versionConflict.value ? [t('training_core.datasetUpload.validation.versionConflict', '版本号已存在')] : []
)

watch(() => props.modelValue, (show) => {
  if (show) {
    resetState()
  } else {
    void abandonUncommittedReservations()
  }
})

/**
 * 对话框关闭时放弃未提交版本的预留数据集（best-effort）。
 *
 * reserve 占名后若用户取消或上传失败直接关框，零版本空壳会挡住同名重试；
 * 后端 abandon 接口只接受零版本数据集，已提交版本时返回冲突——这里静默
 * 忽略全部结果，不阻塞关闭，也不弹任何提示。
 */
async function abandonUncommittedReservations(): Promise<void> {
  if (!effectiveProjectId.value || reservedDatasets.size === 0) return
  const entries = [...reservedDatasets.entries()]
  reservedDatasets.clear()
  await Promise.allSettled(entries.map(async ([, datasetId]) => {
    if (!datasetId) return
    await apiCall<void>(c => c.post(
      trainingEndpoints.projects.abandonDataset(effectiveProjectId.value, datasetId),
      {},
    ), { silent: true })
  }))
}

watch(uploadType, () => {
  ticket.value = null
  uploadProgress.value = 0
  uploadStatusText.value = ''
  sftpUnavailableReason.value = ''
  if (uploadType.value !== 'web') clearSelection()
  if (uploadType.value === 'sftp') void checkSftpStatus()
})

watch(webSourceMode, () => {
  clearSelection()
})

/** 重置弹窗内的临时表单、凭证和上传进度状态。 */
function resetState(): void {
  cancelAvailabilityCheck()
  reservedDatasets.clear()
  form.value = { name: '', version: 'v1' }
  uploadType.value = 'web'
  webSourceMode.value = 'file'
  ticket.value = null
  preparing.value = false
  uploading.value = false
  committing.value = false
  uploadProgress.value = 0
  uploadStatusText.value = ''
  submissionError.value = ''
  externalFileName.value = ''
  sftpChecking.value = false
  sftpUnavailableReason.value = ''
  ++sftpStatusSerial
  nameTouched.value = false
  versionTouched.value = false
  submitAttempted.value = false
  clearSelection()
}

/** 清空浏览器本地选择的文件，避免上一次任务残留。 */
function clearSelection(): void {
  chosenFile.value = null
  selectedEntries.value = []
  if (fileInput.value) fileInput.value.value = ''
  if (directoryInput.value) directoryInput.value.value = ''
}

/** 处理宿主关闭请求；上传过程中禁止关闭以免产生悬挂会话。 */
function handleDialogModelUpdate(value: boolean): void {
  if (!value && isBusy.value) return
  emit('update:modelValue', value)
}

/** 用户主动取消弹窗时关闭视图，忙碌状态下保持当前上传。 */
function cancel(): void {
  if (isBusy.value) return
  emit('update:modelValue', false)
}

/** 根据当前来源模式打开文件或目录选择器。 */
function openPicker(): void {
  if (uploading.value || committing.value || preparing.value) return
  if (webSourceMode.value === 'directory') directoryInput.value?.click()
  else fileInput.value?.click()
}

/** 处理单文件选择事件。 */
function onFileChosen(e: Event): void {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  if (file) setSingleFile(file)
}

/** 处理目录选择事件。 */
function onDirectoryChosen(e: Event): void {
  const input = e.target as HTMLInputElement
  setDirectoryFiles(input.files)
}

/** 处理拖拽文件或目录进入上传区域。 */
function onDrop(e: DragEvent): void {
  if (isBusy.value) return
  dragOver.value = false
  const files = e.dataTransfer?.files
  if (!files || files.length === 0) return
  if (webSourceMode.value === 'directory' || files.length > 1) setDirectoryFiles(files)
  else setSingleFile(files[0])
}

/** 将单个文件规范化为统一的上传条目。 */
function setSingleFile(file: File): void {
  const path = normalizeClientPath(file.name)
  if (!path) {
    showError(t('training_core.datasetUpload.errors.invalidFileName', '文件名不合法'))
    return
  }
  chosenFile.value = file
  selectedEntries.value = [{
    file,
    path,
    contentType: file.type || 'application/octet-stream',
    sha256: '',
    skipUpload: false,
  }]
  uploadProgress.value = 0
  uploadStatusText.value = ''
}

/** 将目录 FileList 转换为去重后的上传条目列表。 */
function setDirectoryFiles(files: FileList | null | undefined): void {
  const list = Array.from(files || [])
  const entries = list
    .filter(file => file.size >= 0)
    .map((file) => {
      const browserFile = file as BrowserFile
      return {
        file,
        path: normalizeClientPath(browserFile.webkitRelativePath || file.name),
        contentType: file.type || 'application/octet-stream',
        sha256: '',
        skipUpload: false,
      }
    })
    .filter((entry): entry is UploadEntry => !!entry.path)
  const seen = new Set<string>()
  selectedEntries.value = entries.filter((entry) => {
    if (seen.has(entry.path)) return false
    seen.add(entry.path)
    return true
  })
  chosenFile.value = selectedEntries.value[0]?.file || null
  uploadProgress.value = 0
  uploadStatusText.value = ''
}

/** 规范化浏览器上传路径，拒绝绝对路径、反斜杠和目录穿越。 */
function normalizeClientPath(path: string): string {
  const raw = String(path || '').trim()
  if (!raw || raw.includes('\0') || raw.includes('\\') || raw.startsWith('/')) return ''
  const parts = raw.split('/').filter(Boolean)
  if (parts.some(part => part === '.' || part === '..')) return ''
  return parts.join('/')
}

/** 规范化外部直传目标文件名，确保不会携带路径片段。 */
function normalizeExternalFileName(value: string): string {
  const raw = String(value || '').trim()
  if (!raw || raw.includes('\0') || raw.includes('/') || raw.includes('\\')) return ''
  if (raw === '.' || raw === '..') return ''
  return raw
}

/** 创建或定位需要提交版本的数据集 ID。 */
async function ensureDatasetId(): Promise<string> {
  if (!effectiveProjectId.value) {
    throw new Error(t('training_core.datasetUpload.errors.projectMissing', '项目 ID 缺失，无法创建数据集'))
  }
  let datasetId = props.dataset?.id || ''
  if (props.mode === 'create') {
    const key = reservationKey()
    const reserved = reservedDatasets.get(key)
    if (reserved) return reserved
    const created = await apiCall<DatasetReserveResponse>(c => c.post(
      trainingEndpoints.projects.reserveDataset(effectiveProjectId.value),
      { name: form.value.name.trim() },
    ), { silent: true })
    datasetId = created?.id || ''
    if (datasetId) reservedDatasets.set(key, datasetId)
  }
  if (!datasetId) throw new Error(t('training_core.datasetUpload.errors.datasetMissing', '无法定位数据集 ID'))
  return datasetId
}

/** 执行浏览器直传的完整流程：准备数据集、上传目录并提交版本。 */
async function onWebUpload(): Promise<void> {
  if (!canUploadWeb.value) {
    submitAttempted.value = true
    return
  }
  preparing.value = true
  submissionError.value = ''
  uploading.value = false
  uploadProgress.value = 0
  uploadStatusText.value = t('training_core.datasetUpload.status.preparing', '准备上传')
  try {
    const datasetId = await ensureDatasetId()
    if (!datasetId || !effectiveProjectId.value) return
    await uploadDirectory(datasetId)
  } catch (err: unknown) {
    submissionError.value = errorMessage(err)
    uploadProgress.value = 0
    uploadStatusText.value = ''
  } finally {
    preparing.value = false
    uploading.value = false
  }
}

/** 检查当前项目的 SFTP 能力可用性，用于禁用不可用的签发按钮。 */
async function checkSftpStatus(): Promise<void> {
  const serial = ++sftpStatusSerial
  sftpChecking.value = true
  sftpUnavailableReason.value = ''
  try {
    if (!effectiveProjectId.value) return
    const resp = await apiCall<{ available?: boolean; reason?: string }>(
      c => c.get(trainingEndpoints.datasets.sftpStatus(effectiveProjectId.value)),
      { silent: true },
    )
    if (serial !== sftpStatusSerial) return
    sftpUnavailableReason.value = resp?.available ? '' : String(resp?.reason || 'generic')
  } catch {
    if (serial !== sftpStatusSerial) return
    sftpUnavailableReason.value = 'generic'
  } finally {
    if (serial === sftpStatusSerial) sftpChecking.value = false
  }
}

/** 为 SFTP/Git 外部直传方式签发临时上传凭证。 */
async function prepareExternal(): Promise<void> {
  if (uploadType.value === 'sftp') {
    await prepareSftp()
    return
  }
  if (!canPrepareExternal.value) {
    submitAttempted.value = true
    return
  }
  preparing.value = true
  submissionError.value = ''
  uploadStatusText.value = t('training_core.datasetUpload.status.issuing', '签发 S3存储 临时账号')
  try {
    const datasetId = await ensureDatasetId()
    if (!datasetId || !effectiveProjectId.value) return
    const resp = await apiCall<UploadTicket>(c => c.post(
      trainingEndpoints.datasets.prepareUpload(effectiveProjectId.value, datasetId),
      {
        version: form.value.version.trim(),
        upload_type: uploadType.value,
        file_name: resolvedExternalFileName.value,
        content_type: 'application/octet-stream',
        branch_id: props.branchId || undefined,
      },
    ), { silent: true })
    ticket.value = mergeTicket(resp, datasetId)
    uploadStatusText.value = t('training_core.datasetUpload.status.waitingExternal', '等待客户端直传完成')
  } catch (err: unknown) {
    submissionError.value = errorMessage(err)
  } finally {
    preparing.value = false
  }
}

/** 签发临时 SFTP 连接信息；刷新时旧凭据由宿主在同一前缀下自动吊销。 */
async function prepareSftp(): Promise<void> {
  if (!canPrepareSftp.value) {
    submitAttempted.value = true
    return
  }
  preparing.value = true
  submissionError.value = ''
  uploadStatusText.value = t('training_core.datasetUpload.sftp.issuing', '正在生成临时 SFTP 账号')
  try {
    const datasetId = await ensureDatasetId()
    if (!datasetId || !effectiveProjectId.value) return
    const resp = await apiCall<UploadTicket>(c => c.post(
      trainingEndpoints.datasets.prepareUpload(effectiveProjectId.value, datasetId),
      {
        version: form.value.version.trim(),
        upload_type: 'sftp',
        branch_id: props.branchId || undefined,
      },
    ), { silent: true })
    ticket.value = mergeTicket(resp, datasetId)
    uploadStatusText.value = t('training_core.datasetUpload.sftp.waiting', '等待通过 SFTP 客户端上传文件')
  } catch (err: unknown) {
    submissionError.value = errorMessage(err)
  } finally {
    preparing.value = false
  }
}

/** 刷新 SFTP 凭据；失败时保留当前仍可能有效的连接信息。 */
async function refreshSftp(): Promise<void> {
  if (uploadType.value !== 'sftp' || !ticket.value) return
  await prepareSftp()
}

/** 执行目录上传：Hash、分片直传、生成清单并提交版本。 */
async function uploadDirectory(datasetId: string): Promise<void> {
  if (!effectiveProjectId.value) return
  uploadStatusText.value = t('training_core.datasetUpload.status.hashingFiles', '计算文件 Hash')
  await hashSelectedEntries()
  const fileSpecs = selectedEntries.value.map(toDirectoryFileSpec)
  const response = await apiCall<UploadTicket | UploadOperation>(c => c.post(
    trainingEndpoints.datasets.prepareDirectoryUpload(effectiveProjectId.value, datasetId),
    {
      version: form.value.version.trim(),
      files: fileSpecs,
      branch_id: props.branchId || undefined,
    },
  ), { silent: true })
  const session = await awaitUploadOperation(response, datasetId)
  ticket.value = mergeTicket(session, datasetId)
  applyUploadSessionHints(session)
  preparing.value = false
  uploading.value = true
  await uploadDirectoryChunks(datasetId, fileSpecs)
  uploadStatusText.value = t('training_core.datasetUpload.status.generatingManifest', '生成目录清单')
  const activeTicket = ticket.value
  if (!activeTicket?.session_id) {
    throw new Error(t('training_core.datasetUpload.errors.uploadSessionMissing', '上传会话缺失'))
  }
  const completion = await apiCall<UploadTicket | UploadOperation>(c => c.post(
    trainingEndpoints.datasets.completeDirectoryUpload(effectiveProjectId.value, datasetId),
    {
      version: form.value.version.trim(),
      session_id: activeTicket.session_id,
      files: fileSpecs,
    },
  ), { silent: true })
  const completed = await awaitUploadOperation(completion, datasetId)
  ticket.value = {
    ...activeTicket,
    ...asRecord(completed),
    _dataset_id: datasetId,
  } as UploadTicket
  uploadProgress.value = 100
  await commit()
}

/** 将本地上传条目转换为后端目录上传文件清单。 */
function toDirectoryFileSpec(entry: UploadEntry): DirectoryFileSpec {
  return {
    path: entry.path,
    size_bytes: entry.file.size,
    content_type: entry.contentType || 'application/octet-stream',
    sha256: entry.sha256 || '',
  }
}

/** 根据 prepare-directory-upload 响应标记可秒传文件。 */
function applyUploadSessionHints(session: UploadTicket | null): void {
  const byPath = new Map<string, DirectoryUploadSessionFile>(
    (session?.files || []).map(item => [String(item.path || ''), item]),
  )
  selectedEntries.value.forEach((entry) => {
    const hint = byPath.get(entry.path)
    entry.skipUpload = Boolean(hint?.skip_upload)
  })
}

/** 逐个计算所选文件的 SHA-256，并以总体字节数更新进度。 */
async function hashSelectedEntries(): Promise<void> {
  const totalBytes = selectedTotalBytes.value || 1
  const loadedByPath = new Map<string, number>()
  let hashedBytes = 0
  hashWorkerPool = new DatasetHashWorkerPool(createHashWorkerUrl, HASH_CONCURRENCY)
  try {
    await runLimited(selectedEntries.value, HASH_CONCURRENCY, async (entry, index) => {
      uploadStatusText.value = t('training_core.datasetUpload.status.hashingFile', '计算 Hash {current}/{total}: {path}', {
        current: index + 1,
        total: selectedEntries.value.length,
        path: entry.path,
      })
      entry.sha256 = await calculateFileSha256(entry.file, HASH_CHUNK_SIZE_BYTES, async (loaded) => {
        const previous = loadedByPath.get(entry.path) || 0
        loadedByPath.set(entry.path, loaded)
        hashedBytes += loaded - previous
        uploadProgress.value = Math.min(10, Math.round((hashedBytes / totalBytes) * 10))
      })
    })
  } finally {
    hashWorkerPool.dispose()
    hashWorkerPool = null
  }
}

/** 准备目录内各文件分片并通过预签名 URL 并发上传。 */
async function uploadDirectoryChunks(datasetId: string, fileSpecs: DirectoryFileSpec[]): Promise<void> {
  const projectId = effectiveProjectId.value
  const sessionId = ticket.value?.session_id
  if (!projectId || !sessionId) return
  const entries = [...selectedEntries.value]
  const totalBytes = selectedTotalBytes.value || 1
  const specs = new Map(fileSpecs.map(item => [item.path, item]))
  const uploadedByTask = new Map<string, number>()
  let uploadedBytes = entries.filter(entry => entry.skipUpload).reduce((sum, entry) => sum + entry.file.size, 0)
  let completedFiles = entries.filter(entry => entry.skipUpload).length
  const controller = new AbortController()
  transferController = controller
  const updateStatus = () => {
    uploadStatusText.value = t('training_core.datasetUpload.status.uploadingFiles', '上传文件 {current}/{total}', { current: completedFiles, total: entries.length })
  }
  updateStatus()
  uploadProgress.value = Math.min(99, Math.round((uploadedBytes / totalBytes) * 100))
  interface Transfer { entry: UploadEntry; chunk: DirectoryChunk; blob: Blob }
  try {
    const groups = groupUploadFiles(entries.filter(entry => !entry.skipUpload), Number(ticket.value?.chunk_size_bytes || 8 * 1024 * 1024))
    await runDatasetUploadPipeline<UploadEntry[], Transfer>(groups, {
      prepareConcurrency: PREPARE_CONCURRENCY,
      uploadConcurrency: UPLOAD_CONCURRENCY,
      signal: controller.signal,
      prepare: async (group, signal) => {
        const files = group.map(entry => {
          const spec = specs.get(entry.path)
          if (!spec) throw new Error(t('training_core.datasetUpload.errors.fileSpecMissing', '文件清单缺失: {path}', { path: entry.path }))
          return spec
        })
        const prepared = await apiCall<{ files?: (DirectoryFilePrepareResponse & { path: string })[] }>(client => client.post(
          trainingEndpoints.datasets.prepareDirectoryFiles(projectId, datasetId),
          { version: form.value.version.trim(), session_id: sessionId, files }, { signal },
        ), { silent: true })
        const byPath = new Map((prepared?.files || []).map(file => [file.path, file]))
        if (byPath.size !== group.length || prepared?.files?.length !== group.length) throw new Error(t('training_core.datasetUpload.errors.uploadUrlMissing', '上传地址缺失'))
        const transfers: Transfer[] = []
        for (const entry of group) {
          const file = byPath.get(entry.path)
          if (!file?.chunks?.length) throw new Error(t('training_core.datasetUpload.errors.uploadUrlMissing', '上传地址缺失'))
          for (const chunk of file.chunks) {
            if (chunk.skip_upload === true) uploadedBytes += Number(chunk.size_bytes || 0)
            else transfers.push({ entry, chunk, blob: entry.file.slice(Number(chunk.offset || 0), Number(chunk.offset || 0) + Number(chunk.size_bytes || 0)) })
          }
        }
        uploadProgress.value = Math.min(99, Math.round((uploadedBytes / totalBytes) * 100))
        return transfers
      },
      upload: async (task, signal) => {
        const taskId = task.entry.path + ':' + task.chunk.index
        await uploadBlobWithRetry(resolvePresignedUploadTarget(task.chunk), task.blob, UPLOAD_RETRY_ATTEMPTS,
          loaded => {
            const previous = uploadedByTask.get(taskId) || 0
            uploadedBytes = Math.max(0, uploadedBytes + loaded - previous)
            uploadedByTask.set(taskId, loaded)
            uploadProgress.value = Math.min(99, Math.round((uploadedBytes / totalBytes) * 100))
          }, async () => {
            task.chunk = await refreshDirectoryChunk(datasetId, task.entry, task.chunk, fileSpecs, signal)
            if (task.chunk.skip_upload === true) return null
            return resolvePresignedUploadTarget(task.chunk)
          }, signal)
      },
      completed: group => { completedFiles += group.length; updateStatus() },
    })
  } finally {
    if (transferController === controller) transferController = null
  }
}

/** 重新签发单个目录分片的预签名上传凭证。 */
async function refreshDirectoryChunk(
  datasetId: string,
  entry: UploadEntry,
  chunk: DirectoryChunk,
  fileSpecs: DirectoryFileSpec[],
  signal?: AbortSignal,
): Promise<DirectoryChunk> {
  if (signal?.aborted) throw new DOMException('Upload cancelled', 'AbortError')
  if (!effectiveProjectId.value || !ticket.value?.session_id) {
    throw new Error(t('training_core.datasetUpload.errors.sessionExpired', '上传会话已失效'))
  }
  const spec = fileSpecs.find(item => item.path === entry.path)
  if (!spec) {
    throw new Error(t('training_core.datasetUpload.errors.fileSpecMissing', '文件清单缺失: {path}', {
      path: entry.path,
    }))
  }
  const prepared = await apiCall<DirectoryFilePrepareResponse>(c => c.post(
    trainingEndpoints.datasets.prepareDirectoryFile(effectiveProjectId.value, datasetId),
    {
      version: form.value.version.trim(),
      session_id: ticket.value?.session_id,
      path: spec.path,
      size_bytes: spec.size_bytes,
      content_type: spec.content_type,
    }, { signal },
  ), { silent: true })
  const refreshed = (prepared?.chunks || []).find(item => Number(item.index) === Number(chunk.index))
  if (!refreshed) {
    throw new Error(t('training_core.datasetUpload.errors.chunkRefreshFailed', '分块续签失败: {path}#{index}', {
      path: entry.path,
      index: String(chunk.index),
    }))
  }
  return refreshed
}

/** 使用固定并发数运行异步任务。 */
async function runLimited<T>(items: T[], limit: number, worker: (item: T, index: number) => Promise<void>): Promise<void> {
  let next = 0
  const runners = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (next < items.length) {
      const index = next++
      await worker(items[index], index)
    }
  })
  await Promise.all(runners)
}

async function calculateFileSha256(
  file: File,
  chunkSizeBytes: number,
  onProgress: (loadedBytes: number) => void,
): Promise<string> {
  if (typeof Worker !== 'undefined' && typeof Blob !== 'undefined' && typeof URL !== 'undefined') {
    try {
      return normalizeSha256Hex(await calculateFileSha256Worker(file, chunkSizeBytes, onProgress))
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') throw err
      console.warn('[training-core] Worker sha256 failed, using main-thread fallback', err)
    }
  }
  if (typeof WebAssembly !== 'undefined') {
    try {
      return normalizeSha256Hex(await calculateFileSha256Wasm(file, chunkSizeBytes, onProgress))
    } catch (err) {
      console.warn('[training-core] built-in WASM sha256 failed, using fallback', err)
    }
  }
  const wasm = resolveUploadWasmBridge()
  if (wasm?.sha256File) {
    try {
      return normalizeSha256Hex(await wasm.sha256File(file, { chunkSizeBytes, onProgress }))
    } catch (err) {
      console.warn('[training-core] WASM sha256File failed, using JS fallback', err)
    }
  }
  return calculateFileSha256Js(file, chunkSizeBytes, onProgress)
}

async function calculateFileSha256Wasm(
  file: File,
  chunkSizeBytes: number,
  onProgress: (loadedBytes: number) => void,
): Promise<string> {
  const wasm = await getBuiltInSha256Wasm()
  const hasher = new WasmSha256(wasm)
  const chunkSize = Math.max(1024 * 1024, chunkSizeBytes || HASH_CHUNK_SIZE_BYTES)
  let offset = 0
  while (offset < file.size) {
    const end = Math.min(file.size, offset + chunkSize)
    const buffer = await file.slice(offset, end).arrayBuffer()
    hasher.update(new Uint8Array(buffer))
    offset = end
    onProgress(offset)
    await yieldToBrowser()
  }
  if (file.size === 0) onProgress(0)
  return hasher.digestHex()
}

async function getBuiltInSha256Wasm(): Promise<BuiltInSha256Wasm> {
  if (!builtInSha256WasmPromise) {
    builtInSha256WasmPromise = instantiateBuiltInSha256Wasm()
  }
  return builtInSha256WasmPromise
}

async function instantiateBuiltInSha256Wasm(): Promise<BuiltInSha256Wasm> {
  const bytes = decodeBase64Bytes(SHA256_WASM_BASE64)
  const result = await WebAssembly.instantiate(bytes) as WebAssembly.Instance | WebAssembly.WebAssemblyInstantiatedSource
  const instance = 'instance' in result ? result.instance : result
  const exports = instance.exports as Record<string, unknown>
  const memory = exports.memory
  const sha256Compress = exports.sha256_compress
  if (!(memory instanceof WebAssembly.Memory) || typeof sha256Compress !== 'function') {
    throw new Error(t('training_core.datasetUpload.errors.wasmExportsIncomplete', '内置 WASM Hash 模块导出不完整'))
  }
  return {
    memory,
    sha256Compress: sha256Compress as BuiltInSha256Wasm['sha256Compress'],
  }
}

function decodeBase64Bytes(value: string): Uint8Array {
  if (typeof atob !== 'function') {
    throw new Error('wasm_base64_decode_unsupported')
  }
  const binary = atob(value)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i)
  }
  return bytes
}

function resolveUploadWasmBridge(): UploadWasmBridge | null {
  const root = globalThis as typeof globalThis & UploadWasmGlobal
  const bridge = root.TenonUploadWasm || root.serverManagerUploadWasm
  if (!bridge || typeof bridge !== 'object') return null
  return bridge as UploadWasmBridge
}

async function calculateFileSha256Js(
  file: File,
  chunkSizeBytes: number,
  onProgress: (loadedBytes: number) => void,
): Promise<string> {
  const hasher = new IncrementalSha256()
  const chunkSize = Math.max(1024 * 1024, chunkSizeBytes || HASH_CHUNK_SIZE_BYTES)
  let offset = 0
  while (offset < file.size) {
    const end = Math.min(file.size, offset + chunkSize)
    const buffer = await file.slice(offset, end).arrayBuffer()
    hasher.update(new Uint8Array(buffer))
    offset = end
    onProgress(offset)
    await yieldToBrowser()
  }
  if (file.size === 0) onProgress(0)
  return hasher.digestHex()
}

function calculateFileSha256Worker(file: File, chunkSizeBytes: number, onProgress: (loadedBytes: number) => void): Promise<string> {
  const pool = hashWorkerPool || new DatasetHashWorkerPool(createHashWorkerUrl, HASH_CONCURRENCY)
  const standalone = pool !== hashWorkerPool
  return pool.hash(file, Math.max(1024 * 1024, chunkSizeBytes || HASH_CHUNK_SIZE_BYTES), SHA256_K, onProgress)
    .finally(() => { if (standalone) pool.dispose() })
}

function createHashWorkerUrl(): string {
  const script = `
    const SHA256_WASM_STATE_PTR = ${SHA256_WASM_STATE_PTR};
    const SHA256_WASM_BLOCKS_PTR = ${SHA256_WASM_BLOCKS_PTR};
    const SHA256_WASM_BASE64 = '${SHA256_WASM_BASE64}';
    const SHA256_K = [];
    function rotr(value, shift) { return (value >>> shift) | (value << (32 - shift)); }
    ${decodeBase64Bytes.toString()}
    ${WasmSha256.toString()}
    ${IncrementalSha256.toString()}
    function yieldToWorker() { return new Promise(resolve => setTimeout(resolve, 0)); }
    let cachedWorkerWasm = null;
    async function createWorkerHasher() {
      if (cachedWorkerWasm) return new WasmSha256(cachedWorkerWasm);
      if (typeof WebAssembly !== 'undefined') {
        try {
          const result = await WebAssembly.instantiate(decodeBase64Bytes(SHA256_WASM_BASE64));
          const wasmExports = result.instance.exports || {};
          if (wasmExports.memory && typeof wasmExports.sha256_compress === 'function') {
            cachedWorkerWasm = { memory: wasmExports.memory, sha256Compress: wasmExports.sha256_compress };
            return new WasmSha256(cachedWorkerWasm);
          }
        } catch (err) {
          console.warn('[training-core] Worker WASM sha256 failed, using Worker JS fallback', err);
        }
      }
      return new IncrementalSha256();
    }
    self.onmessage = async (event) => {
      try {
        const file = event.data.file;
        const chunkSizeBytes = event.data.chunkSizeBytes;
        SHA256_K.splice(0, SHA256_K.length, ...event.data.k);
        const hasher = await createWorkerHasher();
        let offset = 0;
        while (offset < file.size) {
          const end = Math.min(file.size, offset + chunkSizeBytes);
          const buffer = await file.slice(offset, end).arrayBuffer();
          hasher.update(new Uint8Array(buffer));
          offset = end;
          self.postMessage({ type: 'progress', loadedBytes: offset });
          await yieldToWorker();
        }
        if (file.size === 0) self.postMessage({ type: 'progress', loadedBytes: 0 });
        self.postMessage({ type: 'done', hash: hasher.digestHex() });
      } catch (err) {
        self.postMessage({ type: 'error', message: err && err.message ? err.message : 'worker_hash_failed' });
      }
    };
  `
  return URL.createObjectURL(new Blob([script], { type: 'application/javascript' }))
}

function normalizeSha256Hex(value: unknown): string {
  const hash = String(value || '').trim().toLowerCase()
  if (hash.length !== 64 || !/^[0-9a-f]+$/.test(hash)) {
    throw new Error(t('training_core.datasetUpload.errors.invalidSha256', 'WASM 返回的 sha256 非法'))
  }
  return hash
}

function yieldToBrowser(): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, 0))
}

function rotr(value: number, shift: number): number {
  return (value >>> shift) | (value << (32 - shift))
}

const SHA256_K = [
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5,
  0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
  0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
  0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
  0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
  0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
  0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5,
  0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
  0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]

/** 基于内置 WASM 压缩函数的增量 SHA-256 实现。 */
class WasmSha256 {
  private readonly h = new Uint32Array([
    0x6a09e667,
    0xbb67ae85,
    0x3c6ef372,
    0xa54ff53a,
    0x510e527f,
    0x9b05688c,
    0x1f83d9ab,
    0x5be0cd19,
  ])

  private readonly block = new Uint8Array(64)
  private blockLength = 0
  private bytesHashed = 0
  private finished = false

  constructor(private readonly wasm: BuiltInSha256Wasm) {}

  /** 写入下一段文件字节。 */
  update(data: Uint8Array): void {
    if (this.finished) throw new Error('sha256_digest_finalized')
    let position = 0
    this.bytesHashed += data.length

    if (this.blockLength > 0) {
      const take = Math.min(data.length, 64 - this.blockLength)
      this.block.set(data.subarray(0, take), this.blockLength)
      this.blockLength += take
      position += take
      if (this.blockLength === 64) {
        this.compressBlocks(this.block, 1)
        this.blockLength = 0
      }
    }

    const memoryBytes = this.wasm.memory.buffer.byteLength
    const maxBatchBlocks = Math.max(1, Math.floor((memoryBytes - SHA256_WASM_BLOCKS_PTR) / 64))
    while (position + 64 <= data.length) {
      const availableBlocks = Math.floor((data.length - position) / 64)
      const blockCount = Math.min(availableBlocks, maxBatchBlocks)
      const byteLength = blockCount * 64
      this.compressBlocks(data.subarray(position, position + byteLength), blockCount)
      position += byteLength
    }

    if (position < data.length) {
      const remaining = data.subarray(position)
      this.block.set(remaining, 0)
      this.blockLength = remaining.length
    }
  }

  /** 返回最终十六进制 digest。 */
  digestHex(): string {
    if (!this.finished) this.finish()
    return Array.from(this.h)
      .map(word => word.toString(16).padStart(8, '0'))
      .join('')
  }

  private finish(): void {
    const bytesHashed = this.bytesHashed
    this.block[this.blockLength++] = 0x80
    if (this.blockLength > 56) {
      this.block.fill(0, this.blockLength, 64)
      this.compressBlocks(this.block, 1)
      this.blockLength = 0
    }
    this.block.fill(0, this.blockLength, 56)
    const bitLengthHigh = Math.floor(bytesHashed / 0x20000000)
    const bitLengthLow = (bytesHashed << 3) >>> 0
    this.block[56] = bitLengthHigh >>> 24
    this.block[57] = bitLengthHigh >>> 16
    this.block[58] = bitLengthHigh >>> 8
    this.block[59] = bitLengthHigh
    this.block[60] = bitLengthLow >>> 24
    this.block[61] = bitLengthLow >>> 16
    this.block[62] = bitLengthLow >>> 8
    this.block[63] = bitLengthLow
    this.compressBlocks(this.block, 1)
    this.finished = true
  }

  private compressBlocks(blocks: Uint8Array, blockCount: number): void {
    if (blockCount <= 0) return
    const memory = this.wasm.memory
    const byteLength = blockCount * 64
    if (SHA256_WASM_BLOCKS_PTR + byteLength > memory.buffer.byteLength) {
      throw new Error('wasm_hash_memory_exhausted')
    }
    const view = new DataView(memory.buffer)
    for (let i = 0; i < 8; i += 1) {
      view.setUint32(SHA256_WASM_STATE_PTR + i * 4, this.h[i], true)
    }
    new Uint8Array(memory.buffer, SHA256_WASM_BLOCKS_PTR, byteLength).set(blocks.subarray(0, byteLength))
    this.wasm.sha256Compress(SHA256_WASM_STATE_PTR, SHA256_WASM_BLOCKS_PTR, blockCount)
    for (let i = 0; i < 8; i += 1) {
      this.h[i] = view.getUint32(SHA256_WASM_STATE_PTR + i * 4, true)
    }
  }
}

/** 纯 TypeScript 回退 SHA-256 实现，用于 Worker/WASM 不可用时。 */
class IncrementalSha256 {
  private readonly h = new Uint32Array([
    0x6a09e667,
    0xbb67ae85,
    0x3c6ef372,
    0xa54ff53a,
    0x510e527f,
    0x9b05688c,
    0x1f83d9ab,
    0x5be0cd19,
  ])

  private readonly block = new Uint8Array(64)
  private readonly words = new Uint32Array(64)
  private blockLength = 0
  private bytesHashed = 0
  private finished = false

  /** 写入下一段文件字节。 */
  update(data: Uint8Array): void {
    if (this.finished) throw new Error('sha256_digest_finalized')
    let position = 0
    this.bytesHashed += data.length
    while (position < data.length) {
      const take = Math.min(data.length - position, 64 - this.blockLength)
      this.block.set(data.subarray(position, position + take), this.blockLength)
      this.blockLength += take
      position += take
      if (this.blockLength === 64) {
        this.compress(this.block)
        this.blockLength = 0
      }
    }
  }

  /** 返回最终十六进制 digest。 */
  digestHex(): string {
    if (!this.finished) this.finish()
    return Array.from(this.h)
      .map(word => word.toString(16).padStart(8, '0'))
      .join('')
  }

  private finish(): void {
    const bytesHashed = this.bytesHashed
    this.block[this.blockLength++] = 0x80
    if (this.blockLength > 56) {
      this.block.fill(0, this.blockLength, 64)
      this.compress(this.block)
      this.blockLength = 0
    }
    this.block.fill(0, this.blockLength, 56)
    const bitLengthHigh = Math.floor(bytesHashed / 0x20000000)
    const bitLengthLow = (bytesHashed << 3) >>> 0
    this.block[56] = bitLengthHigh >>> 24
    this.block[57] = bitLengthHigh >>> 16
    this.block[58] = bitLengthHigh >>> 8
    this.block[59] = bitLengthHigh
    this.block[60] = bitLengthLow >>> 24
    this.block[61] = bitLengthLow >>> 16
    this.block[62] = bitLengthLow >>> 8
    this.block[63] = bitLengthLow
    this.compress(this.block)
    this.finished = true
  }

  private compress(chunk: Uint8Array): void {
    const w = this.words
    for (let i = 0; i < 16; i += 1) {
      const offset = i * 4
      w[i] = (
        (chunk[offset] << 24)
        | (chunk[offset + 1] << 16)
        | (chunk[offset + 2] << 8)
        | chunk[offset + 3]
      ) >>> 0
    }
    for (let i = 16; i < 64; i += 1) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3)
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10)
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0
    }

    let a = this.h[0]
    let b = this.h[1]
    let c = this.h[2]
    let d = this.h[3]
    let e = this.h[4]
    let f = this.h[5]
    let g = this.h[6]
    let h = this.h[7]

    for (let i = 0; i < 64; i += 1) {
      const s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
      const ch = (e & f) ^ (~e & g)
      const temp1 = (h + s1 + ch + SHA256_K[i] + w[i]) >>> 0
      const s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
      const maj = (a & b) ^ (a & c) ^ (b & c)
      const temp2 = (s0 + maj) >>> 0
      h = g
      g = f
      f = e
      e = (d + temp1) >>> 0
      d = c
      c = b
      b = a
      a = (temp1 + temp2) >>> 0
    }

    this.h[0] = (this.h[0] + a) >>> 0
    this.h[1] = (this.h[1] + b) >>> 0
    this.h[2] = (this.h[2] + c) >>> 0
    this.h[3] = (this.h[3] + d) >>> 0
    this.h[4] = (this.h[4] + e) >>> 0
    this.h[5] = (this.h[5] + f) >>> 0
    this.h[6] = (this.h[6] + g) >>> 0
    this.h[7] = (this.h[7] + h) >>> 0
  }
}

async function uploadBlobWithRetry(
  initialTarget: PresignedUploadTarget,
  blob: Blob,
  attempts: number,
  onProgress: (loaded: number) => void,
  refreshTarget?: () => Promise<PresignedUploadTarget | null>,
  signal?: AbortSignal,
): Promise<void> {
  let lastError: unknown = null
  let target = initialTarget
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    try {
      if (signal?.aborted) throw new DOMException('Upload cancelled', 'AbortError')
      await uploadBlobToUrl(target.url, blob, onProgress, target.headers, signal)
      return
    } catch (err) {
      lastError = err
      if (signal?.aborted) throw err
      if (attempt < attempts) {
        if (refreshTarget) {
          const refreshed = await refreshTarget()
          if (refreshed === null) { onProgress(blob.size); return }
          target = refreshed
        }
        await delay(400 * attempt)
        onProgress(0)
      }
    }
  }
  throw lastError instanceof Error ? lastError : new Error(errorMessage(lastError))
}

function delay(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms))
}

function resolvePresignedUrl(value: unknown): string {
  const source = asRecord(value)
  const presigned = source.presigned_put_url
  if (typeof presigned === 'string') return presigned
  const presignedRecord = asRecord(presigned)
  if (typeof presignedRecord.url === 'string') return presignedRecord.url
  throw new Error(t('training_core.datasetUpload.errors.uploadUrlMissing', '上传地址缺失'))
}

function resolvePresignedUploadTarget(value: unknown): PresignedUploadTarget {
  const rawUrl = resolvePresignedUrl(value)
  const proxied = proxyPresignedS3Url(rawUrl)
  const headers = sanitizePresignedHeaders(resolvePresignedHeaders(value), rawUrl)
  if (!proxied.signedHost) return { url: proxied.url, headers }
  return {
    url: proxied.url,
    headers: { ...headers, [S3_SIGNED_HOST_HEADER]: proxied.signedHost },
  }
}

function proxyPresignedS3Url(rawUrl: string): { url: string; signedHost: string } {
  if (!/^https?:\/\//i.test(rawUrl)) return { url: rawUrl, signedHost: '' }
  let parsed: URL
  try {
    parsed = new URL(rawUrl)
  } catch {
    return { url: rawUrl, signedHost: '' }
  }
  if (!parsed.host) return { url: rawUrl, signedHost: '' }
  const pathAndQuery = `${parsed.pathname}${parsed.search}`
  if (parsed.pathname.startsWith(`${S3_PROXY_PREFIX}/`)) {
    return { url: pathAndQuery, signedHost: parsed.host }
  }
  return {
    url: `${S3_PROXY_PREFIX}${pathAndQuery}`,
    signedHost: parsed.host,
  }
}

function sanitizePresignedHeaders(headers: Record<string, string>, rawUrl: string): Record<string, string> {
  const signedHeaders = signedHeaderNames(rawUrl)
  return Object.entries(headers).reduce<Record<string, string>>((acc, [name, value]) => {
    const normalized = name.toLowerCase()
    if (normalized.startsWith('x-amz-') && !signedHeaders.has(normalized)) return acc
    acc[name] = value
    return acc
  }, {})
}

function signedHeaderNames(rawUrl: string): Set<string> {
  try {
    const signed = new URL(rawUrl).searchParams.get('X-Amz-SignedHeaders') || ''
    return new Set(signed.split(';').map(item => item.trim().toLowerCase()).filter(Boolean))
  } catch {
    return new Set()
  }
}

function resolvePresignedHeaders(value: unknown): Record<string, string> {
  const result: Record<string, string> = {}
  const source = asRecord(value)
  const presigned = asRecord(source.presigned_put_url)
  const headers = presigned.headers
  if (Array.isArray(headers)) {
    headers.forEach((item: unknown) => {
      if (Array.isArray(item) && item.length === 2) result[String(item[0])] = String(item[1])
    })
  }
  const directHeaders = source.headers
  if (directHeaders && typeof directHeaders === 'object' && !Array.isArray(directHeaders)) {
    Object.entries(directHeaders as Record<string, unknown>).forEach(([name, headerValue]) => {
      if (headerValue !== undefined && headerValue !== null) result[name] = String(headerValue)
    })
  }
  return result
}

function resolveManifestObjectKey(value: unknown): string {
  const source = asRecord(value)
  if (typeof source.manifest_object_key === 'string' && source.manifest_object_key) return source.manifest_object_key
  if (typeof source.object_key === 'string' && source.object_key) return source.object_key
  const presigned = asRecord(source.presigned_put_url)
  const presignedKey = presigned.object_key
  if (typeof presignedKey === 'string' && presignedKey) {
    return presignedKey.replace(/^plugin\/training-core\//, '')
  }
  return ''
}

function uploadBlobToUrl(url: string, blob: Blob, onProgress: (loaded: number) => void, headers: Record<string, string> = {}, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(new DOMException('Upload cancelled', 'AbortError')); return }
    const xhr = new XMLHttpRequest()
    const abort = () => xhr.abort()
    signal?.addEventListener('abort', abort, { once: true })
    const cleanup = () => signal?.removeEventListener('abort', abort)
    xhr.open('PUT', url, true)
    const contentType = headers['Content-Type'] || headers['content-type'] || 'application/octet-stream'
    xhr.setRequestHeader('Content-Type', contentType)
    Object.entries(headers).forEach(([name, value]) => {
      if (name.toLowerCase() !== 'content-type') xhr.setRequestHeader(name, value)
    })
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(e.loaded)
    }
    xhr.onload = () => {
      cleanup()
      if (xhr.status >= 200 && xhr.status < 300) {
        onProgress(blob.size)
        resolve()
      }
      else reject(new Error(`HTTP ${xhr.status}: ${xhr.responseText}`))
    }
    xhr.onerror = () => { cleanup(); reject(new Error(t('training_core.datasetUpload.errors.network', '网络错误'))) }
    xhr.onabort = () => { cleanup(); reject(new DOMException('Upload cancelled', 'AbortError')) }
    xhr.send(blob)
  })
}

/** 提交已经上传完成的数据集版本。 */
async function commit(): Promise<void> {
  if (!ticket.value || preparing.value || committing.value) return
  if (!canPrepare.value) {
    submitAttempted.value = true
    return
  }
  const datasetId = ticket.value._dataset_id || props.dataset?.id
  if (!effectiveProjectId.value || !datasetId) {
    showError(t('training_core.datasetUpload.errors.idsMissing', '项目 ID 或数据集 ID 缺失'))
    return
  }
  committing.value = true
  submissionError.value = ''
  try {
    if (uploadType.value === 'sftp') {
      await commitSftp(datasetId)
      return
    }
    const payload: CommitUploadPayload = {
      version: form.value.version.trim(),
      upload_type: uploadType.value,
      manifest_object_key: resolveManifestObjectKey(ticket.value),
      branch_id: props.branchId || undefined,
    }
    if (typeof ticket.value.content_hash === 'string' && ticket.value.content_hash) {
      payload.content_hash = ticket.value.content_hash
    }
    if (typeof ticket.value.total_size_bytes === 'number') {
      payload.total_size_bytes = ticket.value.total_size_bytes
    } else if (selectedTotalBytes.value) {
      payload.total_size_bytes = selectedTotalBytes.value
    }
    const resp = await apiCall<CommitUploadResponse>(c => c.post(
      trainingEndpoints.datasets.commitUpload(effectiveProjectId.value, datasetId),
      payload,
    ), { silent: true })
    emit('committed', { ...resp, dataset_id: datasetId,
      index_expected_files: uploadType.value === 'web' && webSourceMode.value === 'directory' ? selectedEntries.value.length : 0 })
  } catch (error: unknown) {
    submissionError.value = trainingApiErrorMessage(error, t('training_core.datasetUpload.errors.commitFailed', '版本提交失败，请重试'))
    uploadProgress.value = 0
    uploadStatusText.value = ''
  }
  finally { committing.value = false }
}

/** 提交 SFTP 已上传文件：后端异步索引并创建版本，前端轮询到版本 DTO。 */
async function commitSftp(datasetId: string): Promise<void> {
  const projectId = effectiveProjectId.value
  if (!projectId) return
  uploadStatusText.value = t('training_core.datasetUpload.sftp.indexing', '正在整理已上传文件')
  const resp = await apiCall<UploadTicket | UploadOperation>(c => c.post(
    trainingEndpoints.datasets.sftpCommit(projectId, datasetId),
    {
      version: form.value.version.trim(),
      branch_id: props.branchId || undefined,
    },
  ), { silent: true })
  const completed = await awaitUploadOperation(resp, datasetId)
  const result = asRecord(completed)
  emit('committed', {
    ...result,
    dataset_id: datasetId,
    index_expected_files: Number(result.files_count || 0),
  })
}
</script>

<style scoped>
.dataset-upload {
  border-radius: 8px;
}

.dataset-upload__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 10px 18px;
  overflow: visible;
  white-space: normal;
}

.dataset-upload__title-wrap {
  display: flex;
  flex: 1 1 auto;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.dataset-upload__close {
  flex: 0 0 auto;
  margin-inline-start: auto;
}

.dataset-upload__header-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 28px;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
}

.dataset-upload__title {
  min-width: 0;
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
  letter-spacing: 0;
}

.dataset-upload__body {
  display: grid;
  gap: 14px;
  padding: 16px 18px;
}

.dataset-upload__fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-items: start;
  gap: 14px;
}

.dataset-upload__fields--single {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
}

.dataset-upload__field {
  display: grid;
  grid-template-rows: auto auto;
  align-content: start;
  gap: 6px;
  min-width: 0;
}

.dataset-upload__field :deep(.v-input) {
  align-self: start;
}

.dataset-upload__field label {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
}

.dataset-upload__field label span {
  margin-left: 3px;
  color: rgb(var(--v-theme-error));
}

.dataset-upload__dataset-name {
  display: flex;
  align-items: center;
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

.dataset-upload__section {
  display: grid;
  gap: 12px;
}

.dataset-upload__section-title {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 0.875rem;
  font-weight: 700;
  line-height: 1.35;
}

.dataset-upload__method-toggle {
  width: 100%;
}

.dataset-upload__method-toggle,
.dataset-upload__source-toggle {
  border-radius: var(--sm-radius, 8px) !important;
}

.dataset-upload :deep(.v-btn-group > .v-btn) {
  border-radius: 0 !important;
}

.dataset-upload :deep(.v-btn-group--horizontal > .v-btn:first-child) {
  border-start-start-radius: inherit !important;
  border-end-start-radius: inherit !important;
}

.dataset-upload :deep(.v-btn-group--horizontal > .v-btn:last-child) {
  border-start-end-radius: inherit !important;
  border-end-end-radius: inherit !important;
}

.dataset-upload__method-toggle :deep(.v-btn) {
  flex: 1 1 0;
  min-width: 0;
}

.dataset-upload__web {
  display: grid;
  gap: 16px;
  padding: 0;
}

.dataset-upload__web-tools {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.dataset-upload__web-tools > span {
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 0.875rem;
  font-weight: 600;
}

.dataset-upload__hint {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 16px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.22);
}

.dataset-upload__dropzone {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 112px;
  padding: 16px;
  border: 1px dashed rgba(var(--v-border-color), 0.5);
  border-radius: 8px;
  cursor: pointer;
  transition: all 0.15s;
  text-align: center;
}

.dataset-upload__dropzone:hover,
.dataset-upload__dropzone--active {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.05);
}

.dataset-upload__dropzone--disabled {
  cursor: default;
  opacity: 0.72;
}

.dataset-upload__dropzone--disabled:hover {
  border-color: rgba(var(--v-border-color), 0.5);
  background: transparent;
}

.dataset-upload__selected {
  display: grid;
  gap: 8px;
  padding: 0;
}

.dataset-upload__selected-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 0.875rem;
  font-weight: 600;
}

.dataset-upload__file-list {
  display: grid;
  gap: 4px;
  max-height: 180px;
  overflow: auto;
}

.dataset-upload__file-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 12px;
  align-items: center;
  padding: 4px 8px;
  border-radius: 4px;
  background: rgba(var(--v-theme-surface-variant), 0.32);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  line-height: 1.4;
}

.dataset-upload__file-row span:first-child {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dataset-upload__credentials {
  display: grid;
  gap: 10px;
  min-width: 0;
}

.dataset-upload__destination {
  display: grid;
  gap: 8px;
  min-width: 0;
  padding: 14px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
}

.dataset-upload__credentials-heading {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 2px;
  font-size: 0.9375rem;
  font-weight: 600;
}

.dataset-upload__access {
  min-width: 0;
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
}

.dataset-upload__access summary {
  display: flex;
  min-height: 48px;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  cursor: pointer;
  font-weight: 500;
}

.dataset-upload__access summary:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: -2px;
  border-radius: 8px;
}

.dataset-upload__access-hint {
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: 0.8125rem;
  font-weight: 400;
  text-align: end;
}

.dataset-upload__access-fields,
.dataset-upload__other-fields {
  display: grid;
  gap: 8px;
  min-width: 0;
  padding: 4px 14px 14px;
}

.dataset-upload__credential-hint {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), 0.68);
  font-size: 0.8125rem;
  line-height: 1.5;
}

.dataset-upload__actions {
  min-height: 0;
  justify-content: flex-end;
  gap: 8px;
  padding: 10px 20px;
}

@media (max-width: 720px) {
  .dataset-upload__header {
    padding: 12px 16px;
  }

  .dataset-upload__body {
    gap: 20px;
    padding: 16px;
  }

  .dataset-upload__fields,
  .dataset-upload__fields--single {
    grid-template-columns: 1fr;
  }

  .dataset-upload__web {
    padding: 0;
  }

  .dataset-upload__web-tools {
    align-items: stretch;
    flex-direction: column;
  }

  .dataset-upload__web-tools :deep(.v-btn-toggle) {
    width: 100%;
  }

  .dataset-upload__web-tools :deep(.v-btn) {
    flex: 1 1 0;
  }

  .dataset-upload__destination {
    padding-inline: 12px;
  }

  .dataset-upload__access summary {
    align-items: flex-start;
    flex-direction: column;
    justify-content: center;
    gap: 2px;
  }

  .dataset-upload__access-hint {
    text-align: start;
  }

  .dataset-upload__actions {
    flex-wrap: wrap;
    padding: 10px 16px;
  }

  .dataset-upload__actions :deep(.v-btn) {
    min-height: 40px;
  }
}
</style>
