export function cvatProjectSettingsUrl(projectId: string): string {
  return `/plugins/training-core/projects/${encodeURIComponent(projectId)}?tab=settings&settingsGroup=cvat-connections`
}
