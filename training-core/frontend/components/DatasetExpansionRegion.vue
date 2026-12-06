<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps<{ expanded: boolean }>()
const emit = defineEmits<{ collapsed: [] }>()
const content = ref<HTMLElement | null>(null)
const height = ref(0)
let observer: ResizeObserver | null = null
let destroyed = false

function measure(): void {
  if (destroyed) return
  height.value = props.expanded ? (content.value?.getBoundingClientRect().height ?? 0) : 0
}
function onTransitionEnd(event: TransitionEvent): void {
  if (event.propertyName === 'height' && !props.expanded) emit('collapsed')
}
watch(() => props.expanded, measure, { flush: 'post' })
onMounted(() => {
  observer = new ResizeObserver(measure)
  if (content.value) observer.observe(content.value)
  measure()
})
onUnmounted(() => { destroyed = true; observer?.disconnect() })
</script>

<template>
  <div class="sm-expand-content sm-expand-content--measured" :style="{ height: `${height}px` }" @transitionend.self="onTransitionEnd">
    <div ref="content"><slot /></div>
  </div>
</template>
