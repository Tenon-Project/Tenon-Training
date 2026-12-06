const STYLE_ID = 'training-cvat-presentation-v1'

const css = `
.sm-page:has(:is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail)) > .sm-page__header { display: none; }
.sm-page:has(:is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail)) > .plugin-page__content { padding-top: 0; }
.app-main-content :is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail) { width: min(var(--sm-page-max-width, 1600px), 100%); min-width: 0; margin-inline: auto; }
.app-main-content :is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail) .v-card { border-color: rgba(var(--v-border-color), var(--sm-card-border-opacity, .12)); border-radius: var(--sm-radius, 8px); box-shadow: var(--sm-shadow); }
.app-main-content :is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail) .v-field { border-radius: 8px; }
@media (max-width: 1100px) { .app-main-content :is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail) { padding-inline: 20px; } }
@media (max-width: 760px) { .app-main-content :is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail) { padding-inline: 16px; } .app-main-content :is(.cvat-connections,.cvat-wizard,.cvat-runs,.cvat-detail) .v-table__wrapper { overflow-x: auto; } }
`

export function useCvatPresentation(): void {
  if (typeof document === 'undefined' || document.getElementById(STYLE_ID)) return
  const style = document.createElement('style')
  style.id = STYLE_ID
  style.textContent = css
  document.head.append(style)
}
