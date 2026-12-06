<template>
  <PluginUserIdentity
    class="training-user-identity"
    :user="user"
    :user-id="userId ?? ''"
    :size="size"
    :show-secondary="showSecondary"
    :fallback-name="fallbackName"
  />
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { PluginUserIdentity, type PluginUserIdentitySnapshot } from '@tenon/plugin-ui'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

export type UserIdentitySnapshot = PluginUserIdentitySnapshot

withDefaults(defineProps<{
  user?: UserIdentitySnapshot | null
  userId?: number | string | null
  size?: number | string
  showSecondary?: boolean
}>(), {
  user: null,
  userId: null,
  size: 30,
  showSecondary: true,
})

const { t } = useTrainingI18n()

const fallbackName = computed(() => t(
  'training_core.userIdentity.fallback',
  '未知用户',
))
</script>
