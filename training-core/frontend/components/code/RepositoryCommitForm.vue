<template>
  <form class="repo-commit" @submit.prevent="emit('commit')">
    <h3 class="repo-commit__title">{{ t('training_core.codeWorkspace.add.commitTitle', '提交更改') }}</h3>
    <v-text-field v-model="title" :label="t('training_core.codeWorkspace.add.message','提交说明')" :placeholder="defaultTitle" persistent-placeholder
      variant="outlined" density="comfortable" maxlength="200" :disabled="saving" :error-messages="invalidTitle ? [t('training_core.codeWorkspace.add.invalidMessage','提交标题不能含控制字符')] : []" />
    <v-textarea v-model="description" :label="t('training_core.codeWorkspace.add.description','详细描述（可选）')" variant="outlined" rows="3"
      maxlength="1000" :disabled="saving" :error-messages="invalidDescription ? [t('training_core.codeWorkspace.add.invalidDescription','详细描述包含无效字符')] : []" />
    <fieldset class="repo-commit__branches">
      <legend>{{ t('training_core.codeWorkspace.add.target','提交目标') }}</legend>
      <v-radio-group v-model="mode" hide-details :disabled="saving">
        <v-radio value="current">
          <template #label><span>{{ t('training_core.codeWorkspace.add.commitCurrent','直接提交到当前分支') }} <code>{{ branch }}</code></span></template>
        </v-radio>
        <v-radio v-if="allowNewBranch" value="new">
          <template #label>{{ t('training_core.codeWorkspace.add.commitNew','创建新分支并提交') }}</template>
        </v-radio>
      </v-radio-group>
      <v-text-field v-if="mode === 'new' && allowNewBranch" v-model="newBranch" :label="t('training_core.codeWorkspace.add.newBranch','新分支名称')"
        variant="outlined" density="compact" maxlength="200" :disabled="saving" :error-messages="invalidBranch && newBranch ? [t('training_core.codeWorkspace.add.invalidBranch','请输入有效且不同于当前分支的名称')] : []" />
      <p v-if="mode === 'new' && allowNewBranch" class="repo-commit__note">{{ t('training_core.codeWorkspace.add.newBranchHint','新分支将从当前确认的提交创建，不会自动创建合并请求。') }}</p>
    </fieldset>
    <div class="repo-commit__actions">
      <v-btn type="submit" color="primary" variant="flat" :loading="saving" :disabled="!canSubmit">{{ t('training_core.codeWorkspace.add.commit','提交更改') }}</v-btn>
      <v-btn type="button" variant="outlined" :disabled="saving" @click="emit('cancel')">{{ t('training_core.common.actions.cancel','取消') }}</v-btn>
    </div>
  </form>
</template>
<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { isTargetBranch } from '../../utils/repositoryFileAdd.ts'
const { t } = useTrainingI18n()
const props=defineProps<{ branch:string; defaultTitle:string; ready:boolean; saving:boolean; allowNewBranch:boolean }>()
const title=defineModel<string>('title',{required:true})
const description=defineModel<string>('description',{required:true})
const mode=defineModel<'current'|'new'>('mode',{required:true})
const newBranch=defineModel<string>('newBranch',{required:true})
const emit=defineEmits<{commit:[];cancel:[]}>()
const invalidTitle=computed(()=>/[\x00-\x1f\x7f]/.test(title.value)||title.value.length>200)
const invalidDescription=computed(()=>/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(description.value)||description.value.length>1000)
const invalidBranch=computed(()=>mode.value==='new'&&(!props.allowNewBranch||!isTargetBranch(newBranch.value.trim())||newBranch.value.trim()===props.branch))
const canSubmit=computed(()=>props.ready&&!props.saving&&!invalidTitle.value&&!invalidDescription.value&&!invalidBranch.value)
</script>
<style scoped>
.repo-commit { border:1px solid rgba(var(--v-theme-on-surface),.15); border-radius:10px; padding:20px; background:rgb(var(--v-theme-surface)); }
.repo-commit__title{font-size:18px;font-weight:650;margin:0 0 18px}
.repo-commit__branches{border:0;padding:0;margin:0 0 20px;min-width:0}
.repo-commit__branches legend{font-size:14px;font-weight:600;margin-bottom:4px}
.repo-commit__branches code{font-size:12px;padding:.1em .35em;background:rgba(var(--v-theme-primary),.10);border-radius:4px;color:rgb(var(--v-theme-primary));overflow-wrap:anywhere}
.repo-commit__note{font-size:12px;color:rgba(var(--v-theme-on-surface),.67);line-height:1.6}
.repo-commit__actions{display:flex;gap:8px;flex-wrap:wrap}
@media(max-width:600px){.repo-commit{padding:14px}}
</style>
