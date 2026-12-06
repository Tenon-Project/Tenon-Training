import { ref } from 'vue'
import type { useTrainingApi } from './useTrainingApi.ts'
import { trainingEndpoints } from './trainingEndpoints.ts'
import { parsePipelineValidation } from './pipelineParsers.ts'
import { sameUuid } from '../utils/uuid.ts'
import type { PipelineDraftPayload, PipelineValidationIssue, PipelineValidationResult } from '../types/pipeline.ts'

interface ValidationScope {
  pipelineId: string
  draft: PipelineDraftPayload
}

/** 对草稿做键序无关的稳定序列化，避免对象重建时键序漂移误判 scope 变更。 */
function stableFingerprint(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableFingerprint).join(',')}]`
  if (typeof value === 'object' && value !== null) {
    const entries = Object.entries(value as Record<string, unknown>).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    return `{${entries.map(([key, item]) => `${JSON.stringify(key)}:${stableFingerprint(item)}`).join(',')}}`
  }
  return JSON.stringify(value) ?? 'null'
}

export function usePipelineDraftValidation(
  apiCall: ReturnType<typeof useTrainingApi>['apiCall'],
  getScope: () => ValidationScope | null,
) {
  const errors = ref<PipelineValidationIssue[]>([])
  const warnings = ref<PipelineValidationIssue[]>([])
  const loading = ref(false)
  const failed = ref(false)
  let serial = 0
  let controller: AbortController | null = null

  function clear(): void {
    ++serial
    controller?.abort()
    controller = null
    errors.value = []
    warnings.value = []
    loading.value = false
    failed.value = false
  }

  async function validate(): Promise<PipelineValidationResult | null> {
    const scope = getScope()
    if (!scope || loading.value) return null
    const requestSerial = ++serial
    const requestController = new AbortController()
    controller = requestController
    const timeout = setTimeout(() => requestController.abort(), 15_000)
    const fingerprint = stableFingerprint(scope)
    const isCurrent = () => requestSerial === serial && fingerprint === stableFingerprint(getScope())
    loading.value = true
    failed.value = false
    errors.value = []
    warnings.value = []
    try {
      const response = await apiCall<unknown>(client => client.post(
        trainingEndpoints.pipelines.validate(scope.pipelineId), scope.draft,
        { timeout: 15_000, signal: requestController.signal },
      ), { silent: true })
      if (!isCurrent()) return null
      const result = parsePipelineValidation(response)
      if (!sameUuid(result.pipeline_id, scope.pipelineId)) {
        throw new Error('Pipeline validation scope mismatch')
      }
      errors.value = result.errors
      warnings.value = result.warnings
      return result
    } catch {
      if (isCurrent()) failed.value = true
      return null
    } finally {
      clearTimeout(timeout)
      if (controller === requestController) controller = null
      if (requestSerial === serial) loading.value = false
    }
  }

  return { errors, warnings, loading, failed, validate, clear }
}
