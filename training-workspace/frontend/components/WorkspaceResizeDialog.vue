<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'

const props = defineProps<{
  modelValue: boolean
  workspace: {
    id: string
    name: string
    version: number
    disk_quota_bytes: number
    disk_quota_inodes: number
  } | null
  loading: boolean
}>()
const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  submit: [value: { diskBytes: number; diskInodes: number; reason: string }]
}>()
const { t } = useWorkspaceI18n()

const diskGiB = ref(0)
const diskInodes = ref(0)
const reason = ref('')
const currentGiB = computed(() => Math.ceil((props.workspace?.disk_quota_bytes || 0) / 1024 ** 3))
const currentInodes = computed(() => props.workspace?.disk_quota_inodes || 0)

watch(() => props.modelValue, open => {
  if (open) {
    diskGiB.value = currentGiB.value + 1
    diskInodes.value = currentInodes.value
    reason.value = ''
  }
})

function submit() {
  if (
    !Number.isSafeInteger(diskGiB.value)
    || !Number.isSafeInteger(diskInodes.value)
    || diskGiB.value < currentGiB.value
    || diskInodes.value < currentInodes.value
    || (diskGiB.value === currentGiB.value && diskInodes.value === currentInodes.value)
    || !reason.value.trim()
  ) return
  emit('submit', {
    diskBytes: diskGiB.value * 1024 ** 3,
    diskInodes: diskInodes.value,
    reason: reason.value.trim(),
  })
}
</script>

<template>
  <v-dialog :model-value="modelValue" max-width="520" @update:model-value="emit('update:modelValue', $event)">
    <v-card>
      <v-card-title>{{ t('training_workspace.resize.title', '调整存储 · {name}', { name: workspace?.name || t('training_workspace.manager.workspaceFallback', '编辑会话') }) }}</v-card-title>
      <v-card-text>
        <v-alert type="info" variant="tonal" class="mb-4">{{ t('training_workspace.resize.hint', '仅已停止的会话支持扩容存储配额。') }}</v-alert>
        <v-text-field v-model.number="diskGiB" type="number" :min="currentGiB" :label="t('training_workspace.resize.disk', '存储空间 (GiB)')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
        <v-text-field v-model.number="diskInodes" type="number" :min="currentInodes" :label="t('training_workspace.resize.inodes', 'inode 限额')" variant="outlined" density="comfortable" hide-details="auto" required class="mb-3" />
        <v-textarea v-model.trim="reason" :label="t('training_workspace.resize.reason', '调整原因')" variant="outlined" density="comfortable" hide-details="auto" required rows="3" />
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn :disabled="loading" @click="emit('update:modelValue', false)">{{ t('training_workspace.manager.actions.cancel', '取消') }}</v-btn>
        <v-btn color="primary" :loading="loading" @click="submit">{{ t('training_workspace.resize.confirm', '确认调整') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>
