const STYLE_ID = 'training-scheduler-presentation-v1'

const schedulerPresentationCss = `
.sm-page:has(.scheduler-gpu-pools) > .sm-page__header { display: none; }
.sm-page:has(.scheduler-gpu-pools) > .plugin-page__content { padding-top: 0; }
.app-main-content .scheduler-gpu-pools {
  box-sizing: border-box;
  width: min(var(--sm-page-max-width, 1600px), 100%);
  min-width: 0;
  margin-inline: auto;
}
`

export function useSchedulerPresentation(): void {
  if (typeof document === 'undefined' || document.getElementById(STYLE_ID)) return
  const style = document.createElement('style')
  style.id = STYLE_ID
  style.textContent = schedulerPresentationCss
  document.head.append(style)
}
