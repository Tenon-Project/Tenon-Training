import { workspaceUuid } from './workspaceUuid.ts'

const WORKSPACE_PLUGIN_PREFIX = '/api/plugins/training-workspace'

function segment(value: string | number): string {
  return encodeURIComponent(workspaceUuid(value) || String(value))
}

function path(...parts: Array<string | number>): string {
  return `${WORKSPACE_PLUGIN_PREFIX}/${parts.map(segment).join('/')}`
}

export const workspaceEndpoints = {
  environmentChanges: (): string => path('admin', 'environment', 'changes'),
  environmentDraft: (): string => path('admin', 'environment', 'draft'),
  environmentRevision: (revisionId: string): string => path('admin', 'environment', 'revisions', revisionId),
  environmentCatalog: (): string => path('admin', 'environment', 'catalog'),
  environmentRequest: (requestId: string): string => path('admin', 'environment', 'requests', requestId),
  environmentBuildLogs: (buildId: string): string => path('admin', 'environment', 'builds', buildId, 'logs'),
  environmentPreviews: (): string => path('admin', 'environment', 'previews'),
  environmentPreview: (previewId: string): string => path('admin', 'environment', 'previews', previewId),
  environmentPreviewTicket: (previewId: string): string => path('admin', 'environment', 'previews', previewId, 'ticket'),
  runtimeTemplateReleases: (): string => path('runtime-template-releases'),
  runtimeTemplateReleaseCatalog: (): string => path('runtime-template-releases', 'catalog'),
  runtimeTemplateRelease: (templateId: string): string =>
    path('runtime-template-releases', templateId),
  transitionRuntimeTemplateRelease: (templateId: string): string =>
    path('runtime-template-releases', templateId, 'transition'),
  projects: (): string => path('projects'),
  myRunningWorkspaces: (): string => path("me", "running-workspaces"),
  myWorkspaceStop: (projectId: string, workspaceId: string): string => path("me", "projects", projectId, "workspaces", workspaceId, "stop"),
  adminWorkspaces: (): string => path('admin', 'workspaces'),
  adminWorkspaceTelemetry: (): string => path('admin', 'workspaces', 'telemetry'),
  adminWorkspaceTelemetryStreamTicket: (): string =>
    path('admin', 'workspaces', 'telemetry-stream', 'ticket'),
  runtimePools: (projectId: string): string =>
    path('projects', projectId, 'runtime-pools'),
  runtimeTemplates: (projectId: string): string =>
    path('projects', projectId, 'runtime-templates'),
  scmEntry: (projectId: string): string =>
    path('projects', projectId, 'scm-entry'),
  privateEditor: (projectId: string, repositoryId?: string): string =>
    `${path('projects', projectId, 'editor')}${repositoryId ? `?repository_id=${encodeURIComponent(repositoryId)}` : ''}`,
  workspaces: (projectId: string): string =>
    path('projects', projectId, 'workspaces'),
  workspace: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId),
  operations: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'operations'),
  traffic: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'traffic'),
  diagnostics: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'diagnostics'),
  start: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'start'),
  resize: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'resize'),
  policy: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'policy'),
  stop: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'stop'),
  deleteWorkspace: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'delete'),
  privateEditorTicket: (projectId: string): string =>
    path('projects', projectId, 'editor', 'ide-ticket'),
  inferenceProviders: (): string => path('inference', 'providers'),
  inferenceProvider: (providerId: string): string => path('inference', 'providers', providerId),
  inferenceSessions: (): string => path('inference', 'sessions'),
  workspaceInferenceSessions: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'inference', 'sessions'),
  workspaceExtensions: (projectId: string, workspaceId: string): string =>
    path('projects', projectId, 'workspaces', workspaceId, 'extensions'),
  extensionCatalog: (projectId: string): string => path('projects', projectId, 'extensions', 'catalog'),
  inferenceUsage: (): string => path('inference', 'usage'),
  inferenceUserCredentials: (): string => path('inference', 'credentials'),
  inferenceUserCredential: (credentialId: string): string => path('inference', 'credentials', credentialId),
  inferencePlatformCredentials: (): string => path('inference', 'platform-credentials'),
  inferencePoolMembers: (): string => path('inference', 'pool-members'),
  inferenceProviderPoolMembers: (providerId: string): string => path('inference', 'providers', providerId, 'pool-members'),
  extensionSources: (): string => path('extensions', 'sources'),
  extensionPolicies: (): string => path('extensions', 'policies'),
}
