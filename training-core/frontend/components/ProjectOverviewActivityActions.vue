<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{ kind: 'experiment' | 'job'; loading: boolean; readState: 'available' | 'forbidden' | 'error' }>()
const emit = defineEmits<{ all: [] }>()
const { t } = useTrainingI18n()
const ready = computed(() => !props.loading && props.readState === 'available')
const prefix = computed(() => `training_core.projectDetail.overview.${props.kind === 'experiment' ? 'latestExperiment' : 'latestJob'}`)
</script>

<template>
  <div v-if="readState === 'available'" class="sm-row-actions" @click.stop>
    <v-btn variant="text" size="small" append-icon="mdi-chevron-right" :disabled="!ready"
      :aria-label="t(`${prefix}.viewAll`)" @click="ready && emit('all')">
      {{ t(`${prefix}.viewAll`) }}
    </v-btn>
  </div>
</template>
