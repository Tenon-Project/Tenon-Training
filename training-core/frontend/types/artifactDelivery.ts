export const artifactOutputTypes = ['model', 'checkpoint', 'metric', 'archive', 'other'] as const
export type ArtifactOutputType = typeof artifactOutputTypes[number]

export interface ArtifactOutputRule {
  name: string
  path: string
  type: ArtifactOutputType
  required: boolean
  mode?: 'file' | 'files' | 'directory'
  pattern?: string
  pattern_kind?: 'glob' | 'regex'
}

export interface ArtifactInputRule {
  from_step_key: string
  output_name: string
  path: string
}

export interface ArtifactOutputResult extends ArtifactOutputRule {
  artifact_id?: string
  artifact_ids?: string[]
  member_count?: number
  matches?: { path: string; status: string; artifact_id?: string }[]
  status: 'pending' | 'uploading' | 'ready' | 'missing' | 'failed' | 'skipped'
  /** 收集失败时的宿主/节点原因，仅 failed/missing 状态存在。 */
  detail?: string
}
