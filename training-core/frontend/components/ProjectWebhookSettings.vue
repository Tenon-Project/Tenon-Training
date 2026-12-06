<template>
  <section class="project-webhook-settings">
    <header class="project-webhook-settings__header">
      <div class="project-webhook-settings__title-group">
        <h2 class="text-subtitle-1">{{ t('training_core.projectDetail.webhooks.title') }}</h2>
        <span v-if="state === 'available' && !loading" class="project-webhook-settings__count">{{ items.length }}</span>
      </div>
      <div class="project-webhook-settings__header-actions">
        <v-btn icon="mdi-refresh" size="small" variant="text" :loading="loading" :disabled="busy || !ready" :aria-label="t('training_core.projectDetail.actions.refresh')" :title="t('training_core.projectDetail.actions.refresh')" @click="load" />
        <v-btn color="primary" variant="tonal" size="small" rounded="lg" prepend-icon="mdi-plus" :disabled="!canWrite" :aria-label="t('training_core.projectDetail.webhooks.actions.create')" :title="t('training_core.projectDetail.webhooks.actions.create')" @click="openCreate">{{ t(`training_core.projectDetail.webhooks.actions.${mobile ? 'add' : 'create'}`) }}</v-btn>
      </div>
    </header>
    <v-progress-linear v-if="loading" indeterminate height="2" color="primary" :aria-label="t('training_core.common.loading')" />
    <template v-else-if="state !== 'available'">
      <v-alert type="warning" variant="tonal" density="compact">{{ t(`training_core.projectDetail.webhooks.errors.${state === 'forbidden' ? 'noPermission' : 'loadFailed'}`) }}</v-alert>
      <v-btn v-if="state === 'error'" variant="tonal" size="small" rounded="lg" class="mt-3" prepend-icon="mdi-refresh" @click="load">{{ t('training_core.common.actions.retry') }}</v-btn>
    </template>
    <template v-else>
      <v-alert v-if="writeError && !createOpen" type="error" variant="tonal" density="compact" class="mb-3">{{ t('training_core.projectDetail.webhooks.errors.writeFailed') }}</v-alert>
      <div class="project-webhook-settings__table-wrap">
        <v-data-table class="sm-list-table sm-list-table--pinned-actions" :items="items" :headers="headers" item-value="id" :items-per-page="pageSize" :hide-default-footer="items.length <= 10 && pageSize === 10" @update:items-per-page="pageSize = $event" :mobile="false" :hide-default-header="mobile" :no-data-text="t('training_core.projectDetail.webhooks.empty')" density="compact">
          <template #item="{ item }">
            <tr v-if="mobile"><td :colspan="headers.length"><article class="project-webhook-settings__mobile-row">
              <div class="project-webhook-settings__mobile-top"><strong class="project-webhook-settings__name" :title="item.name">{{ item.name }}</strong><v-chip size="x-small" variant="tonal" :color="item.enabled ? 'success' : 'secondary'">{{ stateLabel(item.enabled) }}</v-chip></div>
              <div class="project-webhook-settings__mobile-bottom"><span class="project-webhook-settings__endpoint text-body-2 text-medium-emphasis" :title="item.url"><v-icon icon="mdi-link-variant" size="15" /><span>{{ endpointHost(item.url) }}</span></span><ProjectWebhookActions :enabled="item.enabled" :disabled="!canWrite" @details="open(item.id)" @remove="remove(item.id)" @toggle="toggle(item.id)" /></div>
            </article></td></tr>
            <tr v-else>
              <td><strong class="project-webhook-settings__name" :title="item.name">{{ item.name }}</strong></td>
              <td class="project-webhook-settings__url"><span :title="item.url">{{ endpointHost(item.url) }}</span></td>
              <td><div class="d-flex flex-wrap ga-1 align-center"><v-chip v-for="event in item.events.slice(0, 2)" :key="event" size="x-small" variant="tonal">{{ eventLabel(event) }}</v-chip><span v-if="item.events.length > 2" class="text-caption text-medium-emphasis">+{{ item.events.length - 2 }}</span><span v-if="!item.events.length" class="text-caption text-medium-emphasis">{{ t('training_core.projectDetail.webhooks.allEvents') }}</span></div></td>
              <td><v-chip size="x-small" variant="tonal" :color="item.enabled ? 'success' : 'secondary'">{{ stateLabel(item.enabled) }}</v-chip></td>
              <td class="sm-list-table__pinned-actions"><ProjectWebhookActions :enabled="item.enabled" :disabled="!canWrite" @details="open(item.id)" @remove="remove(item.id)" @toggle="toggle(item.id)" /></td>
            </tr>
          </template>
        </v-data-table>
      </div>
    </template>
    <v-dialog :model-value="createOpen" max-width="580" scrollable :persistent="busy" :aria-label="t('training_core.projectDetail.webhooks.actions.create')" @update:model-value="value => { if (!busy) createOpen = value }">
      <v-card class="project-webhook-settings__dialog">
        <v-card-title class="project-webhook-settings__dialog-header">
          <div class="project-webhook-settings__dialog-title">
            <span class="project-webhook-settings__dialog-icon" aria-hidden="true">
              <v-icon icon="mdi-webhook" size="18" />
            </span>
            <div>
              <h2>{{ t('training_core.projectDetail.webhooks.actions.create') }}</h2>
            </div>
          </div>
          <v-btn icon="mdi-close" size="small" variant="text" :disabled="busy" :aria-label="t('training_core.common.actions.close')" @click="createOpen = false" />
        </v-card-title>
        <v-divider />
        <v-card-text class="project-webhook-settings__dialog-body">
          <v-alert v-if="writeError" type="error" variant="tonal" density="compact">{{ t('training_core.projectDetail.webhooks.errors.writeFailed') }}</v-alert>
          <v-form ref="formElement" class="project-webhook-settings__form" @submit.prevent="submitCreate">
            <div class="project-webhook-settings__field">
              <label>{{ t('training_core.projectDetail.webhooks.form.name') }} <span aria-hidden="true">*</span></label>
              <v-text-field
                v-model="form.name"
                :disabled="busy"
                :rules="[nameRule]"
                :placeholder="t('training_core.projectDetail.webhooks.form.namePlaceholder', '例如：飞书训练告警群')"
                variant="outlined"
                density="compact"
                hide-details="auto"
                required
                @update:model-value="onNameEdited"
              />
            </div>
            <div class="project-webhook-settings__field">
              <div class="project-webhook-settings__label-row">
                <label>{{ t('training_core.projectDetail.webhooks.form.url') }} <span aria-hidden="true">*</span></label>
                <v-chip v-if="detectedProviderLabel" size="x-small" color="primary" variant="tonal" prepend-icon="mdi-auto-fix">{{ detectedProviderLabel }}</v-chip>
              </div>
              <v-text-field
                v-model="form.url"
                :disabled="busy"
                :rules="[urlRule]"
                placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..."
                variant="outlined"
                density="compact"
                hide-details="auto"
                required
                @update:model-value="onUrlEdited"
              />
            </div>
            <div class="project-webhook-settings__field">
              <div class="project-webhook-settings__label-row">
                <label>{{ t('training_core.projectDetail.webhooks.form.events') }}</label>
                <div class="project-webhook-settings__presets">
                  <v-chip
                    v-for="preset in eventPresets"
                    :key="preset.key"
                    size="x-small"
                    :variant="isEventPresetActive(preset.events) ? 'tonal' : 'outlined'"
                    :color="isEventPresetActive(preset.events) ? 'primary' : undefined"
                    :disabled="busy"
                    @click="form.events = [...preset.events]"
                  >{{ preset.label }}</v-chip>
                </div>
              </div>
              <v-select v-model="form.events" :disabled="busy" :items="eventItems" item-title="title" item-value="value" multiple chips closable-chips :hint="t('training_core.projectDetail.webhooks.form.eventsHint')" persistent-hint variant="outlined" density="compact" hide-details="auto" />
            </div>
            <div class="project-webhook-settings__switch-row">
              <div class="project-webhook-settings__switch-copy">
                <strong>{{ t('training_core.projectDetail.webhooks.form.enabled') }}</strong>
                <span>{{ t('training_core.projectDetail.webhooks.form.enabledHint', '开启后将在匹配事件发生时立即推送') }}</span>
              </div>
              <v-switch v-model="form.enabled" :disabled="busy" :aria-label="t('training_core.projectDetail.webhooks.form.enabled')" density="compact" color="primary" hide-details />
            </div>
          </v-form>
        </v-card-text>
        <v-divider />
        <v-card-actions class="project-webhook-settings__dialog-actions">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" :disabled="busy" @click="createOpen = false">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="busyId === 'create'" :disabled="!canCreate" @click="submitCreate">{{ t('training_core.projectDetail.webhooks.actions.create') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-navigation-drawer v-if="selected && !mobile" :model-value="true" location="right" temporary width="480" :aria-label="t('training_core.projectDetail.webhooks.actions.details')" @update:model-value="value => { if (!value) selectedId = '' }"><ProjectWebhookDetailPanel :item="selected" :mobile="false" @close="selectedId = ''" /></v-navigation-drawer>
    <v-bottom-sheet v-if="selected && mobile" :model-value="true" class="sm-bottom-sheet" @update:model-value="value => { if (!value) selectedId = '' }"><div class="sm-bottom-sheet__surface"><ProjectWebhookDetailPanel :item="selected" mobile @close="selectedId = ''" /></div></v-bottom-sheet>
  </section>
</template>
<script setup lang="ts">
import { computed, nextTick, ref, toRef, watch } from 'vue'
import { useDisplay } from 'vuetify'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useProjectWebhooks } from '../composables/useProjectWebhooks.ts'
import { webhookForm, webhookUrlValid } from '../composables/projectWebhooks.ts'
import { projectAlertTypes } from '../composables/projectNotificationPreferences.ts'
import ProjectWebhookActions from './ProjectWebhookActions.vue'
import ProjectWebhookDetailPanel from './ProjectWebhookDetailPanel.vue'
const props = defineProps<{ projectId: string; ready: boolean; active: boolean }>()
const { t } = useTrainingI18n(), { width } = useDisplay()
const mobile = computed(() => width.value < 600)
const { items, form, state, loading, busy, busyId, writeError, canWrite, find, load, create, toggle, remove } = useProjectWebhooks({ projectId: toRef(props, 'projectId'), ready: toRef(props, 'ready'), active: toRef(props, 'active') })
const formElement = ref<{ resetValidation: () => void } | null>(null)
const createOpen = ref(false)
const pageSize = ref(10)
const nameManuallyEdited = ref(false)
watch(form, () => { void nextTick(() => formElement.value?.resetValidation()) })
const selectedId = ref(''), selected = computed(() => props.ready && props.active && state.value === 'available' ? find(selectedId.value) ?? null : null)
watch([() => props.projectId, () => props.ready, () => props.active], () => { selectedId.value = ''; createOpen.value = false; nameManuallyEdited.value = false }, { flush: 'sync' })
function open(id: string) { if (canWrite.value && find(id)) selectedId.value = id }
function openCreate() { if (canWrite.value) { writeError.value = false; nameManuallyEdited.value = Boolean(form.value.name.trim()); createOpen.value = true } }
async function submitCreate() { if (!canCreate.value) return; await create(); if (!writeError.value && !form.value.url) { nameManuallyEdited.value = false; createOpen.value = false } }
function detectWebhookProvider(rawUrl: string): { label: string; suggestedName: string } | null {
  try {
    const host = new URL(rawUrl.trim()).hostname.toLowerCase()
    if (host.includes('feishu.cn') || host.includes('larksuite.com')) return { label: t('training_core.projectDetail.webhooks.providers.feishu', '飞书'), suggestedName: t('training_core.projectDetail.webhooks.providers.feishuName', '飞书告警机器人') }
    if (host.includes('weixin.qq.com')) return { label: t('training_core.projectDetail.webhooks.providers.wecom', '企业微信'), suggestedName: t('training_core.projectDetail.webhooks.providers.wecomName', '企业微信告警机器人') }
    if (host.includes('dingtalk.com')) return { label: t('training_core.projectDetail.webhooks.providers.dingtalk', '钉钉'), suggestedName: t('training_core.projectDetail.webhooks.providers.dingtalkName', '钉钉告警机器人') }
    if (host.includes('slack.com')) return { label: 'Slack', suggestedName: t('training_core.projectDetail.webhooks.providers.slackName', 'Slack 告警通知') }
    if (host.includes('discord.com') || host.includes('discordapp.com')) return { label: 'Discord', suggestedName: t('training_core.projectDetail.webhooks.providers.discordName', 'Discord 告警通知') }
  } catch { /* ignore invalid partial URL */ }
  return null
}
const detectedProviderLabel = computed(() => detectWebhookProvider(form.value.url)?.label || '')
function onNameEdited(value: string) {
  nameManuallyEdited.value = Boolean(String(value || '').trim())
}
function onUrlEdited(value: string) {
  if (nameManuallyEdited.value) return
  const detected = detectWebhookProvider(String(value || ''))
  if (detected) form.value.name = detected.suggestedName
}
const eventPresets = computed(() => [
  { key: 'critical', label: t('training_core.projectDetail.webhooks.eventPresets.critical', '仅失败与异常'), events: ['job.failed', 'retry.exhausted', 'node.offline', 'gang.scheduling_failed'] },
  { key: 'lifecycle', label: t('training_core.projectDetail.webhooks.eventPresets.lifecycle', '完成与失败'), events: ['job.completed', 'job.failed'] },
  { key: 'all', label: t('training_core.projectDetail.webhooks.eventPresets.all', '全部事件'), events: [] as string[] },
])
function isEventPresetActive(presetEvents: readonly string[]): boolean {
  if (presetEvents.length !== form.value.events.length) return false
  return presetEvents.every(event => form.value.events.includes(event))
}
const endpointHost = (url: string) => new URL(url).host
const eventItems = computed(() => projectAlertTypes.map(([key, value]) => ({ title: t(`training_core.alerts.types.${key}`), value })))
const eventLabel = (value: string) => t(`training_core.alerts.types.${projectAlertTypes.find(item => item[1] === value)![0]}`)
const stateLabel = (enabled: boolean) => t(`training_core.projectDetail.webhooks.states.${enabled ? 'enabled' : 'disabled'}`)
const headers = computed(() => [...['name', 'url', 'events', 'enabled'].map(key => ({ title: t(`training_core.projectDetail.webhooks.headers.${key}`), key })), { title: t('training_core.projectDetail.common.actions'), key: 'actions', sortable: false }])
const canCreate = computed(() => { if (!canWrite.value) return false; try { webhookForm(form.value); return true } catch { return false } })
const urlRule = (value: unknown) => webhookUrlValid(value) || t('training_core.projectDetail.webhooks.errors.urlInvalid')
const nameRule = (value: unknown) => (typeof value === 'string' && Boolean(value.trim()) && value.length <= 120) || t('training_core.projectDetail.webhooks.errors.nameInvalid')
</script>
<style scoped>
.project-webhook-settings__header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.project-webhook-settings__title-group { display: flex; align-items: center; gap: 8px; }
.project-webhook-settings__header h2 { margin: 0; }
.project-webhook-settings__count { display: inline-flex; align-items: center; justify-content: center; min-width: 20px; height: 19px; padding: 0 6px; border-radius: 999px; background: rgba(var(--v-theme-surface-variant), 0.85); color: rgba(var(--v-theme-on-surface), 0.72); font-size: 11.5px; font-weight: 600; font-variant-numeric: tabular-nums; }
.project-webhook-settings__header-actions { display: flex; align-items: center; gap: 6px; }
.project-webhook-settings__table-wrap { overflow: hidden; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14)); border-radius: var(--sm-radius, 8px); }
.project-webhook-settings__table-wrap :deep(th) { white-space: nowrap; }
.project-webhook-settings__url { min-width: 140px; max-width: 260px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; color: rgba(var(--v-theme-on-surface), 0.72); }
.project-webhook-settings__mobile-row { padding-block: 10px; min-width: 0; }
.project-webhook-settings__mobile-top { display: flex; align-items: center; gap: 12px; }
.project-webhook-settings__name { display: -webkit-box; max-width: 320px; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; font-weight: 600; }
.project-webhook-settings__mobile-top .project-webhook-settings__name { flex: 1; min-width: 0; }
.project-webhook-settings__mobile-top .v-chip { flex-shrink: 0; }
.project-webhook-settings__mobile-bottom { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 8px; }
.project-webhook-settings__endpoint { display: flex; align-items: center; gap: 6px; min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; }
.project-webhook-settings__endpoint > span { overflow: hidden; text-overflow: ellipsis; }
.project-webhook-settings__dialog { border-radius: var(--sm-radius, 8px); }
.project-webhook-settings__dialog-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; min-height: 48px; padding: 10px 18px; }
.project-webhook-settings__dialog-title { display: flex; align-items: center; gap: 10px; min-width: 0; }
.project-webhook-settings__dialog-title h2 { margin: 0; font-size: 15px; font-weight: 650; color: rgb(var(--v-theme-on-surface)); line-height: 1.3; }
.project-webhook-settings__dialog-title p { margin: 2px 0 0; font-size: 12px; color: rgba(var(--v-theme-on-surface), 0.6); line-height: 1.35; }
.project-webhook-settings__dialog-icon { display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; width: 28px; height: 28px; border-radius: 6px; color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), 0.12); }
.project-webhook-settings__dialog-body { display: flex; flex-direction: column; gap: 14px; padding: 16px 18px; }
.project-webhook-settings__form { display: grid; gap: 14px; }
.project-webhook-settings__field { display: grid; gap: 6px; min-width: 0; }
.project-webhook-settings__field label { color: rgba(var(--v-theme-on-surface), 0.86); font-size: 13px; font-weight: 600; }
.project-webhook-settings__field label span { margin-left: 3px; color: rgb(var(--v-theme-error)); }
.project-webhook-settings__label-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.project-webhook-settings__presets { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.project-webhook-settings__switch-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 14px; border-radius: 8px; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14)); background: rgba(var(--v-theme-surface-variant), 0.24); }
.project-webhook-settings__switch-copy { display: grid; gap: 2px; min-width: 0; }
.project-webhook-settings__switch-copy strong { font-size: 13px; font-weight: 600; color: rgba(var(--v-theme-on-surface), 0.88); }
.project-webhook-settings__switch-copy span { font-size: 12px; color: rgba(var(--v-theme-on-surface), 0.6); line-height: 1.4; }
.project-webhook-settings__dialog-actions { gap: 8px; padding: 12px 20px; }
</style>
