<script setup lang="ts">
import { computed, ref } from 'vue'
import { useWorkspaceApi } from './composables/useWorkspaceApi.ts'
import { useWorkspaceI18n } from './composables/useWorkspaceI18n.ts'
import WorkspaceEnvironmentSettings from './WorkspaceEnvironmentSettings.vue'
import WorkspaceManager from './WorkspaceManager.vue'
import WorkspaceAiGovernance from './WorkspaceAiGovernance.vue'

const { hasPermission } = useWorkspaceApi()
const { t } = useWorkspaceI18n()
const section = ref('environment')
const canManage = computed(() => hasPermission('plugin.training-workspace.workspace.environment.manage'))
const canViewSessions = computed(() => hasPermission('plugin.manage'))
const canUseAi = computed(() => hasPermission('plugin.training-workspace.workspace.inference.use'))
</script>

<template>
  <div v-if="canManage">
    <v-tabs v-if="canViewSessions || canUseAi" v-model="section" color="primary" show-arrows class="mb-4">
      <v-tab value="environment">{{ t('training_workspace.menu.environment', '工作区环境设置') }}</v-tab>
      <v-tab v-if="canViewSessions" value="sessions">{{ t('training_workspace.menu.sessions', '编辑会话运行管理') }}</v-tab>
      <v-tab v-if="canUseAi" value="ai">{{ t('training_workspace.menu.aiGovernance', '工作区 AI 与扩展') }}</v-tab>
    </v-tabs>
    <WorkspaceEnvironmentSettings v-show="section === 'environment'" embedded />
    <WorkspaceManager v-if="section === 'sessions' && canViewSessions" />
    <WorkspaceAiGovernance v-if="section === 'ai' && canUseAi" />
  </div>
</template>
