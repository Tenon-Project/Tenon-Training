<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'

defineOptions({ inheritAttrs: false })
defineProps<{ modelValue: boolean; width: number; label: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: boolean] }>()
const mobile = ref(typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 1023px)').matches)
let media: MediaQueryList | null = null
function update(): void { mobile.value = Boolean(media?.matches) }
onMounted(() => {
  if (typeof window.matchMedia !== 'function') return
  media = window.matchMedia('(max-width: 1023px)')
  update()
  media.addEventListener('change', update)
})
onBeforeUnmount(() => { media?.removeEventListener('change', update) })
</script>

<template>
  <v-bottom-sheet v-if="mobile" v-bind="$attrs" :model-value="modelValue" :aria-label="label" :close-on-back="false" class="sm-bottom-sheet workspace-responsive-panel" @update:model-value="emit('update:modelValue', $event)">
    <div class="sm-bottom-sheet__surface">
      <slot :mobile="true" />
    </div>
  </v-bottom-sheet>
  <v-navigation-drawer v-else v-bind="$attrs" :model-value="modelValue" :aria-label="label" :width="width" temporary location="right" class="workspace-responsive-panel" @update:model-value="emit('update:modelValue', $event)">
    <slot :mobile="false" />
  </v-navigation-drawer>
</template>

<style scoped>
.workspace-responsive-panel :deep(.v-navigation-drawer__content) { display: flex; flex-direction: column; overflow: hidden; }
</style>
