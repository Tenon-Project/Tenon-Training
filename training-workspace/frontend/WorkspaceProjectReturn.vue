<script setup lang="ts">
import { inject, onMounted, ref } from 'vue'
import { routerKey } from 'vue-router'
import { useWorkspaceApi } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import { workspaceUuid } from './composables/workspaceUuid.ts'

const props = defineProps<{ projectId: string }>()
const router = inject(routerKey, null)
const { hasPermission } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const failed = ref(false)

async function returnToPanel(): Promise<void> {
  const project = workspaceUuid(props.projectId)
  if (!project || !router || !hasPermission('plugin.training-workspace.workspace.write')) {
    failed.value = true
    return
  }
  try {
    // The historical Gateway URL is still public. Never restart an editor
    // merely because the user returned after ending their workspace.
    if (hasPermission('plugin.manage')) {
      await router.replace({ path: '/plugins/training-workspace/sessions', query: { projectId: project } })
    } else {
      await router.replace({ path: `/plugins/training-core/projects/${project}`, query: { tab: 'code' } })
    }
  } catch { failed.value = true }
}
onMounted(returnToPanel)
</script>
<template>
  <div class="pa-4" role="status">
    <p v-if="failed">{{ t('training_workspace.editor.messages.unavailable', '编辑环境未能准备完成，请重试或联系管理员。') }}</p>
    <v-progress-linear v-else indeterminate color="primary" />
  </div>
</template>
