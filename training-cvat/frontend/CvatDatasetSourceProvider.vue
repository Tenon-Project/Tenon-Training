<script setup lang="ts">
import { computed, onBeforeUnmount, watch } from 'vue'
import { useCvatApi } from './composables/useCvatApi.ts'
import { cvatEndpoints } from './composables/cvatEndpoints.ts'
import { cvatTemplateLabel } from './composables/cvatImportPresentation.ts'
import { useCvatI18n } from './composables/useCvatI18n.ts'

const props = defineProps<{ projectId: string; datasetId: string; versionId: string }>()
const emit = defineEmits<{ source: [value: Record<string, unknown> | null, scope: string] }>()
const { apiCall, hasPermission } = useCvatApi()
const { t } = useCvatI18n()
const scope = computed(() => [props.projectId, props.datasetId, props.versionId].join(':'))
let sequence = 0
watch(scope, async current => {
  const token = ++sequence
  emit('source', null, current)
  if (!props.projectId || !props.datasetId || !props.versionId || !hasPermission('plugin.training-cvat.import.read')) return
  try {
    const response = await apiCall<Record<string, unknown>>(client => client.get(cvatEndpoints.datasetImportSource(props.projectId, props.datasetId, props.versionId)), true)
    if (token === sequence && current === scope.value) {
      if (response?.provider === 'cvat') {
        response.provider_label = 'CVAT'
        response.resource_label = response.source_kind === 'task' ? 'Task' : 'Project'
        if (typeof response.template_id === 'string') response.template_name = cvatTemplateLabel(response.template_id, t)
        if (typeof response.source_name === 'string' && response.source_name.toLowerCase() === ('CVAT ' + response.source_kind + ' ' + response.source_id).toLowerCase()) response.source_name = ''
      }
      emit('source', response?.provider === 'cvat' ? response : null, current)
    }
  } catch { /* A missing or inaccessible source must not expose connector data. */ }
}, { immediate: true })
onBeforeUnmount(() => { ++sequence })
</script>
<template><span v-if="false" /></template>
