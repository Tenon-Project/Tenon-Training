export interface InferenceProvider {
  id: string
  name: string
  protocol: string
  state: 'active' | 'disabled'
  max_concurrency: number
  base_url: string
  egress_policy: string
  timeout_seconds: number
  max_request_bytes: number
  max_response_bytes: number
  max_stream_seconds: number
  models_json: string[]
  config_revision: number
}

export interface PlatformCredential {
  id: string
  provider_id: string
  state: string
}

export interface UserCredential {
  id: string
  provider_id: string
  state: string
  version: number
}

export interface InferenceSession {
  id: string
  owner_user_id: number
  model_id: string
  credential_source: string
  state: string
}

export interface InferenceUsage {
  id: string
  owner_user_id: number
  input_tokens: number
  output_tokens: number
}

export interface ExtensionSource {
  name: string
  state: string
  version: number
}

export interface PoolMember {
  id: string
  provider_id: string
  credential_id: string
  priority: number
  max_concurrency: number
  rpm_limit: number
  tpm_limit: number
  state: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0
}

function isInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value)
}

function isNonNegativeInteger(value: unknown): value is number {
  return isInteger(value) && value >= 0
}

function isPositiveInteger(value: unknown): value is number {
  return isInteger(value) && value > 0
}

function isInferenceProvider(value: unknown): value is InferenceProvider {
  if (!isRecord(value)) return false
  const state = value.state
  return (
    isNonEmptyString(value.id)
    && isNonEmptyString(value.name)
    && isNonEmptyString(value.protocol)
    && (state === 'active' || state === 'disabled')
    && isPositiveInteger(value.max_concurrency)
    && isNonEmptyString(value.base_url)
    && isNonEmptyString(value.egress_policy)
    && isPositiveInteger(value.timeout_seconds)
    && isPositiveInteger(value.max_request_bytes)
    && isPositiveInteger(value.max_response_bytes)
    && isPositiveInteger(value.max_stream_seconds)
    && Array.isArray(value.models_json)
    && value.models_json.length > 0
    && value.models_json.every(isNonEmptyString)
    && isPositiveInteger(value.config_revision)
  )
}

function isPlatformCredential(value: unknown): value is PlatformCredential {
  return isRecord(value)
    && isNonEmptyString(value.id)
    && isNonEmptyString(value.provider_id)
    && isNonEmptyString(value.state)
}

function isUserCredential(value: unknown): value is UserCredential {
  return isRecord(value) && isPositiveInteger(value.version) && isPlatformCredential(value)
}

function isInferenceSession(value: unknown): value is InferenceSession {
  return isRecord(value)
    && isNonEmptyString(value.id)
    && isNonNegativeInteger(value.owner_user_id)
    && isNonEmptyString(value.model_id)
    && isNonEmptyString(value.credential_source)
    && isNonEmptyString(value.state)
}

function isInferenceUsage(value: unknown): value is InferenceUsage {
  return isRecord(value)
    && isNonEmptyString(value.id)
    && isNonNegativeInteger(value.owner_user_id)
    && isNonNegativeInteger(value.input_tokens)
    && isNonNegativeInteger(value.output_tokens)
}

function isExtensionSource(value: unknown): value is ExtensionSource {
  return isRecord(value)
    && isNonEmptyString(value.name)
    && isNonEmptyString(value.state)
    && isPositiveInteger(value.version)
}

function isPoolMember(value: unknown): value is PoolMember {
  return isRecord(value)
    && isNonEmptyString(value.id)
    && isNonEmptyString(value.provider_id)
    && isNonEmptyString(value.credential_id)
    && isNonNegativeInteger(value.priority)
    && isPositiveInteger(value.max_concurrency)
    && isNonNegativeInteger(value.rpm_limit)
    && isNonNegativeInteger(value.tpm_limit)
    && isNonEmptyString(value.state)
}

function parseItems<T>(value: unknown, guard: (item: unknown) => item is T): T[] | null {
  if (!isRecord(value) || !Array.isArray(value.items) || !value.items.every(guard)) return null
  return value.items
}

export function parseInferenceProviders(value: unknown): InferenceProvider[] | null {
  return parseItems(value, isInferenceProvider)
}

export function parsePlatformCredentials(value: unknown): PlatformCredential[] | null {
  return parseItems(value, isPlatformCredential)
}

export function parsePlatformCredential(value: unknown): PlatformCredential | null {
  return isPlatformCredential(value) ? value : null
}

export function parsePoolMembers(value: unknown): PoolMember[] | null {
  return parseItems(value, isPoolMember)
}

export function parseUserCredentials(value: unknown): UserCredential[] | null {
  return parseItems(value, isUserCredential)
}

export function parseInferenceSessions(value: unknown): InferenceSession[] | null {
  return parseItems(value, isInferenceSession)
}

export function parseInferenceUsage(value: unknown): InferenceUsage[] | null {
  return parseItems(value, isInferenceUsage)
}

export function parseExtensionSources(value: unknown): ExtensionSource[] | null {
  return parseItems(value, isExtensionSource)
}
