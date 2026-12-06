<template>
  <div class="training-key-value-editor">
    <div v-if="modelValue.length === 0" class="training-key-value-editor__empty">
      {{ emptyText }}
    </div>
    <div v-for="(pair, index) in modelValue" :key="index" class="training-key-value-editor__row">
      <v-text-field
        :model-value="pair[0]"
        :label="keyLabel"
        :placeholder="keyPlaceholder"
        density="compact"
        variant="outlined"
        hide-details
        @update:model-value="value => updatePair(index, 0, String(value ?? ''))"
      />
      <v-text-field
        :model-value="pair[1]"
        :label="valueLabel"
        :placeholder="valuePlaceholder"
        density="compact"
        variant="outlined"
        hide-details
        @update:model-value="value => updatePair(index, 1, String(value ?? ''))"
      />
      <v-btn
        icon="mdi-delete-outline"
        size="small"
        variant="text"
        density="compact"
        rounded="lg"
        color="error"
        :title="removeLabel"
        @click="removePair(index)"
      />
    </div>
    <v-btn size="small" color="default" variant="tonal" rounded="lg" prepend-icon="mdi-plus" @click="addPair">
      {{ addLabel }}
    </v-btn>
  </div>
</template>

<script setup lang="ts">
export type KeyValuePair = [string, string]

const props = defineProps<{
  modelValue: KeyValuePair[]
  keyLabel: string
  valueLabel: string
  keyPlaceholder: string
  valuePlaceholder: string
  addLabel: string
  removeLabel: string
  emptyText: string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: KeyValuePair[]]
}>()

/** 更新指定键值对，始终生成新数组避免直接修改父组件状态。 */
function updatePair(index: number, position: 0 | 1, value: string): void {
  const next = props.modelValue.map((pair, pairIndex): KeyValuePair => (
    pairIndex === index
      ? position === 0 ? [value, pair[1]] : [pair[0], value]
      : [pair[0], pair[1]]
  ))
  emit('update:modelValue', next)
}

/** 添加一行空键值对。 */
function addPair(): void {
  emit('update:modelValue', [...props.modelValue, ['', '']])
}

/** 删除指定键值对。 */
function removePair(index: number): void {
  emit('update:modelValue', props.modelValue.filter((_pair, pairIndex) => pairIndex !== index))
}
</script>

<style scoped>
.training-key-value-editor {
  display: grid;
  gap: 8px;
}

.training-key-value-editor__row {
  display: grid;
  grid-template-columns: minmax(160px, 0.8fr) minmax(220px, 1.4fr) 36px;
  gap: 8px;
  align-items: center;
}

.training-key-value-editor__empty {
  padding: 8px 0;
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 13px;
}

@media (max-width: 600px) {
  .training-key-value-editor__row {
    grid-template-columns: 1fr 36px;
  }

  .training-key-value-editor__row :deep(.v-input:nth-child(2)) {
    grid-column: 1 / -1;
    grid-row: 2;
  }
}
</style>
