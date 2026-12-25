const STYLE_ID = 'training-core-presentation-v1'

const trainingPagesSelector =
  '.training-projects,.training-project-detail,.training-code-manager,.training-job-submit,.training-experiment-detail,.training-job-detail,.training-envpresets,.training-datasets,.dataset-detail,.dataset-resource-explorer,.dataset-compare,.dataset-profile-panel,.dataset-schema-panel,.dataset-quality-rules,.dataset-slice-manager,.training-lineage-graph,.training-user-pools,.training-user-quota,.training-gpu-pools,.training-queue-view,.training-alerts,.training-run-list,.training-run-detail,.tracking-sdk-guide,.training-run-search,.training-reports,.training-model-registry,.training-hpo,.training-pipeline-list,.training-pipeline-editor,.training-pipeline-run-detail'

const trainingPresentationCss = `
.sm-page:has(:is(${trainingPagesSelector})) > .sm-page__header { display: none; }
.sm-page:has(:is(${trainingPagesSelector})) > .plugin-page__content { padding-top: 0; }
.app-main-content :is(${trainingPagesSelector}) {
  --training-surface-border: rgba(var(--v-border-color), var(--sm-card-border-opacity, .14));
  --training-surface-radius: var(--sm-radius, 10px);
  width: min(var(--sm-page-max-width, 1600px), 100%);
  min-width: 0;
  margin-inline: auto;
}
.app-main-content :is(${trainingPagesSelector}) .v-card {
  border-color: var(--training-surface-border);
  border-radius: var(--training-surface-radius);
  box-shadow: var(--sm-shadow, none);
}
/* 覆盖宿主整屏拉伸高度：数据少时紧凑贴合内容，数据多时在视口上限内滚动并保持表头/分页固定 */
.app-main-content :is(${trainingPagesSelector}) .sm-list-table--page,
.app-main-content :is(${trainingPagesSelector}) .sm-list-table--page-frame {
  block-size: auto !important;
  max-block-size: var(--sm-page-table-height, calc(100dvh - 240px));
  min-block-size: 0;
}
.app-main-content :is(${trainingPagesSelector}) .sm-list-table--page > .v-table__wrapper,
.app-main-content :is(${trainingPagesSelector}) .sm-list-table--page-frame > .sm-page-table__body,
.app-main-content :is(${trainingPagesSelector}) .sm-page-table__body.v-table > .v-table__wrapper,
.app-main-content :is(${trainingPagesSelector}) .sm-page-table__body > .v-table > .v-table__wrapper {
  flex: 0 1 auto !important;
}
.app-main-content :is(${trainingPagesSelector}) .sm-page-table__body.v-table,
.app-main-content :is(${trainingPagesSelector}) .sm-page-table__body > .v-table {
  block-size: auto !important;
}
.app-main-content :is(${trainingPagesSelector}) .v-data-table thead th,
.app-main-content :is(${trainingPagesSelector}) .v-table thead th {
  height: 40px;
  color: rgba(var(--v-theme-on-surface), .66);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.01em;
}
.app-main-content :is(${trainingPagesSelector}) .v-data-table-footer {
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
  padding: 6px 12px;
  min-height: 44px;
}
.app-main-content :is(${trainingPagesSelector}) .v-field { border-radius: var(--sm-radius, 8px); }
.app-main-content :is(${trainingPagesSelector}) .v-data-table tbody tr:hover,
.app-main-content :is(${trainingPagesSelector}) .v-table tbody tr:hover { background: rgba(var(--v-theme-primary), .035); }
.app-main-content :is(${trainingPagesSelector}) .training-view-toggle {
  height: 32px !important;
  border-color: rgba(var(--v-border-color), 0.24) !important;
  background: rgb(var(--v-theme-surface));
}
.app-main-content :is(${trainingPagesSelector}) .training-view-toggle .v-btn {
  min-width: 34px !important;
  height: 30px !important;
  padding-inline: 8px !important;
}
.app-main-content :is(${trainingPagesSelector}) .training-batch-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding: 8px 14px;
  margin-bottom: 10px;
  border: 1px solid rgba(var(--v-theme-primary), 0.24);
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), 0.06);
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
}
.app-main-content :is(${trainingPagesSelector}) .training-batch-bar__left,
.app-main-content :is(${trainingPagesSelector}) .training-batch-bar__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.app-main-content :is(${trainingPagesSelector}) .training-batch-bar__count {
  font-weight: 600;
  color: rgb(var(--v-theme-primary));
  font-variant-numeric: tabular-nums;
}
.app-main-content :is(${trainingPagesSelector}) .training-danger-icon {
  color: rgba(var(--v-theme-on-surface), 0.56) !important;
  transition: color 150ms ease, background-color 150ms ease;
}
.app-main-content :is(${trainingPagesSelector}) .training-danger-icon:hover,
.app-main-content :is(${trainingPagesSelector}) .training-danger-icon:focus-visible {
  color: rgb(var(--v-theme-error)) !important;
  background: rgba(var(--v-theme-error), 0.08) !important;
}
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
