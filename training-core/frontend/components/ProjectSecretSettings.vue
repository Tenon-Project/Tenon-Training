<template>
  <section class="project-secret-settings">
    <header class="project-secret-settings__header">
      <div class="project-secret-settings__title-group">
        <h2 class="text-subtitle-1">{{ t('training_core.projectDetail.secrets.title') }}</h2>
        <span v-if="state === 'available' && !loading" class="project-secret-settings__count">{{ items.length }}</span>
      </div>
      <div class="d-flex align-center ga-2">
        <v-btn icon="mdi-refresh" size="small" variant="text" :loading="loading" :disabled="busy || !ready" :aria-label="t('training_core.projectDetail.actions.refresh')" :title="t('training_core.projectDetail.actions.refresh')" @click="load" />
        <v-btn v-if="canManage" prepend-icon="mdi-plus" variant="tonal" color="primary" size="small" rounded="lg" :disabled="!canWrite" :aria-label="t('training_core.projectDetail.secrets.actions.create')" :title="t('training_core.projectDetail.secrets.actions.create')" @click="openCreate">{{ t(`training_core.projectDetail.secrets.actions.${mobile ? 'add' : 'create'}`) }}</v-btn>
      </div>
    </header>
    <v-progress-linear v-if="loading" indeterminate height="2" color="primary" :aria-label="t('training_core.common.loading')" />
    <template v-else-if="state !== 'available'">
      <v-alert type="warning" variant="tonal" density="compact">{{ t(`training_core.projectDetail.secrets.errors.${state === 'forbidden' ? 'noPermission' : 'loadFailed'}`) }}</v-alert>
      <v-btn v-if="state === 'error'" variant="tonal" size="small" rounded="lg" class="mt-3" prepend-icon="mdi-refresh" @click="load">{{ t('training_core.common.actions.retry') }}</v-btn>
    </template>
    <template v-else>
      <v-alert v-if="writeError && !createOpen" type="error" variant="tonal" density="compact" class="mb-3">{{ t('training_core.projectDetail.secrets.errors.writeFailed') }}</v-alert>
      <div class="project-secret-settings__table-wrap">
        <v-data-table class="sm-list-table sm-list-table--pinned-actions" :items="items" :headers="headers" item-value="id" :mobile="false" :hide-default-header="mobile" :items-per-page="pageSize" :hide-default-footer="items.length <= 10 && pageSize === 10" @update:items-per-page="pageSize = $event" :no-data-text="t('training_core.projectDetail.secrets.empty')" density="compact">
          <template #item="{ item }">
            <tr v-if="mobile"><td :colspan="headers.length"><article class="project-secret-settings__mobile-row"><div class="project-secret-settings__mobile-top"><strong class="project-secret-settings__name" :title="item.name">{{ item.name }}</strong><v-chip prepend-icon="mdi-lock-outline" size="x-small" variant="tonal">{{ t('training_core.projectDetail.secrets.referenceConfigured') }}</v-chip></div><div class="project-secret-settings__mobile-bottom"><span class="project-secret-settings__description text-body-2 text-medium-emphasis">{{ item.description || t('training_core.common.empty') }}</span><ProjectSecretActions :can-manage="canManage" :disabled="busy || copying || !ready" @details="open(item.id)" @remove="remove(item.id)" @copy="copyReference(item.id)" /></div></article></td></tr>
            <tr v-else>
              <td><code class="project-secret-settings__name" :title="item.name">{{ item.name }}</code></td>
              <td><span class="project-secret-settings__description text-medium-emphasis">{{ item.description || t('training_core.common.empty') }}</span></td>
              <td><v-chip prepend-icon="mdi-lock-outline" size="x-small" variant="tonal">{{ t('training_core.projectDetail.secrets.maskedUnavailable') }}</v-chip></td>
              <td><time class="project-secret-settings__time">{{ date(item.expires_at) }}</time></td>
              <td><time class="project-secret-settings__time">{{ date(item.updated_at) }}</time></td>
              <td class="sm-list-table__pinned-actions"><ProjectSecretActions :can-manage="canManage" :disabled="busy || copying || !ready" @details="open(item.id)" @remove="remove(item.id)" @copy="copyReference(item.id)" /></td>
            </tr>
          </template>
        </v-data-table>
      </div>
    </template>
    <v-dialog :model-value="createOpen" max-width="580" scrollable :persistent="busy" :aria-label="t('training_core.projectDetail.secrets.actions.create')" @update:model-value="onCreateVisibility">
      <v-card class="project-secret-settings__dialog">
        <v-card-title class="project-secret-settings__dialog-header">
          <div class="project-secret-settings__dialog-title">
            <span class="project-secret-settings__dialog-icon" aria-hidden="true">
              <v-icon icon="mdi-key-variant" size="18" />
            </span>
            <div>
              <h2>{{ t('training_core.projectDetail.secrets.actions.create') }}</h2>
            </div>
          </div>
          <v-btn icon="mdi-close" size="small" variant="text" :disabled="busy" :aria-label="t('training_core.common.actions.close')" @click="closeCreate" />
        </v-card-title>
        <v-divider />
        <v-card-text class="project-secret-settings__dialog-body">
          <v-alert v-if="writeError" type="error" variant="tonal" density="compact">{{ t('training_core.projectDetail.secrets.errors.writeFailed') }}</v-alert>
          <v-form class="project-secret-settings__form" @submit.prevent="submitCreate">
            <div class="project-secret-settings__field">
              <label>{{ t('training_core.projectDetail.secrets.form.name') }} <span aria-hidden="true">*</span></label>
              <v-text-field v-model="form.name" :disabled="busy" :rules="[nameRule]" placeholder="HF_TOKEN" variant="outlined" density="compact" hide-details="auto" required />
              <div class="project-secret-settings__presets">
                <v-chip
                  v-for="preset in secretPresets"
                  :key="preset.name"
                  size="x-small"
                  :variant="form.name === preset.name ? 'tonal' : 'outlined'"
                  :color="form.name === preset.name ? 'primary' : undefined"
                  :disabled="busy"
                  @click="applySecretPreset(preset)"
                >{{ preset.name }}</v-chip>
              </div>
              <div v-if="secretNameValid(form.name)" class="project-secret-settings__ref-preview">
                <v-icon icon="mdi-code-braces" size="14" />
                <span>{{ t('training_core.projectDetail.secrets.form.referencePreview', '环境预设与任务中将通过环境变量名引用：') }}</span>
                <code>{{ form.name.trim() }}</code>
              </div>
            </div>
            <div class="project-secret-settings__field">
              <label>{{ t('training_core.projectDetail.secrets.form.value') }} <span aria-hidden="true">*</span></label>
              <v-text-field
                v-model="form.value"
                :disabled="busy"
                :rules="[valueRule]"
                :placeholder="t('training_core.projectDetail.secrets.form.valuePlaceholder', '粘贴或输入密钥明文')"
                :hint="t('training_core.projectDetail.secrets.form.valueHint')"
                persistent-hint
                :type="showValue ? 'text' : 'password'"
                :append-inner-icon="showValue ? 'mdi-eye-off-outline' : 'mdi-eye-outline'"
                autocomplete="new-password"
                variant="outlined"
                density="compact"
                hide-details="auto"
                required
                @click:append-inner="showValue = !showValue"
              />
            </div>
            <div class="project-secret-settings__field">
              <label>{{ t('training_core.projectDetail.secrets.form.expiresPreset', '有效期') }}</label>
              <v-select
                v-model="expiryPreset"
                :items="expiryPresetItems"
                item-title="title"
                item-value="value"
                :disabled="busy"
                variant="outlined"
                density="compact"
                hide-details="auto"
                @update:model-value="applyExpiryPreset"
              />
            </div>
            <div class="project-secret-settings__field">
              <label>{{ t('training_core.projectDetail.secrets.form.description') }}</label>
              <v-textarea
                v-model="form.description"
                :disabled="busy"
                :rules="[descriptionRule]"
                :placeholder="t('training_core.projectDetail.secrets.form.descriptionPlaceholder', '说明该凭据的用途或来源（可选）')"
                rows="2"
                auto-grow
                variant="outlined"
                density="compact"
                hide-details="auto"
              />
            </div>
          </v-form>
        </v-card-text>
        <v-divider />
        <v-card-actions class="project-secret-settings__dialog-actions">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" :disabled="busy" @click="closeCreate">{{ t('training_core.common.actions.cancel') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="busyId === 'create'" :disabled="!canCreate" @click="submitCreate">{{ t('training_core.projectDetail.secrets.actions.create') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-navigation-drawer v-if="selected && !mobile" :model-value="true" location="right" temporary width="480" :aria-label="t('training_core.projectDetail.secrets.actions.details')" @update:model-value="value => { if (!value) selectedId = '' }"><ProjectSecretDetailPanel :item="selected" :mobile="false" @close="selectedId = ''" /></v-navigation-drawer>
    <v-bottom-sheet v-if="selected && mobile" :model-value="true" class="sm-bottom-sheet" @update:model-value="value => { if (!value) selectedId = '' }"><div class="sm-bottom-sheet__surface"><ProjectSecretDetailPanel :item="selected" mobile @close="selectedId = ''" /></div></v-bottom-sheet>
  </section>
</template>
<script setup lang="ts">
import { computed, ref, toRef, watch } from 'vue'
import { useDisplay } from 'vuetify'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useProjectSecrets } from '../composables/useProjectSecrets.ts'
import { projectSecretForm, secretNameValid, secretValueValid } from '../composables/projectSecrets.ts'
import { formatTime } from '../composables/useFormatting.ts'
import ProjectSecretActions from './ProjectSecretActions.vue'
import ProjectSecretDetailPanel from './ProjectSecretDetailPanel.vue'
const props = defineProps<{ projectId: string; ready: boolean; canManage: boolean; active: boolean }>()
const { t } = useTrainingI18n(), { width } = useDisplay()
const mobile = computed(() => width.value < 600), createOpen = ref(false), selectedId = ref(''), pageSize = ref(10), showValue = ref(false), expiryPreset = ref<'never' | '30d' | '90d' | '180d' | '365d'>('never')
const { items, form, state, loading, busy, busyId, writeError, canWrite, copying, load, find, clearValue, create, remove, copyReference } = useProjectSecrets({ projectId: toRef(props, 'projectId'), ready: toRef(props, 'ready'), canManage: toRef(props, 'canManage'), active: toRef(props, 'active') })
const selected = computed(() => props.ready && props.active && state.value === 'available' ? find(selectedId.value) ?? null : null)
watch([() => props.projectId, () => props.ready, () => props.canManage, () => props.active], () => { createOpen.value = false; selectedId.value = ''; showValue.value = false; expiryPreset.value = 'never'; clearValue() }, { flush: 'sync' })
const secretPresets = computed(() => [
  { name: 'HF_TOKEN', description: t('training_core.projectDetail.secrets.presets.hfToken', 'Hugging Face Hub Access Token') },
  { name: 'WANDB_API_KEY', description: t('training_core.projectDetail.secrets.presets.wandbApiKey', 'Weights & Biases 实验追踪密钥') },
  { name: 'OPENAI_API_KEY', description: t('training_core.projectDetail.secrets.presets.openaiApiKey', 'OpenAI 兼容接口密钥') },
  { name: 'NGC_API_KEY', description: t('training_core.projectDetail.secrets.presets.ngcApiKey', 'NVIDIA NGC 镜像与模型密钥') },
  { name: 'GIT_TOKEN', description: t('training_core.projectDetail.secrets.presets.gitToken', 'Git 仓库 Access Token') },
])
const expiryPresetItems = computed(() => [
  { value: 'never', title: t('training_core.projectDetail.secrets.expiry.never', '永不过期') },
  { value: '30d', title: t('training_core.projectDetail.secrets.expiry.days30', '30 天后过期') },
  { value: '90d', title: t('training_core.projectDetail.secrets.expiry.days90', '90 天后过期') },
  { value: '180d', title: t('training_core.projectDetail.secrets.expiry.days180', '180 天后过期') },
  { value: '365d', title: t('training_core.projectDetail.secrets.expiry.days365', '1 年后过期') },
])
function applySecretPreset(preset: { name: string; description: string }) {
  form.value.name = preset.name
  if (!form.value.description.trim()) form.value.description = preset.description
}
function applyExpiryPreset(value: string) {
  const daysByPreset: Record<string, number> = { '30d': 30, '90d': 90, '180d': 180, '365d': 365 }
  const days = daysByPreset[value]
  if (!days) { form.value.expires_at = null; return }
  const target = new Date(Date.now() + days * 24 * 60 * 60 * 1000)
  form.value.expires_at = target.toISOString()
}
function open(id: string) { if (props.ready && props.active && !busy.value && find(id)) selectedId.value = id }
function openCreate() { if (canWrite.value) { writeError.value = false; showValue.value = false; expiryPreset.value = 'never'; form.value.expires_at = null; createOpen.value = true } }
function closeCreate() { if (!busy.value) { showValue.value = false; expiryPreset.value = 'never'; form.value.expires_at = null; clearValue(); createOpen.value = false } }
function onCreateVisibility(value: boolean) { if (!value) closeCreate() }
async function submitCreate() { if (!canCreate.value) return; await create(); if (!writeError.value && !form.value.value) { showValue.value = false; expiryPreset.value = 'never'; createOpen.value = false } }
const canCreate = computed(() => { if (!canWrite.value) return false; try { projectSecretForm(form.value); return true } catch { return false } })
const headers = computed(() => [{ title: t('training_core.projectDetail.secrets.headers.name'), key: 'name' }, { title: t('training_core.projectDetail.secrets.headers.description'), key: 'description' }, { title: t('training_core.projectDetail.secrets.headers.maskedValue'), key: 'reference', sortable: false }, { title: t('training_core.projectDetail.secrets.headers.expiresAt'), key: 'expires_at' }, { title: t('training_core.projectDetail.secrets.headers.updatedAt'), key: 'updated_at' }, { title: t('training_core.projectDetail.common.actions'), key: 'actions', sortable: false }])
const date = (value: string | null) => value ? formatTime(value) : t('training_core.common.empty')
const nameRule = (value: unknown) => secretNameValid(value) || t('training_core.projectDetail.secrets.errors.nameInvalid')
const valueRule = (value: unknown) => secretValueValid(value) || t('training_core.projectDetail.secrets.errors.valueInvalid')
const descriptionRule = (value: unknown) => (typeof value === 'string' && value.length <= 500) || t('training_core.projectDetail.secrets.errors.descriptionInvalid')
</script>
<style scoped>
.project-secret-settings__header { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; margin-bottom: 12px; }
.project-secret-settings__title-group { display: flex; align-items: center; gap: 8px; }
.project-secret-settings__header h2 { margin: 0; }
.project-secret-settings__count { display: inline-flex; align-items: center; justify-content: center; min-width: 20px; height: 19px; padding: 0 6px; border-radius: 999px; background: rgba(var(--v-theme-surface-variant), 0.85); color: rgba(var(--v-theme-on-surface), 0.72); font-size: 11.5px; font-weight: 600; font-variant-numeric: tabular-nums; }
.project-secret-settings__table-wrap { overflow: hidden; border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14)); border-radius: var(--sm-radius, 8px); }
.project-secret-settings__table-wrap :deep(th) { white-space: nowrap; }
.project-secret-settings__time { color: rgba(var(--v-theme-on-surface), 0.66); font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; font-variant-numeric: tabular-nums; white-space: nowrap; }
.project-secret-settings__mobile-row { padding-block: 10px; }
.project-secret-settings__mobile-top,.project-secret-settings__mobile-bottom { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.project-secret-settings__mobile-top .v-chip { flex-shrink: 0; }
.project-secret-settings__mobile-top .project-secret-settings__name { flex: 1; min-width: 0; }
.project-secret-settings__mobile-bottom { margin-top: 8px; }
.project-secret-settings__name { max-width: 260px; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12.5px; font-weight: 600; }
.project-secret-settings__description { max-width: 280px; }
.project-secret-settings__name,.project-secret-settings__description { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.project-secret-settings__mobile-bottom .project-secret-settings__description { flex: 1; min-width: 0; }
.project-secret-settings__dialog { border-radius: var(--sm-radius, 8px); }
.project-secret-settings__dialog-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; min-height: 48px; padding: 10px 18px; }
.project-secret-settings__dialog-title { display: flex; align-items: center; gap: 10px; min-width: 0; }
.project-secret-settings__dialog-title h2 { margin: 0; font-size: 15px; font-weight: 650; color: rgb(var(--v-theme-on-surface)); line-height: 1.3; }
.project-secret-settings__dialog-title p { margin: 2px 0 0; font-size: 12px; color: rgba(var(--v-theme-on-surface), 0.6); line-height: 1.35; }
.project-secret-settings__dialog-icon { display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; width: 28px; height: 28px; border-radius: 6px; color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), 0.12); }
.project-secret-settings__dialog-body { display: flex; flex-direction: column; gap: 14px; padding: 16px 18px; }
.project-secret-settings__form { display: grid; gap: 14px; }
.project-secret-settings__field { display: grid; gap: 6px; min-width: 0; }
.project-secret-settings__field label { color: rgba(var(--v-theme-on-surface), 0.86); font-size: 13px; font-weight: 600; }
.project-secret-settings__field label span { margin-left: 3px; color: rgb(var(--v-theme-error)); }
.project-secret-settings__presets { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
.project-secret-settings__ref-preview { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; padding: 6px 10px; border-radius: 6px; background: rgba(var(--v-theme-primary), 0.08); color: rgba(var(--v-theme-on-surface), 0.78); font-size: 12px; }
.project-secret-settings__ref-preview code { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-weight: 600; color: rgb(var(--v-theme-primary)); }
.project-secret-settings__dialog-actions { gap: 8px; padding: 12px 20px; }
</style>
