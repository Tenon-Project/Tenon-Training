<script setup lang="ts">
import { computed } from 'vue'
import { useWorkspaceApi } from './composables/useWorkspaceApi.ts'
import WorkspaceAiGovernance from './WorkspaceAiGovernance.vue'

const { hasPermission } = useWorkspaceApi()
const canUseAi = computed(() => hasPermission('plugin.training-workspace.workspace.inference.use'))
</script>

<template>
  <WorkspaceAiGovernance v-if="canUseAi" />
</template>
