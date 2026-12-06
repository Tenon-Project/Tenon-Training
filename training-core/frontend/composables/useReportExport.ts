import { computed, onBeforeUnmount, ref, watch, type ComputedRef } from 'vue'

export interface ReportExportSource {
  title: string
  markdown: string
}

export function useReportExport(source: ComputedRef<ReportExportSource | null>) {
  const downloadUrl = ref('')
  const downloadName = computed(() => {
    const name = source.value?.title.trim().replace(/[^A-Za-z0-9._\-\u4e00-\u9fff]+/g, '-').replace(/^-+|-+$/g, '')
    return `${name || 'training-report'}.md`
  })

  function release(): void {
    if (downloadUrl.value) URL.revokeObjectURL(downloadUrl.value)
    downloadUrl.value = ''
  }

  watch(source, value => {
    release()
    if (value?.markdown) downloadUrl.value = URL.createObjectURL(new Blob([value.markdown], { type: 'text/markdown;charset=utf-8' }))
  }, { immediate: true })
  onBeforeUnmount(release)
  return { downloadUrl, downloadName }
}
