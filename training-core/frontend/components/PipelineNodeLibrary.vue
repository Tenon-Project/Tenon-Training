<template>
  <aside class="pipeline-node-library" :aria-label="t('training_core.pipelines.editor.libraryAria')">
    <div class="pipeline-node-library__heading">
      <h2>{{ t('training_core.pipelines.editor.libraryTitle') }}</h2>
    </div>

    <v-text-field
      v-model="search"
      class="pipeline-node-library__search"
      density="compact"
      variant="outlined"
      hide-details
      prepend-inner-icon="mdi-magnify"
      :label="t('training_core.pipelines.editor.librarySearch')"
    />

    <section v-for="group in filteredGroups" :key="group.key" class="pipeline-node-library__group">
      <h3>{{ group.label }}</h3>
      <button
        v-for="item in group.items"
        :key="item.key"
        type="button"
        class="pipeline-node-library__item"
        :disabled="!canWrite"
        @click="emit('add', item.kind)"
      >
        <v-icon :icon="item.icon" :color="item.color" size="20" aria-hidden="true" />
        <span>
          <strong>{{ item.label }}</strong>
          <small>{{ item.description }}</small>
        </span>
        <v-icon icon="mdi-plus" size="16" aria-hidden="true" />
      </button>
    </section>

    <p class="pipeline-node-library__footer text-caption text-medium-emphasis">
      {{ canWrite ? t('training_core.pipelines.editor.libraryFooter') : t('training_core.pipelines.editor.readOnlyLibrary') }}
    </p>
  </aside>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

type PipelineNodeKind = 'task' | 'conditional'

interface LibraryItem {
  key: string
  kind: PipelineNodeKind
  label: string
  description: string
  icon: string
  color: string
}

interface LibraryGroup {
  key: string
  label: string
  items: LibraryItem[]
}

const props = defineProps<{ canWrite: boolean }>()
const emit = defineEmits<{ add: [kind: PipelineNodeKind] }>()
const { t } = useTrainingI18n()
const search = ref('')

const groups = computed<LibraryGroup[]>(() => [
  {
    key: 'tasks',
    label: t('training_core.pipelines.editor.libraryTasks'),
    items: [
      {
        key: 'task',
        kind: 'task',
        label: t('training_core.pipelines.editor.taskNode'),
        description: t('training_core.pipelines.editor.taskNodeHint'),
        icon: 'mdi-dumbbell',
        color: 'primary',
      },
    ],
  },
  {
    key: 'control',
    label: t('training_core.pipelines.editor.libraryControl'),
    items: [
      {
        key: 'conditional',
        kind: 'conditional',
        label: t('training_core.pipelines.editor.conditionalNode'),
        description: t('training_core.pipelines.editor.conditionalNodeHint'),
        icon: 'mdi-source-branch',
        color: 'secondary',
      },
    ],
  },
])

const filteredGroups = computed(() => {
  const query = search.value.trim().toLocaleLowerCase()
  if (!query) return groups.value
  return groups.value
    .map(group => ({ ...group, items: group.items.filter(item => `${item.label} ${item.description}`.toLocaleLowerCase().includes(query)) }))
    .filter(group => group.items.length > 0)
})

void props
</script>

<style scoped>
.pipeline-node-library {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 14px;
  padding: 18px;
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-theme-on-surface), var(--sm-card-border-opacity));
  border-radius: 12px;
}

.pipeline-node-library__heading h2,
.pipeline-node-library__group h3 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.9rem;
  font-weight: 700;
}

.pipeline-node-library__heading {
  display: grid;
  gap: 4px;
}

.pipeline-node-library__group {
  display: grid;
  gap: 8px;
}

.pipeline-node-library__item {
  display: grid;
  grid-template-columns: 24px minmax(0, 1fr) 16px;
  gap: 8px;
  align-items: center;
  width: 100%;
  padding: 10px;
  color: rgb(var(--v-theme-on-surface));
  text-align: left;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 9px;
  cursor: pointer;
}

.pipeline-node-library__item:hover:not(:disabled),
.pipeline-node-library__item:focus-visible:not(:disabled) {
  border-color: rgb(var(--v-theme-primary));
  outline: none;
}

.pipeline-node-library__item:disabled {
  cursor: not-allowed;
  opacity: 0.58;
}

.pipeline-node-library__item span {
  display: grid;
  min-width: 0;
  gap: 2px;
}

.pipeline-node-library__item strong,
.pipeline-node-library__item small {
  overflow-wrap: anywhere;
  white-space: normal;
}

.pipeline-node-library__item strong {
  font-size: 0.78rem;
  font-weight: 600;
}

.pipeline-node-library__item small {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.68rem;
}

.pipeline-node-library__footer {
  margin: auto 0 0;
  line-height: 1.45;
}
</style>
