<template>
  <section class="project-resource-pool-settings">
    <header class="project-resource-pool-settings__header">
      <div class="project-resource-pool-settings__heading">
        <h2 class="text-subtitle-1">{{ t('training_core.projectDetail.resourcePool.title') }}</h2>
        <span v-if="binding" class="project-resource-pool-settings__badge">
          {{ t('training_core.projectDetail.resourcePool.currentBinding') }}: {{ binding.name }}
        </span>
      </div>
      <v-btn
        icon="mdi-refresh"
        size="small"
        variant="text"
        :loading="loading"
        :disabled="saving || !ready"
        :aria-label="t('training_core.projectDetail.actions.refresh')"
        :title="t('training_core.projectDetail.actions.refresh')"
        @click="load()"
      />
    </header>
    <v-progress-linear v-if="loading" indeterminate height="2" color="primary" :aria-label="t('training_core.common.loading')" />
    <v-alert v-else-if="state !== 'available'" type="warning" variant="tonal" density="compact">
      {{ t(`training_core.projectDetail.resourcePool.errors.${state === 'forbidden' ? 'noPermission' : 'loadFailed'}`) }}
    </v-alert>
    <template v-else>
      <v-alert v-if="saveError" type="error" variant="tonal" density="compact" class="mb-4">
        {{ t('training_core.projectDetail.resourcePool.errors.saveFailed') }}
      </v-alert>
      <div class="project-resource-pool-settings__form">
        <label class="project-resource-pool-settings__label" for="project-resource-pool-select">
          {{ t('training_core.projectDetail.resourcePool.field') }}
        </label>
        <v-select
          id="project-resource-pool-select"
          v-model="selected"
          multiple chips closable-chips
          :items="items"
          item-title="name"
          item-value="slug"
          :item-props="itemProps"
          clearable
          :disabled="saving"
          :placeholder="t('training_core.projectDetail.resourcePool.unset')"
          variant="outlined"
          density="compact"
          hide-details="auto"
        />
      </div>
      <p v-if="pools.length === 0" class="text-body-2 text-medium-emphasis mt-3 mb-0">
        {{ t('training_core.projectDetail.resourcePool.empty') }}
      </p>
      <div class="project-resource-pool-settings__actions">
        <v-btn
          color="primary"
          variant="flat"
          size="small"
          rounded="lg"
          prepend-icon="mdi-content-save-outline"
          :loading="saving"
          :disabled="!canSave"
          @click="save"
        >
          {{ t('training_core.projectDetail.resourcePool.save') }}
        </v-btn>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, toRef } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { useProjectResourcePool } from '../composables/useProjectResourcePool.ts'
import type { ProjectResourcePoolBinding } from '../composables/projectResourcePool.ts'
const props = defineProps<{ projectId: string; ready: boolean; active: boolean; binding: ProjectResourcePoolBinding | null }>()
const emit = defineEmits<{ updated: [ProjectResourcePoolBinding | null] }>()
const { t } = useTrainingI18n()
const { original, pools, selected, state, loading, saving, saveError, canSave, load, save } = useProjectResourcePool({ projectId: toRef(props, 'projectId'), ready: toRef(props, 'ready'), active: toRef(props, 'active'), binding: toRef(props, 'binding'), updated: value => emit('updated', value) })
const items = computed(() => [...original.value.filter(pool => !pools.value.some(item => item.slug === pool.slug)).map(pool => ({ ...pool, unavailable: true })), ...pools.value])
const itemProps = (item: ProjectResourcePoolBinding & { unavailable?: boolean }) => ({ disabled: item.unavailable === true && !selected.value.includes(item.slug) })
</script>

<style scoped>
.project-resource-pool-settings {
  width: 100%;
  min-width: 0;
}

.project-resource-pool-settings__header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 12px;
  margin-bottom: 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}

.project-resource-pool-settings__heading {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  flex: 1 1 240px;
  min-width: 0;
}

.project-resource-pool-settings__header h2 {
  margin: 0;
}

.project-resource-pool-settings__badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.12);
  color: rgb(var(--v-theme-primary));
  font-size: 11.5px;
  font-weight: 600;
}

.project-resource-pool-settings__form {
  display: grid;
  gap: 6px;
  width: 100%;
  max-width: 480px;
}

.project-resource-pool-settings__label {
  color: rgba(var(--v-theme-on-surface), 0.84);
  font-size: 13px;
  font-weight: 600;
}

.project-resource-pool-settings__actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 20px;
  padding-top: 14px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
}
</style>
