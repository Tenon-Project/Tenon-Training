<template>
  <div class="project-settings" :class="{ 'project-settings--single': groups.length === 1 }">
    <div class="project-settings__layout">
    <nav v-if="groups.length > 1" class="project-settings__navigation" :aria-label="t('training_core.projectDetail.settings.navigation')">
      <v-list class="project-settings__desktop-nav" density="comfortable" bg-color="transparent">
        <v-list-item v-for="group in groups" :key="group.value" :active="selected === group.value" :disabled="changing || loading || !projectReadable" :prepend-icon="group.icon" :title="group.title" color="primary" rounded="lg" @click="choose(group.value)" />
      </v-list>
      <v-select class="project-settings__mobile-nav" :model-value="selected" :items="groups" item-title="title" item-value="value" :label="t('training_core.projectDetail.settings.navigation')" :disabled="changing || loading || !projectReadable" variant="outlined" density="comfortable" hide-details @update:model-value="choose" />
    </nav>
    <div class="project-settings__content">
      <v-progress-linear v-if="loading" indeterminate color="primary" :aria-label="t('training_core.common.loading')" />
      <template v-else>
      <div v-show="selected === 'resources'" class="project-settings__form">
        <ProjectResourcePoolSettings v-if="canManageResourcePool && !resourceFormIntegrated" :project-id="projectId" :ready="projectReadable && canManageResourcePool" :active="active && selected === 'resources'" :binding="resourcePoolBinding" @updated="emit('resourcePoolUpdated', $event)" />
        <slot name="resources" :active="active && projectReadable && selected === 'resources'" />
      </div>
      <div v-show="selected === 'notifications'" class="project-settings__form">
        <ProjectNotificationPreferences :project-id="projectId" :ready="projectReadable" :active="active && selected === 'notifications'" @dirty="notificationDirty = $event" />
      </div>
      <div v-show="selected === 'integrations'" class="project-settings__integrations">
        <ProjectWebhookSettings v-if="canManageWebhooks" :project-id="projectId" :ready="projectReadable && canManageWebhooks" :active="active && selected === 'integrations'" />
        <v-divider v-if="canManageWebhooks && canReadSecrets" class="my-0" />
        <ProjectSecretSettings v-if="canReadSecrets" :project-id="projectId" :ready="projectReadable && canReadSecrets" :can-manage="projectReadable && canWriteSecrets" :active="active && selected === 'integrations'" />
      </div>
        <component
          v-for="extension in activeExtensions" :key="`${projectId}:${extension.value}`"
          :is="extension.component" :project-id="projectId"
          :active="active" embedded
        />
      </template>
    </div>
    </div>
  </div>
</template>
<script setup lang="ts">
import { computed, inject, onUnmounted, ref, shallowRef, watch, type Component } from 'vue'
import { useRoute, useRouter, type RouteLocationNormalized } from 'vue-router'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import type { ProjectResourcePoolBinding } from '../composables/projectResourcePool.ts'
import ProjectResourcePoolSettings from './ProjectResourcePoolSettings.vue'
import ProjectNotificationPreferences from './ProjectNotificationPreferences.vue'
import ProjectWebhookSettings from './ProjectWebhookSettings.vue'
import ProjectSecretSettings from './ProjectSecretSettings.vue'
import { readComponentMeta, type PluginComponentLoaderHost } from '../utils/importComponents.ts'
type SettingsGroup = string
const props = defineProps<{ projectId: string; projectReadable: boolean; loading: boolean; active: boolean; canManageResourcePool: boolean; resourcePoolBinding: ProjectResourcePoolBinding | null; canManageWebhooks: boolean; canReadSecrets: boolean; canWriteSecrets: boolean; canReadResourceSettings?: boolean; resourceFormIntegrated?: boolean; resourceDirty?: boolean; resourceSaving?: boolean }>()
type NavigationAction = (current: () => boolean, authorize: (path: string) => void) => Promise<void>
const emit = defineEmits<{ resourcePoolUpdated: [ProjectResourcePoolBinding | null]; navigationGuard: [(action: NavigationAction) => Promise<void>] }>()
const { t } = useTrainingI18n(), { confirm, hasPermission } = useTrainingApi(), route = useRoute(), router = useRouter()
interface SettingsExtension { value: string; title: string; icon: string; permission: string; component: Component }
const extensionHost = inject<PluginComponentLoaderHost | null>('pluginFrontendHost', null)
const extensions = shallowRef<SettingsExtension[]>([])
let extensionGeneration = 0
const visibleExtensions = computed(() => extensions.value.filter(item => !item.permission || hasPermission(item.permission)))
async function loadExtensions(): Promise<void> {
  const generation = ++extensionGeneration
  extensions.value = []
  if (!props.projectReadable || props.loading || !props.active || !extensionHost?.listComponents || !extensionHost.loadComponent) return
  const catalog = await extensionHost.listComponents('widget').catch(() => null)
  if (!Array.isArray(catalog) || generation !== extensionGeneration) return
  const result: SettingsExtension[] = []
  for (const item of catalog) {
    const meta = readComponentMeta(item)
    const group = meta?.props?.training_project_settings_group
    if (!meta || typeof group !== 'string' || !/^[a-z][a-z0-9-]{1,63}$/.test(group)
        || ['resources', 'notifications', 'integrations'].includes(group)
        || result.some(extension => extension.value === group)) continue
    const permission = typeof meta.required_permission === 'string' ? meta.required_permission : ''
    if (!permission || !hasPermission(permission)) continue
    const title = meta.props?.training_project_settings_label
    const icon = meta.props?.training_project_settings_icon
    if (typeof title !== 'string' || !title.trim()) continue
    const component = await extensionHost.loadComponent(meta.plugin_id!, meta.entry_file!, meta).catch(() => null)
    if (generation !== extensionGeneration) return
    if (component) result.push({ value: group, title: title.trim(), icon: typeof icon === 'string' ? icon : 'mdi-puzzle-outline', permission, component })
  }
  extensions.value = result
}
watch([() => props.projectId, () => props.projectReadable, () => props.loading, () => props.active], () => { void loadExtensions() }, { immediate: true, flush: 'sync' })
onUnmounted(() => { extensionGeneration++ })

const groups = computed(() => [
  ...(props.canManageResourcePool || props.canReadResourceSettings ? [{ value: 'resources' as const, icon: 'mdi-server-outline', title: t('training_core.projectDetail.settings.resources') }] : []),
  { value: 'notifications' as const, icon: 'mdi-bell-outline', title: t('training_core.projectDetail.settings.notifications') },
  ...(props.canManageWebhooks || props.canReadSecrets ? [{ value: 'integrations' as const, icon: 'mdi-connection', title: t('training_core.projectDetail.settings.integrations') }] : []),
  ...visibleExtensions.value.map(({ value, title, icon }) => ({ value, title, icon })),
])
function resolve(value: unknown): SettingsGroup { return typeof value === 'string' && groups.value.some(group => group.value === value) ? value as SettingsGroup : 'notifications' }
const selected = ref<SettingsGroup>(resolve(route.query.settingsGroup)), changing = ref(false)
const activeExtensions = computed(() => props.active && props.projectReadable ? visibleExtensions.value.filter(item => item.value === selected.value) : [])
const notificationDirty = ref(false)
let contextGeneration = 0, decisionSerial = 0, destroyed = false, pendingDecision: Promise<boolean> | null = null
let authorizedPath: string | null = null, actionPending = false
watch([() => props.projectId, () => props.projectReadable, () => props.loading, () => props.active, () => props.canManageResourcePool, () => props.canManageWebhooks, () => props.canReadSecrets], () => { contextGeneration++; decisionSerial++; authorizedPath = null }, { flush: 'sync' })
watch([() => route.path, () => route.query.tab, () => route.query.settingsGroup], () => { contextGeneration++; decisionSerial++; authorizedPath = null }, { flush: 'sync' })
onUnmounted(() => { destroyed = true; contextGeneration++; decisionSerial++ })
async function allowNavigation(to: RouteLocationNormalized, from: RouteLocationNormalized): Promise<boolean> {
  if (authorizedPath === to.path) { authorizedPath = null; return true }
  const next = resolve(to.query.settingsGroup)
  const leaving = to.path !== from.path || to.query.tab !== 'settings' || next !== selected.value
  if (!leaving || !props.active || !props.projectReadable || props.loading) return true
  if (selected.value === 'resources' && props.resourceSaving) return false
  const dirty = selected.value === 'notifications' ? notificationDirty.value : selected.value === 'resources' && props.resourceDirty
  if (!dirty) return true
  const generation = contextGeneration, serial = ++decisionSerial
  if (!pendingDecision) pendingDecision = confirm(t('training_core.projectDetail.settings.unsavedTitle'), t('training_core.projectDetail.settings.unsavedDescription'), 'warning')
  const decision = pendingDecision
  try { const accepted = await decision; return accepted && !destroyed && generation === contextGeneration && serial === decisionSerial && props.active && props.projectReadable && !props.loading }
  finally { if (pendingDecision === decision) pendingDecision = null }
}
const removeNavigationGuard = router.beforeEach(allowNavigation)
onUnmounted(removeNavigationGuard)
emit('navigationGuard', async action => {
  if (destroyed || actionPending || !props.active || !props.projectReadable || props.loading) return
  actionPending = true
  const generation = contextGeneration, from = route
  const current = () => !destroyed && generation === contextGeneration && props.active && props.projectReadable && !props.loading
  try {
    if (!await allowNavigation({ ...from, path: '' }, from) || !current()) return
    await action(current, path => { if (current()) authorizedPath = path })
  } finally { authorizedPath = null; actionPending = false }
})
async function choose(value: unknown): Promise<void> {
  const next = resolve(value)
  if (changing.value || next === selected.value || !props.projectReadable || !props.active || props.loading || destroyed) return
  changing.value = true
  try {
    if (!groups.value.some(group => group.value === next)) return
    await router.push({ query: { ...route.query, tab: 'settings', settingsGroup: next } })
  } finally { changing.value = false }
}
watch([() => route.query.settingsGroup, () => props.projectId, groups], () => { selected.value = resolve(route.query.settingsGroup) }, { flush: 'sync' })
</script>
<style scoped>
.project-settings { container: project-settings / inline-size; }
.project-settings__layout { display: grid; grid-template-columns: 220px minmax(0, 1fr); align-items: stretch; min-height: 340px; }
.project-settings--single .project-settings__layout { grid-template-columns: minmax(0, 1fr); }
.project-settings__navigation {
  min-width: 0;
  padding: 14px 12px;
  border-right: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
}
.project-settings__desktop-nav { padding: 0; }
.project-settings__desktop-nav :deep(.v-list-item) {
  min-height: 38px;
  margin-bottom: 4px;
  border-radius: 7px;
}
.project-settings__desktop-nav :deep(.v-list-item-title) { font-size: 13.5px; font-weight: 500; }
.project-settings__desktop-nav :deep(.v-list-item--active .v-list-item-title) { font-weight: 650; }
.project-settings__desktop-nav :deep(.v-list-item__prepend > .v-icon) { margin-inline-end: 12px; font-size: 18px; }
.project-settings__mobile-nav { display: none; }
.project-settings__content { min-width: 0; padding: 20px 24px; }
.project-settings__form { width: 100%; min-width: 0; }
.project-settings__integrations { min-width: 0; display: grid; gap: 24px; }
.project-settings :deep(h2.text-subtitle-1) { font-size: 15px !important; font-weight: 650; }
.project-settings :deep(.v-btn) { text-transform: none; }
@container project-settings (max-width: 960px) {
  .project-settings__layout { grid-template-columns: minmax(0, 1fr); min-height: 0; }
  .project-settings__navigation {
    padding: 14px 16px;
    border-right: 0;
    border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  }
  .project-settings__desktop-nav { display: none; }
  .project-settings__mobile-nav { display: block; }
  .project-settings__content { padding: 18px 16px; }
}
@media (max-width: 599px) {
  .project-settings__content { padding: 16px; padding-block: 0; }
  .project-settings__content { padding-top: 16px; padding-bottom: 16px; }
}
</style>
