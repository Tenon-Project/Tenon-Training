<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useEnvPresetCatalog } from '../composables/useEnvPresetCatalog.ts'
import { useEnvPresetVersions } from '../composables/useEnvPresetVersions.ts'
import { sameUuid } from '../utils/uuid.ts'

const props = defineProps<{ projectId: string; canReadEnvironment: boolean; busy: boolean }>()
const emit = defineEmits<{ selection: [value: { environment: string }]; available: [value: boolean] }>()
const { t } = useTrainingI18n()
const project = computed(() => props.canReadEnvironment ? props.projectId : '')
const page = ref(1), preset = ref(''), detailOpen = ref(false)
const search = ref(''), framework = ref(''), status = ref('all')
const catalog = useEnvPresetCatalog({ projectId: project, page, pageSize: 20, search, framework, status, selectedId: preset, detailOpen, autoOpen: () => false })
const version = useEnvPresetVersions({ projectId: project, presetId: preset, refreshKey: ref(0), canWrite: ref(false), canDelete: ref(false), changed: () => {} })
const presetOptions = computed(() => catalog.presets.value.filter(row => !row.archived))
const versionOptions = computed(() => version.versions.value.map(row => ({ id: row.id, label: t('training_core.jobSubmit.versionLabel', { version: row.version }) })))
watch([presetOptions, preset], ([rows]) => { if (preset.value && !rows.some(row => row.id === preset.value)) preset.value = '' }, { flush: 'sync' })
const selectedEnvironment = computed(() => presetOptions.value.some(row => row.id === preset.value) ? version.versions.value.find(row => row.id === version.selectedVersionId.value && sameUuid(row.project_id, props.projectId) && sameUuid(row.preset_id, preset.value))?.id ?? '' : '')
const available = computed(() => props.canReadEnvironment && !catalog.loading.value && !catalog.loadError.value && !version.loading.value && !version.loadError.value && Boolean(selectedEnvironment.value))
watch([selectedEnvironment, available], () => { emit('selection', { environment: selectedEnvironment.value }); emit('available', available.value) }, { immediate: true })
async function loadPresets(): Promise<void> { if (props.canReadEnvironment) await catalog.load() }
async function changePage(delta: number): Promise<void> { const target = page.value + delta; if (props.busy || catalog.loading.value || target < 1 || target > catalog.maxPage.value) return; preset.value = ''; page.value = target; await loadPresets() }
watch(() => [props.projectId, props.canReadEnvironment] as const, () => { page.value = 1; preset.value = ''; void loadPresets() })
onMounted(() => { void loadPresets() })
</script>
<template>
  <div class="hpo-template-resources">
    <v-alert v-if="!canReadEnvironment" type="warning" variant="tonal" density="compact">{{ t('training_core.hpo.resources.permissionRequired') }}</v-alert>
    <v-select v-model="preset" :items="presetOptions" item-title="name" item-value="id" :label="t('training_core.jobSubmit.fields.envPreset')" :loading="catalog.loading.value" :disabled="busy || !canReadEnvironment || catalog.loading.value" variant="outlined" density="comfortable" hide-details="auto" required />
    <v-alert v-if="catalog.loadError.value" type="error" variant="tonal" density="compact"><span>{{ catalog.loadError.value }}</span><v-btn variant="text" @click="loadPresets">{{ t('training_core.common.actions.retry') }}</v-btn></v-alert>
    <div v-if="catalog.maxPage.value > 1" class="d-flex ga-2"><v-btn :disabled="page <= 1 || catalog.loading.value || busy" @click="changePage(-1)">{{ t('training_core.hpo.resources.previous') }}</v-btn><v-btn :disabled="page >= catalog.maxPage.value || catalog.loading.value || busy" @click="changePage(1)">{{ t('training_core.hpo.resources.next') }}</v-btn></div>
    <v-alert v-if="canReadEnvironment && !catalog.loading.value && !catalog.loadError.value && !presetOptions.length" type="info" variant="tonal" density="compact">{{ t('training_core.hpo.resources.noEnvironment') }}</v-alert>
    <v-select v-model="version.selectedVersionId.value" :items="versionOptions" item-title="label" item-value="id" :label="t('training_core.jobSubmit.fields.version')" :loading="version.loading.value" :disabled="busy || !preset || version.loading.value" variant="outlined" density="comfortable" hide-details="auto" required />
    <v-alert v-if="preset && !version.loading.value && !version.loadError.value && !versionOptions.length" type="info" variant="tonal" density="compact">{{ t('training_core.envPresetVersions.empty') }}</v-alert>
    <v-alert v-if="version.loadError.value" type="error" variant="tonal" density="compact"><span>{{ t('training_core.hpo.resources.loadFailed') }}</span><v-btn variant="text" @click="version.load()">{{ t('training_core.common.actions.retry') }}</v-btn></v-alert>
    <v-btn v-if="version.hasMore.value" :loading="version.loading.value" :disabled="busy" variant="text" @click="version.load(true)">{{ t('training_core.hpo.resources.moreVersions') }}</v-btn>
  </div>
</template>
<style scoped>
.hpo-template-resources { display: grid; gap: 10px; min-width: 0; margin-bottom: 16px; }
</style>
