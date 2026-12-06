export interface RuntimeRelease {
  id: string
  name: string
  version: number
  image_digest?: string
  extension_digest?: string
  architectures_json: string[]
  runtime_defaults_json?: Record<string, unknown>
  template_definition_json?: RuntimeTemplateDefinition
  config_schema_version?: number
  volume_schema_version?: number
  min_gateway_version?: string
  min_agent_version?: string
  min_protocol_version?: number
  sbom_ref?: string
  signature_ref?: string
  release_key_id?: string
  attestation_hash?: string | null
  rollout_state: 'draft' | 'canary' | 'active' | 'deprecated' | 'blocked'
  vulnerability_state: string
  verified_at: string | null
  canary_percent?: number
  rollback_target_id: string | null
  block_reason?: string
  blocked_at?: string | null
  published_at?: string | null
  created_at?: string | null
  updated_at?: string | null
  repository_version?: number
}

export interface RuntimeTemplateDefinition {
  lifecycle?: 'persistent' | 'ephemeral'
  startup_command?: string
  health_check_path?: string
  editor?: string
  code_repository_integration?: boolean
}

export interface RuntimePoolOption {
  id: string
  name: string
  target_kind: 'panel_local' | 'dedicated_hosts' | 'node_group' | 'fixed_node'
  storage_mode: 'node_local' | 'shared'
  architectures: string[]
  health: string
  draining: boolean
  available: boolean
}

export interface RuntimeReleaseDetail {
  release: RuntimeRelease
  history: RuntimeRelease[]
}

const RELEASE_FIELDS = new Set([
  'id', 'name', 'version', 'image_digest', 'extension_digest', 'architectures_json',
  'runtime_defaults_json', 'config_schema_version', 'volume_schema_version',
  'template_definition_json',
  'min_gateway_version', 'min_agent_version', 'min_protocol_version', 'sbom_ref',
  'signature_ref', 'release_key_id', 'attestation_hash', 'verified_at', 'vulnerability_state',
  'rollout_state', 'canary_percent', 'rollback_target_id', 'block_reason', 'blocked_at',
  'published_at', 'created_at', 'updated_at', 'repository_version', 'idempotency_key',
])

const POOL_FIELDS = new Set([
  'id', 'name', 'target_kind', 'storage_mode', 'architectures', 'health', 'draining', 'available',
])

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === 'string'
}

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value)
    && value.length > 0
    && value.every(item => typeof item === 'string' && item.length > 0)
}

function isRuntimeTemplateDefinition(value: unknown): value is RuntimeTemplateDefinition {
  if (!isRecord(value)) return false
  if (Object.keys(value).length === 0) return true
  return (
    Object.keys(value).length === 5
    && (value.lifecycle === 'persistent' || value.lifecycle === 'ephemeral')
    && typeof value.startup_command === 'string'
    && value.startup_command.trim().length > 0
    && value.startup_command.length <= 512
    && typeof value.health_check_path === 'string'
    && value.health_check_path.startsWith('/')
    && value.health_check_path.length <= 256
    && typeof value.editor === 'string'
    && /^[a-z][a-z0-9._-]{0,63}$/.test(value.editor)
    && typeof value.code_repository_integration === 'boolean'
  )
}

function hasOnlyFields(value: Record<string, unknown>, fields: Set<string>): boolean {
  return Object.keys(value).every(key => fields.has(key))
}

function isRuntimeRelease(value: unknown): value is RuntimeRelease {
  if (!isRecord(value) || !hasOnlyFields(value, RELEASE_FIELDS)) return false
  const states = new Set<RuntimeRelease['rollout_state']>([
    'draft',
    'canary',
    'active',
    'deprecated',
    'blocked',
  ])
  const architectures = value.architectures_json
  const defaults = value.runtime_defaults_json
  return (
    typeof value.id === 'string'
    && value.id.length > 0
    && typeof value.name === 'string'
    && value.name.length > 0
    && typeof value.version === 'number'
    && Number.isInteger(value.version)
    && value.version > 0
    && isStringArray(architectures)
    && (value.image_digest === undefined || typeof value.image_digest === 'string')
    && (value.extension_digest === undefined || typeof value.extension_digest === 'string')
    && (defaults === undefined || isRecord(defaults))
    && (value.template_definition_json === undefined || isRuntimeTemplateDefinition(value.template_definition_json))
    && (value.config_schema_version === undefined || (typeof value.config_schema_version === 'number' && Number.isInteger(value.config_schema_version)))
    && (value.volume_schema_version === undefined || (typeof value.volume_schema_version === 'number' && Number.isInteger(value.volume_schema_version)))
    && (value.min_gateway_version === undefined || typeof value.min_gateway_version === 'string')
    && (value.min_agent_version === undefined || typeof value.min_agent_version === 'string')
    && (value.min_protocol_version === undefined || (typeof value.min_protocol_version === 'number' && Number.isInteger(value.min_protocol_version)))
    && (value.sbom_ref === undefined || typeof value.sbom_ref === 'string')
    && (value.signature_ref === undefined || typeof value.signature_ref === 'string')
    && (value.release_key_id === undefined || typeof value.release_key_id === 'string')
    && (value.attestation_hash === undefined || isNullableString(value.attestation_hash))
    && typeof value.rollout_state === 'string'
    && states.has(value.rollout_state as RuntimeRelease['rollout_state'])
    && typeof value.vulnerability_state === 'string'
    && isNullableString(value.verified_at)
    && (value.canary_percent === undefined || (typeof value.canary_percent === 'number' && Number.isInteger(value.canary_percent) && value.canary_percent >= 0))
    && isNullableString(value.rollback_target_id)
    && (value.block_reason === undefined || typeof value.block_reason === 'string')
    && (value.blocked_at === undefined || isNullableString(value.blocked_at))
    && (value.published_at === undefined || isNullableString(value.published_at))
    && (value.created_at === undefined || isNullableString(value.created_at))
    && (value.updated_at === undefined || isNullableString(value.updated_at))
    && (value.repository_version === undefined || (typeof value.repository_version === 'number' && Number.isInteger(value.repository_version) && value.repository_version > 0))
    && (value.idempotency_key === undefined || isNullableString(value.idempotency_key))
  )
}

function isRuntimePool(value: unknown): value is RuntimePoolOption {
  if (!isRecord(value) || !hasOnlyFields(value, POOL_FIELDS)) return false
  const targetKinds = new Set<RuntimePoolOption['target_kind']>([
    'panel_local', 'dedicated_hosts', 'node_group', 'fixed_node',
  ])
  const storageModes = new Set<RuntimePoolOption['storage_mode']>(['node_local', 'shared'])
  return (
    typeof value.id === 'string'
    && value.id.length > 0
    && typeof value.name === 'string'
    && value.name.length > 0
    && typeof value.target_kind === 'string'
    && targetKinds.has(value.target_kind as RuntimePoolOption['target_kind'])
    && typeof value.storage_mode === 'string'
    && storageModes.has(value.storage_mode as RuntimePoolOption['storage_mode'])
    && isStringArray(value.architectures)
    && typeof value.health === 'string'
    && typeof value.draining === 'boolean'
    && typeof value.available === 'boolean'
  )
}

export function parseRuntimeReleaseList(value: unknown): RuntimeRelease[] | null {
  if (!isRecord(value) || !Array.isArray(value.items)) return null
  if (!value.items.every(isRuntimeRelease)) return null
  return value.items
}

export function parseRuntimeReleaseDetail(value: unknown): RuntimeReleaseDetail | null {
  if (!isRecord(value) || !isRuntimeRelease(value.release) || !Array.isArray(value.history)) return null
  if (!value.history.every(isRuntimeRelease)) return null
  return { release: value.release, history: value.history }
}

export function parseRuntimePoolCatalog(value: unknown): RuntimePoolOption[] | null {
  if (!isRecord(value) || !Array.isArray(value.items)) return null
  if (!value.items.every(isRuntimePool)) return null
  return value.items
}
