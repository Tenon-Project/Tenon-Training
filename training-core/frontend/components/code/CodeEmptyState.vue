<template>
  <section class="code-empty-state">
    <span class="code-empty-state__icon" aria-hidden="true">
      <v-icon :icon="icon" size="26" />
    </span>
    <div class="code-empty-state__body" role="status">
      <h3>{{ title }}</h3>
      <p v-if="description">{{ description }}</p>
    </div>
    <div v-if="$slots.actions" class="code-empty-state__actions">
      <slot name="actions" />
    </div>
  </section>
</template>

<script setup lang="ts">
withDefaults(defineProps<{
  icon: string
  title: string
  description?: string
}>(), { description: '' })
</script>

<style scoped>
.code-empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 44px 24px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.7);
  text-align: center;
}

.code-empty-state__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
}

.code-empty-state__body {
  max-width: 460px;
  min-width: 0;
}

.code-empty-state__body h3 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
}

.code-empty-state__body p {
  margin: 6px 0 0;
  font-size: 13px;
  line-height: 1.55;
  overflow-wrap: anywhere;
}

.code-empty-state__actions {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 6px;
}

@media (max-width: 600px) {
  .code-empty-state { padding: 28px 16px; }
  .code-empty-state__actions { width: 100%; }
}
</style>
