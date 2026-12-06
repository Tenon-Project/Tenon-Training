const STYLE_ID = 'training-workspace-presentation-v1'
const css = `
.sm-page:has(:is(.workspace-manager,.workspace-editor-entry,.workspace-project-selector,.workspace-ai-governance,.runtime-template-release-manager)) > .sm-page__header { display: none; }
.sm-page:has(:is(.workspace-manager,.workspace-editor-entry,.workspace-project-selector,.workspace-ai-governance,.runtime-template-release-manager)) > .plugin-page__content { padding-top: 0; }
.app-main-content :is(.workspace-manager,.workspace-editor-entry,.workspace-project-selector,.workspace-ai-governance,.runtime-template-release-manager) { width: min(var(--sm-page-max-width, 1600px), 100%); min-width: 0; margin-inline: auto; }
.app-main-content :is(.workspace-manager,.workspace-editor-entry,.workspace-project-selector,.workspace-ai-governance,.runtime-template-release-manager) .v-card { border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity, .12)); border-radius: var(--sm-radius, 8px); box-shadow: var(--sm-shadow); }
.app-main-content :is(.workspace-manager,.workspace-editor-entry,.workspace-project-selector,.workspace-ai-governance,.runtime-template-release-manager) .v-field { border-radius: 8px; }
@media (max-width: 1100px) { .app-main-content :is(.workspace-manager,.workspace-editor-entry,.workspace-project-selector,.workspace-ai-governance,.runtime-template-release-manager) { padding-inline: 20px; } }
@media (max-width: 760px) { .app-main-content :is(.workspace-manager,.workspace-editor-entry,.workspace-project-selector,.workspace-ai-governance,.runtime-template-release-manager) { padding-inline: 16px; } }
`

export function useWorkspacePresentation(): void {
  if (typeof document === 'undefined' || document.getElementById(STYLE_ID)) return
  const style = document.createElement('style')
  style.id = STYLE_ID
  style.textContent = css
  document.head.append(style)
}
