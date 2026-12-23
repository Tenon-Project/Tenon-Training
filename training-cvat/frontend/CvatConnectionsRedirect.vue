<script setup lang="ts">
import { onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { cvatProjectSettingsUrl } from './composables/cvatProjectSettings.ts'
const props = defineProps<{ projectId: string }>()
const router = useRouter()
onMounted(() => { void router.replace(cvatProjectSettingsUrl(props.projectId)) })
</script>
<template><v-progress-linear indeterminate color="primary" /></template>
