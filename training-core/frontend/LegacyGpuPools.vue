<script setup lang="ts">
import { onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'

const router = useRouter()
const route = useRoute()
onMounted(() => router.replace({ path: '/plugins/training-core/resource-pools', query: route.query, hash: route.hash }))
</script>

<template><v-progress-linear indeterminate /></template>
