import type { ClusterCapacitySnapshot } from '../types/jobResources.ts'
import { parseCodeSnapshotList, parseTrainingSecretList, type CodeSnapshot, type TrainingSecret } from './codeDeliveryParsers.ts'

export interface PipelineEditorOption {
  id: string
  label: string
}

interface PipelinePresetOption extends PipelineEditorOption {}

interface PipelineVersionOption extends PipelineEditorOption {
  presetId: string
}

interface PipelineDatasetOption extends PipelineEditorOption {
  datasetId: string
}

type UnknownRecord = Record<string, unknown>

function asRecord(value: unknown, label: string): UnknownRecord {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error(`${label} 响应格式非法`)
  return value as UnknownRecord
}

function asString(value: unknown, label: string): string {
  if (typeof value !== 'string') throw new Error(`${label} 字段格式非法`)
  return value
}

function asList(value: unknown, label: string): unknown[] {
  const response = asRecord(value, label)
  const allowed = new Set(['list', 'maxPage', 'currentPage', 'total', 'page', 'pageSize', 'project_name'])
  if (Object.keys(response).some(key => !allowed.has(key)) || !Array.isArray(response.list)) {
    throw new Error(`${label} 列表格式非法`)
  }
  return response.list
}

export function parseProjectName(value: unknown): string {
  return asString(asRecord(value, '项目').name, '项目名称')
}

export function parsePipelinePresetList(value: unknown): PipelinePresetOption[] {
  return asList(value, '环境预设').map((raw, index) => {
    const item = asRecord(raw, `环境预设[${index}]`)
    const allowed = new Set([
      'id', 'project_id', 'name', 'archived', 'kind', 'latest_version', 'latest_version_at',
      'created_at', 'version_count', 'job_count', 'latest_cuda_version', 'latest_python_version', 'latest_docker_image',
      'latest_framework', 'latest_image_source_type', 'latest_image_name', 'latest_image_tag',
      'latest_description', 'latest_environment_variable_names',
    ])
    if (Object.keys(item).some(key => !allowed.has(key))) throw new Error(`环境预设[${index}]包含未知字段`)
    const id = asString(item.id, `环境预设[${index}].id`)
    const name = asString(item.name, `环境预设[${index}].name`).trim()
    return { id, label: name || id }
  })
}

export function parsePipelinePresetVersionList(value: unknown, preset: PipelinePresetOption): PipelineVersionOption[] {
  return asList(value, '环境预设版本').map((raw, index) => {
    const item = asRecord(raw, `环境预设版本[${index}]`)
    const allowed = new Set(['id', 'preset_id', 'project_id', 'version', 'kind', 'spec_json', 'created_by_id', 'created_at', 'wheelhouse'])
    if (Object.keys(item).some(key => !allowed.has(key))) throw new Error(`环境预设版本[${index}]包含未知字段`)
    const id = asString(item.id, `环境预设版本[${index}].id`)
    const version = String(item.version ?? '').trim()
    return { id, presetId: preset.id, label: `${preset.label} · ${version ? `v${version}` : '—'}` }
  })
}

export function parsePipelineDatasetList(value: unknown): PipelineDatasetOption[] {
  return asList(value, '数据集').map((raw, index) => {
    const item = asRecord(raw, `数据集[${index}]`)
    const allowed = new Set([
      'id', 'project_id', 'name', 'archived', 'created_at', 'updated_at', 'default_branch_name',
      'latest_version_id', 'latest_version', 'version_count', 'latest_file_count', 'latest_size_bytes',
      'latest_source_uri', 'referenced_job_count', 'governance',
    ])
    if (Object.keys(item).some(key => !allowed.has(key))) throw new Error(`数据集[${index}]包含未知字段`)
    return {
      id: asString(item.id, `数据集[${index}].id`),
      datasetId: asString(item.id, `数据集[${index}].id`),
      label: asString(item.name, `数据集[${index}].name`) || '—',
    }
  })
}

export function parsePipelineDatasetVersionList(value: unknown, dataset: PipelineDatasetOption): PipelineEditorOption[] {
  return asList(value, '数据集版本').map((raw, index) => {
    const item = asRecord(raw, `数据集版本[${index}]`)
    const allowed = new Set([
      'id', 'dataset_id', 'branch_id', 'version', 'content_hash', 'manifest_object_key', 'total_size_bytes',
      'project_id', 'source_uri', 'parent_version_id', 'created_by_id', 'created_by_name', 'created_at', 'file_count', 'sample_count',
    ])
    if (Object.keys(item).some(key => !allowed.has(key))) throw new Error(`数据集版本[${index}]包含未知字段`)
    const id = asString(item.id, `数据集版本[${index}].id`)
    const version = String(item.version ?? '').trim()
    return { id, label: `${dataset.label} / ${version || '—'}` }
  })
}

export function parsePipelineCodeSnapshotList(value: unknown): PipelineEditorOption[] {
  return parseCodeSnapshotList(value)
    .filter((snapshot: CodeSnapshot) => snapshot.status === 'ready')
    .map(snapshot => ({
      id: snapshot.id,
      label: `${snapshot.source_kind === 'git' ? 'Git' : '上传'} / ${snapshot.ref || 'Ready'}`,
    }))
}

export function parsePipelineSecretList(value: unknown): PipelineEditorOption[] {
  return parseTrainingSecretList(value)
    .filter((secret: TrainingSecret) => !secret.revoked_at)
    .map(secret => ({ id: secret.name, label: secret.name }))
}

export function parsePipelineCapacity(value: unknown): ClusterCapacitySnapshot {
  const item = asRecord(value, 'GPU 容量')
  const allowed = new Set([
    'total_gpus_by_vendor', 'free_gpus_by_vendor', 'total_gpus', 'free_gpus_total',
    'max_free_gpus_per_node', 'by_node',
  ])
  if (Object.keys(item).some(key => !allowed.has(key))) throw new Error('GPU 容量包含未知字段')
  const parseNumberMap = (raw: unknown): Record<string, number> => {
    const record = asRecord(raw, 'GPU 厂商容量')
    const result: Record<string, number> = {}
    for (const [key, value] of Object.entries(record)) {
      if (typeof value !== 'number' || !Number.isFinite(value)) throw new Error('GPU 厂商容量无效')
      result[key] = value
    }
    return result
  }
  if (!Array.isArray(item.by_node)) throw new Error('节点容量无效')
  return {
    total_gpus_by_vendor: parseNumberMap(item.total_gpus_by_vendor),
    free_gpus_by_vendor: parseNumberMap(item.free_gpus_by_vendor),
    total_gpus: typeof item.total_gpus === 'number' ? item.total_gpus : 0,
    free_gpus_total: typeof item.free_gpus_total === 'number' ? item.free_gpus_total : 0,
    by_node: [],
  }
}

export type { PipelineDatasetOption, PipelinePresetOption, PipelineVersionOption }
