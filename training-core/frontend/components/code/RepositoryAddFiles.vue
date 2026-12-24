<template>
  <section class="repo-add" :class="{ 'repo-add--create': mode === 'create' }" :aria-label="heading">
    <header class="repo-add__top">
      <div class="repo-add__path">
        <v-icon icon="mdi-source-repository" size="19" aria-hidden="true" />
        <strong>{{ repositoryName }}</strong><span aria-hidden="true">/</span>
        <template v-for="directory in directoryParts" :key="directory.index">
          <span>{{ directory.name }}</span><span aria-hidden="true">/</span>
        </template>
        <v-text-field v-if="mode === 'create'" ref="nameInput" v-model="name" :aria-label="t('training_core.codeWorkspace.add.fileName','文件名')"
          :placeholder="t('training_core.codeWorkspace.add.namePlaceholder','输入文件名或子路径…')" density="compact" variant="outlined" hide-details
          class="repo-add__filename" :disabled="saving" maxlength="500" :error="Boolean(name) && !pathValid" />
        <span v-else class="repo-add__path-title">{{ heading }}</span>
        <v-chip color="primary" size="small" variant="tonal" label prepend-icon="mdi-source-branch">{{ branch }}</v-chip>
      </div>
      <div v-if="mode === 'create'" class="repo-add__top-actions">
        <v-btn type="button" size="small" variant="outlined" :disabled="saving" @click="cancel">{{ t('training_core.codeWorkspace.editor.cancelChanges','取消修改') }}</v-btn>
        <v-btn type="button" size="small" color="primary" variant="flat" :disabled="!ready" @click="commitDialog = true">{{ t('training_core.codeWorkspace.add.commit','提交更改') }}</v-btn>
      </div>
      <v-btn v-else type="button" size="small" variant="text" prepend-icon="mdi-arrow-left" :disabled="saving" @click="cancel">{{ t('training_core.codeWorkspace.add.back','返回仓库') }}</v-btn>
    </header>

    <v-alert v-if="error" type="error" density="compact" variant="tonal" role="alert" class="repo-add__error">
      {{ error }}
      <v-btn v-if="conflicted" type="button" size="small" variant="text" :loading="refreshing" @click="refreshBase">{{ t('training_core.codeWorkspace.add.refreshBase','检查最新提交并更新基准') }}</v-btn>
    </v-alert>
    <div v-if="mode === 'create'" class="repo-add__editor">
      <div class="repo-add__editor-toolbar">
        <div class="repo-add__tabs" role="group" :aria-label="t('training_core.codeWorkspace.editor.content','文件内容')">
          <button type="button" class="repo-add__tab" :class="{active:tab === 'edit'}" :aria-pressed="tab === 'edit'" @click="tab='edit'">{{ t('training_core.codeWorkspace.editor.editTab','编辑') }}</button>
          <button type="button" class="repo-add__tab" :class="{active:tab === 'preview'}" :aria-pressed="tab === 'preview'" @click="tab='preview'">{{ t('training_core.codeWorkspace.files.previewMode','预览') }}</button>
        </div>
      </div>
      <div v-if="name && !pathValid" class="repo-add__hint" role="alert">{{ t('training_core.codeWorkspace.add.invalidPath','文件路径无效，请检查名称。') }}</div>
      <div v-if="editBytes > ADD_MAX_FILE_BYTES" class="repo-add__hint" role="alert">{{ t('training_core.codeWorkspace.add.tooLarge','文件不得超过 1 MiB。') }}</div>
      <div v-if="tab === 'preview'" class="repo-add__preview">
        <DatasetCardMarkdown v-if="isMarkdown" :source="text" :show-header="false" />
        <pre v-else role="region" :aria-label="t('training_core.codeWorkspace.files.previewMode','预览')" tabindex="0"><code>{{ text }}</code></pre>
      </div>
      <PluginCodeEditor v-show="tab === 'edit'" v-model="text" :language="language" :read-only="saving || !allowed"
         :inline-completion="false"
        :aria-label="t('training_core.codeWorkspace.editor.content','文件内容')" />
      <footer class="repo-add__status">{{ language }} · {{ formatSize(editBytes) }} <span v-if="baseHead">· {{ baseHead.slice(0,7) }}</span></footer>
    </div>

    <div v-else class="repo-add__upload">
      <h2>{{ t('training_core.codeWorkspace.add.uploadFiles','上传文件') }}</h2>
      <p class="repo-add__subheading">{{ t('training_core.codeWorkspace.add.uploadHint','文件将通过一次 Git 提交加入当前仓库。') }}</p>
      <div class="repo-add__drop" :class="{ 'is-dragging': dragDepth > 0 }" @dragenter.prevent="onDragEnter" @dragleave.prevent="onDragLeave" @dragover.prevent @drop.prevent="onDrop">
        <v-icon icon="mdi-file-upload-outline" size="46" aria-hidden="true" />
        <h3>{{ t('training_core.codeWorkspace.add.dropTitle','将文件拖放到此处') }}</h3>
        <p>{{ t('training_core.codeWorkspace.add.dropHint','单次最多 20 个文件，每个 1 MiB，总大小 4 MiB。') }}</p>
        <input ref="fileInput" type="file" multiple hidden @change="onChoose" :disabled="saving" />
        <v-btn type="button" color="primary" variant="outlined" :disabled="saving || !allowed" @click="fileInput?.click()">{{ t('training_core.codeWorkspace.add.chooseFiles','选择文件') }}</v-btn>
      </div>
      <div v-if="files.length" class="repo-add__selection">
        <div class="repo-add__selection-heading"><h3>{{ t('training_core.codeWorkspace.add.selected','已选择 {count} 个文件',{count:files.length}) }}</h3><span>{{ formatSize(totalBytes) }}</span></div>
        <ul class="repo-add__list">
          <li v-for="item in files" :key="item.path" class="repo-add__file">
            <v-icon icon="mdi-file-outline" size="22" aria-hidden="true" />
            <div class="repo-add__file-name"><strong>{{ item.path }}</strong><span>{{ formatSize(item.file.size) }}</span></div>
            <v-btn type="button" variant="text" density="compact" icon="mdi-close" :disabled="saving"
              :aria-label="t('training_core.codeWorkspace.add.removeFile','移除 {name}',{name:item.path})" @click="removeFile(item.path)" />
          </li>
        </ul>
      </div>
      <RepositoryCommitForm v-model:title="title" v-model:description="description" v-model:mode="targetMode" v-model:new-branch="newBranch"
        :branch="branch" :default-title="defaultTitle" :allow-new-branch="Boolean(baseHead)" :ready="ready" :saving="saving"
        @commit="commit" @cancel="cancel" />
    </div>

    <v-dialog v-model="commitDialog" max-width="540" :persistent="saving">
      <RepositoryCommitForm v-model:title="title" v-model:description="description" v-model:mode="targetMode" v-model:new-branch="newBranch"
        :branch="branch" :default-title="defaultTitle" :allow-new-branch="Boolean(baseHead)" :ready="ready" :saving="saving"
        @commit="commit" @cancel="commitDialog = false" />
      <v-alert v-if="error && commitDialog" type="error" variant="tonal" density="compact" role="alert">{{ error }}</v-alert>
    </v-dialog>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { PluginCodeEditor, detectPluginEditorLanguage } from '@tenon/plugin-ui'
import { useTrainingApi, trainingApiErrorMessage, trainingApiErrorStatus } from '../../composables/useTrainingApi.ts'
import { useTrainingI18n } from '../../composables/useTrainingI18n.ts'
import { trainingEndpoints } from '../../composables/trainingEndpoints.ts'
import { parseCodeCommitList } from '../../composables/codeDeliveryParsers.ts'
import { formatSize } from '../../composables/useFormatting.ts'
import { isMarkdownFilePath } from '../../utils/codeSyntaxHighlight.ts'
import { ADD_MAX_FILES, ADD_MAX_FILE_BYTES, ADD_MAX_TOTAL_BYTES, isRepositoryFilePath, isTargetBranch, joinedPath, hasPathCollision, bytesToBase64, parseAddFilesReceipt, type RepositoryNewFile } from '../../utils/repositoryFileAdd.ts'
import DatasetCardMarkdown from '../DatasetCardMarkdown.vue'
import RepositoryCommitForm from './RepositoryCommitForm.vue'

const props=defineProps<{ mode:'create'|'upload'; projectId:string; repositoryId:string; repositoryName:string; branch:string; baseCommit:string; directory:string; allowed:boolean }>()
const emit=defineEmits<{cancel:[]; saved:[commit:string,branch:string,paths:string[]]}>()
const {t}=useTrainingI18n()
const {apiCall,confirm,showSuccess}=useTrainingApi()
const nameInput=ref<{focus?:()=>void}|null>(null)
const fileInput=ref<HTMLInputElement|null>(null)
const baseHead=ref(props.baseCommit)
const name=ref(''),text=ref('')
const files=ref<{path:string;file:File}[]>([])
const title=ref(''),description=ref(''),newBranch=ref('')
const targetMode=ref<'current'|'new'>('current')
const tab=ref<'edit'|'preview'>('edit')
const dragDepth=ref(0),saving=ref(false),refreshing=ref(false),commitDialog=ref(false),conflicted=ref(false),error=ref('')
const heading=computed(()=>props.mode==='create'?t('training_core.codeWorkspace.add.createFile','新建文件'):t('training_core.codeWorkspace.add.uploadFiles','上传文件'))
const directoryParts=computed(()=>props.directory.split('/').filter(Boolean).map((name,index)=>({name,index})))
const path=computed(()=>joinedPath(props.directory,name.value))
const pathValid=computed(()=> Boolean(name.value)&&isRepositoryFilePath(path.value))
const language=computed(()=>detectPluginEditorLanguage(path.value))
const isMarkdown=computed(()=>isMarkdownFilePath(path.value))
const editBytes=computed(()=>new TextEncoder().encode(text.value).byteLength)
const totalBytes=computed(()=>files.value.reduce((total,item)=>total+item.file.size,0))
const defaultTitle=computed(()=>props.mode==='create'?t('training_core.codeWorkspace.add.defaultCreate','新建 {name}',{name:name.value||'file'}):t('training_core.codeWorkspace.add.defaultUpload','上传 {count} 个文件',{count:files.value.length}))
const ready=computed(()=>Boolean(props.allowed&&props.branch&&!saving.value&&!conflicted.value
  &&(props.mode==='create'?pathValid.value&&editBytes.value<=ADD_MAX_FILE_BYTES:files.value.length>0&&totalBytes.value<=ADD_MAX_TOTAL_BYTES)))
const dirty=computed(()=>Boolean(name.value||text.value||files.value.length||title.value||description.value||newBranch.value))
function addSelected(incoming:File[]) {
  if (saving.value||!props.allowed) return
  error.value=''
  const items=incoming.map(file=>({path:joinedPath(props.directory,file.name),file}))
  const combined=[...files.value,...items]
  if (combined.length>ADD_MAX_FILES||combined.some(item=>item.file.size>ADD_MAX_FILE_BYTES)||combined.reduce((n,i)=>n+i.file.size,0)>ADD_MAX_TOTAL_BYTES) {
    error.value=t('training_core.codeWorkspace.add.dropHint','单次最多 20 个文件，每个 1 MiB，总大小 4 MiB。')
    return
  }
  if (combined.some(item=>!isRepositoryFilePath(item.path))||hasPathCollision(combined.map(i=>i.path))) {
    error.value=t('training_core.codeWorkspace.add.invalidFiles','文件路径无效、重复或相互冲突，请检查后再选择。')
    return
  }
  files.value=combined
}
function onChoose(event:Event) {const input=event.target as HTMLInputElement;addSelected(Array.from(input.files||[]));input.value=''}
function onDragEnter(event:DragEvent){if(event.dataTransfer?.types.includes('Files'))dragDepth.value++}
function onDragLeave(){dragDepth.value=Math.max(0,dragDepth.value-1)}
function onDrop(event:DragEvent){dragDepth.value=0;addSelected(Array.from(event.dataTransfer?.files||[]))}
function removeFile(path:string){files.value=files.value.filter(item=>item.path!==path);error.value=''}
async function allowNavigation():Promise<boolean>{
  if(saving.value)return false
  return !dirty.value||await confirm(t('training_core.codeWorkspace.editor.discard','放弃文件修改？'),t('training_core.codeWorkspace.editor.discardHint','未提交的内容将丢失。'),'warning')
}
async function cancel(){if(await allowNavigation())emit('cancel')}
async function refreshBase(){
  if(refreshing.value||saving.value||!props.allowed)return
  if(!await confirm(t('training_core.codeWorkspace.add.refreshBase','检查最新提交并更新基准'),t('training_core.codeWorkspace.add.refreshHint','草稿将保留，提交时服务器仍会检查路径是否与最新分支冲突。'),'warning'))return
  refreshing.value=true
  try{
    const commits=parseCodeCommitList(await apiCall<unknown>(client=>client.get(trainingEndpoints.code.commits(props.repositoryId,props.projectId,{ref:'refs/heads/'+props.branch,limit:1})),{silent:true}))
    const head=commits.list[0]?.sha
    if(!head||!/^[0-9a-f]{40}$/.test(head))throw new Error('missing current head')
    baseHead.value=head;conflicted.value=false;error.value=''
  }catch{
    error.value=t('training_core.codeWorkspace.add.latestUnavailable','暂时无法确认最新分支，草稿已保留。')
  }finally{refreshing.value=false}
}
async function commit(){
  if(!ready.value)return
  const message=title.value.trim()||defaultTitle.value
  const target=targetMode.value==='new'?newBranch.value.trim():props.branch
  if(!message||message.length>200||/[\x00-\x1f\x7f]/.test(message)||description.value.length>1000||/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(description.value)
    || (targetMode.value==='new'&&(!baseHead.value||target===props.branch||!isTargetBranch(target))))return
  saving.value=true;error.value=''
  try{
    const newFiles:RepositoryNewFile[]=props.mode==='create'?[{path:path.value,content_base64:bytesToBase64(new TextEncoder().encode(text.value))}]:
      await Promise.all(files.value.map(async item=>({path:item.path,content_base64:bytesToBase64(new Uint8Array(await item.file.arrayBuffer()))})))
    const paths=newFiles.map(item=>item.path)
    const payload={project_id:props.projectId,branch:props.branch,base_commit:baseHead.value,files:newFiles,message,description:description.value,
      ...(target!==props.branch?{target_branch:target}:{})}
    const response=await apiCall<unknown>(client=>client.post(trainingEndpoints.code.commitFiles(props.repositoryId),payload),{silent:true})
    const receipt=parseAddFilesReceipt(response,target,paths,baseHead.value)
    if(!receipt)throw new Error(t('training_core.codeWorkspace.editor.invalidReceipt','无法确认提交结果，请查看最新提交后再操作。'))
    commitDialog.value=false;showSuccess(t('training_core.codeWorkspace.add.saved','文件已提交到仓库'))
    // Clear dirty before the parent navigates to the verified commit.
    name.value='';text.value='';files.value=[];title.value='';description.value='';newBranch.value=''
    emit('saved',receipt.commit,receipt.branch,receipt.paths)
  }catch(err){
    conflicted.value=trainingApiErrorStatus(err)===409
    if(conflicted.value){
      commitDialog.value=false
      error.value=t('training_core.codeWorkspace.add.conflict','分支或文件路径已发生冲突，草稿已保留。检查最新提交后再试。')
    }else error.value=trainingApiErrorMessage(err,t('training_core.codeWorkspace.add.failed','提交失败，草稿已保留。'))
  }finally{saving.value=false}
}
function beforeUnload(event:BeforeUnloadEvent){if(dirty.value||saving.value){event.preventDefault();event.returnValue=''}}
watch(()=>dirty.value||saving.value,active=>{if(active)window.addEventListener('beforeunload',beforeUnload);else window.removeEventListener('beforeunload',beforeUnload)})
onMounted(()=>{if(props.mode==='create')void nextTick(()=>nameInput.value?.focus?.())})
onBeforeUnmount(()=>window.removeEventListener('beforeunload',beforeUnload))
defineExpose({allowNavigation})
</script>

<style scoped>
.repo-add{display:flex;flex-direction:column;min-width:0;min-height:0;flex:1;background:rgb(var(--v-theme-surface));overflow:auto}
.repo-add__top{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:12px 14px;border-bottom:1px solid rgba(var(--v-theme-on-surface),.14);flex:none}
.repo-add__path{display:flex;align-items:center;flex-wrap:wrap;gap:7px;font-size:14px;min-width:0;flex:1;overflow-wrap:anywhere}
.repo-add__path strong{color:rgb(var(--v-theme-primary))}
.repo-add__filename{min-width:150px;max-width:290px;flex:1}
.repo-add__path-title{font-weight:600}
.repo-add__top-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.repo-add__editor{min-height:320px;flex:1;display:flex;flex-direction:column}
.repo-add__editor-toolbar{display:flex;align-items:center;justify-content:space-between;padding:8px 12px;gap:8px;flex-wrap:wrap;background:rgba(var(--v-theme-on-surface),.035);border-bottom:1px solid rgba(var(--v-theme-on-surface),.12)}
.repo-add__tabs{display:flex;gap:6px;align-items:center}
.repo-add__tab{min-height:32px;padding:5px 15px;border-radius:6px;font-size:13px;color:rgba(var(--v-theme-on-surface),.75);font-weight:500}
.repo-add__tab.active{box-shadow:0 0 0 1px rgba(var(--v-theme-on-surface),.18);background:rgb(var(--v-theme-surface));font-weight:650;color:rgb(var(--v-theme-on-surface))}
.repo-add__editor :deep(.code-editor){flex:1 1 0;min-block-size:250px;gap:0}
.repo-add__editor :deep(.code-editor__frame){flex:1;min-block-size:0;height:auto;border:0;border-radius:0;padding:0}
.repo-add__editor :deep(.code-editor__host){border-radius:0}
.repo-add__editor :deep(.code-editor__footer:empty){display:none}
.repo-add__preview{flex:1;overflow:auto;padding:20px;min-height:250px}
.repo-add__preview pre{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.65}
.repo-add__status{font-size:12px;color:rgba(var(--v-theme-on-surface),.66);border-top:1px solid rgba(var(--v-theme-on-surface),.12);padding:7px 12px}
.repo-add__hint{font-size:12px;padding:8px 12px;color:rgb(var(--v-theme-error))}
.repo-add__error{margin:10px}
.repo-add__upload{width:min(100%,760px);margin:0 auto;padding:28px 24px 32px;display:flex;flex-direction:column;gap:16px}
.repo-add__upload h2{font-size:24px;font-weight:650;line-height:1.25;margin:0}
.repo-add__subheading{color:rgba(var(--v-theme-on-surface),.65);font-size:14px;margin-top:-8px}
.repo-add__drop{border:2px dashed rgba(var(--v-theme-on-surface),.24);border-radius:12px;display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:190px;padding:22px;text-align:center;gap:9px;background:rgba(var(--v-theme-on-surface),.025)}
.repo-add__drop h3{font-size:18px;font-weight:600;margin:0}.repo-add__drop p{font-size:13px;color:rgba(var(--v-theme-on-surface),.62);margin:0}
.repo-add__drop .v-icon{color:rgba(var(--v-theme-on-surface),.60)}
.repo-add__drop.is-dragging{border-color:rgb(var(--v-theme-primary));background:rgba(var(--v-theme-primary),.10)}
.repo-add__selection{border:1px solid rgba(var(--v-theme-on-surface),.14);border-radius:10px;overflow:hidden}
.repo-add__selection-heading{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 14px;background:rgba(var(--v-theme-on-surface),.04);color:rgba(var(--v-theme-on-surface),.68);font-size:12px}
.repo-add__selection-heading h3{font-size:14px;font-weight:600;color:rgb(var(--v-theme-on-surface));margin:0}
.repo-add__list{list-style:none;padding:0;margin:0}
.repo-add__file{display:flex;align-items:center;gap:12px;padding:9px 14px;border-top:1px solid rgba(var(--v-theme-on-surface),.12)}
.repo-add__file-name{display:flex;flex-direction:column;gap:2px;flex:1;min-width:0;font-size:13px}
.repo-add__file-name strong{font-weight:500;overflow-wrap:anywhere}.repo-add__file-name span{font-size:12px;color:rgba(var(--v-theme-on-surface),.60)}
.repo-add__sr{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
.repo-add__tab:focus-visible,.repo-add__editor-options select:focus-visible{outline:2px solid rgb(var(--v-theme-primary));outline-offset:2px}
@media(max-width:600px){.repo-add__top{padding:10px}.repo-add__upload{padding:20px 12px}.repo-add__filename{max-width:none}.repo-add__top-actions{width:100%;justify-content:flex-end}.repo-add__drop{min-height:160px;padding:16px}}
</style>
