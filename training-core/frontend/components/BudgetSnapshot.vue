<template>
  <v-card variant="outlined" class="budget-snapshot">
    <v-card-text>
      <div class="d-flex align-center mb-3">
        <v-icon class="me-2">mdi-chart-pie</v-icon>
        <span class="text-subtitle-2">{{ t('training_core.budgetSnapshot.title', '额度概览') }}</span>
        <v-spacer />
        <v-chip v-if="snapshot?.over_committed" color="warning" size="small" variant="tonal">
          <v-icon start size="x-small">mdi-alert</v-icon>{{ t('training_core.budgetSnapshot.overCommitted', '已超额') }}
        </v-chip>
      </div>

      <div class="d-flex justify-space-between align-center mb-1">
        <span class="text-caption text-medium-emphasis">{{ t('training_core.budgetSnapshot.committed', '已用 + 预留中') }}</span>
        <span class="text-body-2 font-weight-medium">{{ formatHours(committedHours) }} / {{ formatHours(totalHours) }} GPU·h</span>
      </div>
      <div class="budget-snapshot__bar">
        <div class="budget-snapshot__bar-used" :style="{ width: usedPercent + '%' }" />
        <div class="budget-snapshot__bar-reserved" :style="{ width: reservedPercent + '%' }" />
      </div>
      <div class="d-flex justify-space-between text-caption text-medium-emphasis mt-1">
        <span>{{ t('training_core.budgetSnapshot.occupiedPercent', '{percent}% 占用', { percent: totalPercent }) }}</span>
        <span>{{ t('training_core.budgetSnapshot.remaining', '剩余 {hours}', { hours: formatHours(remainingHours) }) }}</span>
      </div>

      <v-row dense class="mt-3">
        <v-col cols="6">
          <div class="budget-snapshot__metric">
            <div class="budget-snapshot__metric-value text-success">{{ formatHours(usedHours) }}</div>
            <div class="text-caption text-medium-emphasis">{{ t('training_core.budgetSnapshot.used', '已使用') }}</div>
          </div>
        </v-col>
        <v-col cols="6">
          <div class="budget-snapshot__metric">
            <div class="budget-snapshot__metric-value text-info">{{ formatHours(reservedHours) }}</div>
            <div class="text-caption text-medium-emphasis">{{ t('training_core.budgetSnapshot.reserved', '预留中') }}</div>
          </div>
        </v-col>
      </v-row>
    </v-card-text>
  </v-card>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

interface BudgetSnapshotValue {
  unlimited?: boolean | string | number | null
  pool_unlimited?: boolean | string | number | null
  pool_total_gpu_hours?: number | string | null
  pool_used_gpu_hours?: number | string | null
  pool_reserved_gpu_hours?: number | string | null
  over_committed?: boolean | string | number | null
}

const props = defineProps<{ snapshot: BudgetSnapshotValue | null }>()
const { t } = useTrainingI18n()

const isUnlimited = computed(() => boolish(props.snapshot?.unlimited) || boolish(props.snapshot?.pool_unlimited))
const totalHours = computed(() => isUnlimited.value ? Infinity : (Number(props.snapshot?.pool_total_gpu_hours) || 0))
const usedHours = computed(() => Number(props.snapshot?.pool_used_gpu_hours) || 0)
const reservedHours = computed(() => Number(props.snapshot?.pool_reserved_gpu_hours) || 0)
const committedHours = computed(() => usedHours.value + reservedHours.value)
const remainingHours = computed(() => isUnlimited.value ? Infinity : Math.max(0, totalHours.value - committedHours.value))

const usedPercent = computed(() => (isUnlimited.value || totalHours.value <= 0) ? 0 : Math.min(100, (usedHours.value / totalHours.value) * 100))
const reservedPercent = computed(() => (isUnlimited.value || totalHours.value <= 0) ? 0 : Math.min(100 - usedPercent.value, (reservedHours.value / totalHours.value) * 100))
const totalPercent = computed(() => isUnlimited.value ? 0 : Math.round(usedPercent.value + reservedPercent.value))

/** 将后端可能返回的 bool/string/number 标志统一为布尔值。 */
function boolish(v: unknown): boolean {
  if (v === true || v === 'true' || v === 1 || v === '1') return true
  return false
}

/** 格式化 GPU 小时，避免小数过长影响卡片布局。 */
function formatHours(n: number): string {
  if (!isFinite(n)) return '∞'
  if (n === 0) return '0'
  if (n < 10) return n.toFixed(2)
  if (n < 100) return n.toFixed(1)
  return Math.round(n).toString()
}
</script>

<style scoped>
.budget-snapshot__bar {
  display: flex;
  height: 10px;
  border-radius: 5px;
  overflow: hidden;
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.budget-snapshot__bar-used {
  background: rgb(var(--v-theme-success));
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.budget-snapshot__bar-reserved {
  background: rgb(var(--v-theme-info));
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.budget-snapshot__metric {
  text-align: center;
  padding: 8px;
  background: rgba(var(--v-theme-surface-variant), 0.3);
  border-radius: 6px;
}

.budget-snapshot__metric-value {
  font-size: 18px;
  font-weight: 600;
  line-height: 1.2;
}
</style>
