<script setup lang="ts">
import { ref } from 'vue'
import type { DatasetImportCardItem, DatasetImportEditSeed } from '../utils/importComponents.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
const props = defineProps<{ item: DatasetImportCardItem; compact?: boolean }>()
const { t } = useTrainingI18n()
const emit = defineEmits<{ edit: [seed: DatasetImportEditSeed] }>()
const confirming = ref<'cancel' | 'dismiss' | null>(null)
const busy = ref(false)
const actionError = ref('')
function errorText(error: unknown) {
  return error instanceof Error ? error.message : t('training_core.datasetList.importJobs.actionFailed', '操作失败，请重试')
}
async function runAction(action: 'retry' | 'cancel' | 'dismiss') {
  if (!props.item[action] || busy.value) return
  busy.value = true
  actionError.value = ''
  try { await props.item[action]?.(); confirming.value = null }
  catch (error) { actionError.value = errorText(error) }
  finally { busy.value = false }
}
</script>

<template>
  <article class="dataset-import-card" :class="{ 'dataset-import-card--compact': compact }" :data-import-id="item.id">
    <header class="dataset-import-card__head">
      <div class="dataset-import-card__icon"><v-icon size="17">mdi-database-import-outline</v-icon></div>
      <div class="dataset-import-card__identity">
        <strong :title="item.name">{{ item.name }}</strong>
        <span>{{ item.provider }}<template v-if="item.version"> · {{ item.version }}</template></span>
      </div>
      <span :class="{ 'text-error': item.status === 'failed' }" class="dataset-import-card__stage">{{ item.stage }}</span>
    </header>
    <div class="dataset-import-card__progress">
      <v-progress-linear :model-value="item.progress ?? 0" :indeterminate="item.progress === null && item.status === 'active'"
        :color="item.status === 'failed' ? 'error' : item.status === 'completed' ? 'success' : 'primary'" height="5" rounded :aria-label="item.stage" />
      <span v-if="item.progress !== null">{{ item.progress }}%</span>
    </div>
    <p v-if="item.error" class="dataset-import-card__error" :title="item.error">{{ item.error }}</p>
    <footer v-if="item.datasetUrl || item.detailUrl || item.retry || item.edit || item.cancel || item.dismiss" class="dataset-import-card__actions">
      <v-btn v-if="item.datasetUrl" :to="item.datasetUrl" variant="text" size="x-small">{{ t('training_core.datasetDetail.importSource.openDataset', '查看数据集') }}</v-btn>
      <v-btn v-if="item.detailUrl" :to="item.detailUrl" variant="text" size="x-small">
        {{ item.status === 'failed' ? t('training_core.datasetList.importJobs.handleFailure', '查看原因并处理') : t('training_core.datasetList.importJobs.details', '详情') }}
      </v-btn>
      <v-btn v-if="item.retry" :disabled="item.busy || busy" @click="runAction('retry')" variant="text" size="x-small" prepend-icon="mdi-refresh">
        {{ t('training_core.datasetList.importJobs.retry', '重试') }}
      </v-btn>
      <v-btn v-if="item.edit" :disabled="item.busy || busy" @click="item.edit && emit('edit', item.edit)" variant="text" size="x-small" prepend-icon="mdi-pencil-outline">
        {{ t('training_core.datasetList.importJobs.modify', '修改') }}
      </v-btn>
      <v-btn v-if="item.cancel" :disabled="item.busy || busy" @click="confirming = 'cancel'" variant="text" size="x-small" color="error">
        {{ t('training_core.datasetList.importJobs.cancel', '取消') }}
      </v-btn>
      <v-btn v-if="item.dismiss" :disabled="item.busy || busy" @click="confirming = 'dismiss'" variant="text" size="x-small" color="error">
        {{ t('training_core.datasetList.importJobs.delete', '删除') }}
      </v-btn>
    </footer>
    <p v-if="actionError && !confirming" class="dataset-import-card__error">{{ actionError }}</p>
    <v-dialog :model-value="Boolean(confirming)" @update:model-value="value => { if (!value && !busy) confirming = null }" max-width="460" :persistent="busy">
      <v-card>
        <v-card-title>{{ confirming === 'dismiss' ? t('training_core.datasetList.importJobs.delete', '删除') : t('training_core.datasetList.importJobs.cancel', '取消') }}</v-card-title>
        <v-card-text>{{ confirming === 'dismiss' ? t('training_core.datasetList.importJobs.deleteConfirm', '删除已取消的导入记录？不会删除数据集、版本或审计记录。') : t('training_core.datasetList.importJobs.cancelConfirm', '确定取消这次导入吗？') }}
          <v-alert v-if="actionError" type="error" density="compact">{{ actionError }}</v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn :disabled="busy" @click="confirming=null">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="error" :loading="busy" @click="confirming && runAction(confirming)">{{ t('training_core.datasetList.importJobs.confirm', '确认') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </article>
</template>

<style scoped>
.dataset-import-card { display:flex; flex-direction:column; gap:9px; min-width:0; padding:14px 16px 10px; border:1px solid rgba(var(--v-theme-on-surface),.12); border-radius:var(--sm-radius,8px); background:rgb(var(--v-theme-surface)); }
.dataset-import-card__head { display:flex; gap:10px; align-items:flex-start; min-width:0; }
.dataset-import-card__icon { display:flex; align-items:center; justify-content:center; flex:0 0 32px; height:32px; border-radius:7px; color:rgb(var(--v-theme-primary)); background:rgba(var(--v-theme-primary),.1); }
.dataset-import-card__identity { min-width:0; flex:1; display:flex; flex-direction:column; }
.dataset-import-card__identity strong { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; font-size:14px; font-weight:650; }
.dataset-import-card__identity span,.dataset-import-card__stage,.dataset-import-card__progress { font-size:12px; color:rgba(var(--v-theme-on-surface),.72); }
.dataset-import-card__stage { text-align:end; }
.dataset-import-card__progress { display:flex; align-items:center; gap:8px; }
.dataset-import-card__progress :deep(.v-progress-linear) { flex:1; }
.dataset-import-card__error { margin:0; color:rgb(var(--v-theme-error)); font-size:12px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.dataset-import-card__actions { display:flex; align-items:center; justify-content:flex-end; flex-wrap:wrap; margin-top:auto; padding-top:4px; border-top:1px solid rgba(var(--v-theme-on-surface),.08); }
.dataset-import-card--compact { border:0; padding:8px 0; }
</style>
