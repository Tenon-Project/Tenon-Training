const STYLE_ID = 'training-core-presentation-v1'

const trainingPagesSelector =
  '.training-projects,.training-project-detail,.training-code-manager,.training-job-submit,.training-experiment-detail,.training-job-detail,.training-envpresets,.training-datasets,.dataset-detail,.dataset-resource-explorer,.dataset-compare,.dataset-profile-panel,.dataset-schema-panel,.dataset-quality-rules,.dataset-slice-manager,.training-lineage-graph,.training-user-pools,.training-user-quota,.training-gpu-pools,.training-queue-view,.training-alerts,.training-run-list,.training-run-detail,.tracking-sdk-guide,.training-run-search,.training-reports,.training-model-registry,.training-hpo,.training-pipeline-list,.training-pipeline-editor,.training-pipeline-run-detail'

const trainingPresentationCss = `
.sm-page:has(:is(${trainingPagesSelector})) > .sm-page__header { display: none; }
.sm-page:has(:is(${trainingPagesSelector})) > .plugin-page__content { padding-top: 0; }
.app-main-content :is(${trainingPagesSelector}) {
  --training-surface-border: rgba(var(--v-border-color), var(--sm-card-border-opacity, .14));
  --training-surface-radius: var(--sm-radius, 8px);
  width: min(var(--sm-page-max-width, 1600px), 100%);
  min-width: 0;
  margin-inline: auto;
}
.app-main-content :is(${trainingPagesSelector}) .v-card {
  border-color: var(--training-surface-border);
  border-radius: var(--training-surface-radius);
  box-shadow: var(--sm-shadow, none);
}
.app-main-content :is(${trainingPagesSelector}) .v-data-table thead th,
.app-main-content :is(${trainingPagesSelector}) .v-table thead th {
  height: 44px;
  color: rgba(var(--v-theme-on-surface), .72);
  font-size: 12px;
  font-weight: 750;
}
.app-main-content :is(${trainingPagesSelector}) .v-field { border-radius: var(--sm-radius, 8px); }
.app-main-content :is(${trainingPagesSelector}) .v-data-table tbody tr:hover,
.app-main-content :is(${trainingPagesSelector}) .v-table tbody tr:hover { background: rgba(var(--v-theme-primary), .035); }
@media (max-width: 1100px) {
  .app-main-content :is(${trainingPagesSelector}) { padding-inline: 20px; }
}
@media (max-width: 760px) {
  .app-main-content :is(${trainingPagesSelector}) { padding-inline: 16px; }
  .app-main-content :is(${trainingPagesSelector}) .v-table__wrapper { overflow-x: auto; }
}
`

export function useTrainingPresentation(): void {
  if (typeof document === 'undefined' || document.getElementById(STYLE_ID)) return
  const style = document.createElement('style')
  style.id = STYLE_ID
  style.textContent = trainingPresentationCss
  document.head.append(style)
}
