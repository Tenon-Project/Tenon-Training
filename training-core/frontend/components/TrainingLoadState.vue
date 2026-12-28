<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = withDefaults(defineProps<{
  tone?: 'error' | 'warning' | 'forbidden'
  icon?: string
  title: string
  description?: string
  retryLabel?: string
  showRetry?: boolean
  loading?: boolean
  surface?: boolean
  compact?: boolean
}>(), {
  tone: 'error',
  showRetry: true,
  loading: false,
  surface: false,
  compact: false,
})

const emit = defineEmits<{
  retry: []
}>()

const { t } = useTrainingI18n()

const resolvedIcon = computed(() => {
  if (props.icon) return props.icon
  if (props.tone === 'forbidden') return 'mdi-lock-outline'
  if (props.tone === 'warning') return 'mdi-alert-circle-outline'
  return 'mdi-cloud-alert-outline'
})

const resolvedRetryLabel = computed(() => (
  props.retryLabel || t('training_core.common.actions.retry', '重试')
))
</script>

<template>
  <div
    class="training-load-state"
    :class="[
      `training-load-state--${tone}`,
      {
        'training-load-state--surface': surface,
        'training-load-state--compact': compact,
      },
    ]"
    :role="tone === 'forbidden' ? 'status' : 'alert'"
  >
    <StateIllustration v-if="!compact && !icon && tone !== 'warning'" :name="tone === 'forbidden' ? 'no-permission' : 'error'" :width="148" />
    <span v-else class="training-load-state__icon" aria-hidden="true">
      <v-icon :icon="resolvedIcon" :size="compact ? 22 : 26" />
    </span>
    <p class="training-load-state__title">{{ title }}</p>
    <p v-if="description" class="training-load-state__desc">{{ description }}</p>
    <v-btn
      v-if="showRetry"
      class="training-load-state__retry"
      color="primary"
      variant="tonal"
      size="small"
      rounded="lg"
      prepend-icon="mdi-refresh"
      :loading="loading"
      @click="emit('retry')"
    >
      {{ resolvedRetryLabel }}
    </v-btn>
  </div>
</template>

<style scoped>
.training-load-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 52px 20px;
  text-align: center;
}

.training-load-state--compact {
  padding: 32px 16px;
}

.training-load-state--surface {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: var(--sm-radius, 10px);
  background: rgb(var(--v-theme-surface));
}

.training-load-state__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 52px;
  height: 52px;
  margin-bottom: 4px;
  border-radius: 14px;
  background: rgba(var(--v-theme-error), 0.08);
  color: rgb(var(--v-theme-error));
}

.training-load-state--compact .training-load-state__icon {
  width: 44px;
  height: 44px;
  border-radius: 12px;
}

.training-load-state--warning .training-load-state__icon {
  background: rgba(var(--v-theme-warning), 0.12);
  color: rgb(var(--v-theme-warning));
}

.training-load-state--forbidden .training-load-state__icon {
  background: rgba(var(--v-theme-surface-variant), 0.55);
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.training-load-state__title {
  margin: 0;
  max-width: 460px;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.45;
}

.training-load-state__desc {
  margin: 0;
  max-width: 440px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: 13px;
  line-height: 1.5;
}

.training-load-state__retry {
  margin-top: 6px;
}
</style>
