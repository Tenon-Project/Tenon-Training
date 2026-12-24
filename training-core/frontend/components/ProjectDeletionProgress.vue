<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

export interface ProjectDeletionProgress {
  phase: 'awaiting_approval' | 'awaiting_execution' | 'workspaces' | 'repositories' | 'finalizing' | 'failed'
  workspaces: { total: number; completed: number }
  recovery_points: { total: number; completed: number }
  repositories: { total: number; completed: number }
  reason?: string
  items?: { id: string; name?: string; phase: string; step?: string; completed: boolean }[]
}

const props = defineProps<{ progress?: ProjectDeletionProgress | null; state?: string | null; detailed?: boolean }>()
const { t } = useTrainingI18n()
const sections = computed(() => [
  { key: 'workspaces', label: t('training_core.projectDelete.preview.groups.workspaces', '工作区'), counts: props.progress?.workspaces },
  { key: 'recovery_points', label: t('training_core.projectDelete.preview.groups.recovery_points', '恢复点'), counts: props.progress?.recovery_points },
  { key: 'repositories', label: t('training_core.projectDelete.preview.groups.repositories', '专属代码仓库'), counts: props.progress?.repositories },
])
const totals = computed(() => {
  if (!props.progress || sections.value.some(({counts}) => !counts || !Number.isSafeInteger(counts.total) || !Number.isSafeInteger(counts.completed) || counts.completed < 0 || counts.total < counts.completed)) return null
  return sections.value.reduce((sum, { counts }) => ({ total: sum.total + counts!.total, completed: sum.completed + counts!.completed }), { total: 0, completed: 0 })
})
const phase = computed(() => props.progress?.phase || (props.state === 'pending_approval' ? 'awaiting_approval' : props.state === 'awaiting_execution' ? 'awaiting_execution' : props.state === 'failed' ? 'failed' : ''))
const labels = computed<Record<string, string>>(() => ({
  awaiting_approval: t('training_core.projectDelete.progress.awaitingApproval', '等待审批'),
  awaiting_execution: t('training_core.projectDelete.progress.awaitingExecution', '已批准，等待执行'),
  workspaces: t('training_core.projectDelete.progress.workspaces', '正在回收工作区及恢复点'),
  repositories: t('training_core.projectDelete.progress.repositories', '正在回收专属代码仓库'),
  finalizing: t('training_core.projectDelete.progress.finalizing', '正在清理项目关联数据'),
  failed: t('training_core.projectDelete.states.failed', '无法删除'),
}))
const assetsComplete = computed(() => !!totals.value?.total && totals.value.completed === totals.value.total && ['workspaces', 'repositories', 'finalizing'].includes(phase.value))
const label = computed(() => (assetsComplete.value ? labels.value.finalizing : labels.value[phase.value]) || t('training_core.projectDelete.states.reclaiming', '正在回收项目资源'))
const hasCounts = computed(() => !!totals.value?.total && !['awaiting_approval', 'awaiting_execution'].includes(phase.value))
const determinate = computed(() => hasCounts.value && !assetsComplete.value && !['finalizing', 'failed'].includes(phase.value))
const value = computed(() => determinate.value && totals.value ? 100 * totals.value.completed / totals.value.total : 0)
const itemsFor = (key: string) => props.progress?.items?.filter(item => item.phase === key) || []
const stepNames = computed<Record<string, string>>(() => ({
  waiting: t('training_core.projectDelete.progress.steps.waiting', '等待处理'),
  queued: t('training_core.projectDelete.progress.steps.queued', '已排队'),
  recovery_points: t('training_core.projectDelete.progress.steps.recoveryPoints', '清理恢复点'),
  volume: t('training_core.projectDelete.progress.steps.volume', '回收存储卷'),
  ledger: t('training_core.projectDelete.progress.steps.ledger', '结算存储额度'),
  completed: t('training_core.projectDelete.progress.steps.completed', '已完成'),
  reserved: t('training_core.projectDelete.progress.steps.reserved', '已保留处理记录'),
  checked: t('training_core.projectDelete.progress.steps.checked', '已校验关联'),
  archived: t('training_core.projectDelete.progress.steps.archived', '已归档'),
  deleted: t('training_core.projectDelete.progress.steps.deleted', '已删除'),
  blocked: t('training_core.projectDelete.progress.steps.blocked', '处理受阻'),
  unknown: t('training_core.projectDelete.progress.steps.unknown', '暂无法确认'),
}))
function itemStep(item: NonNullable<ProjectDeletionProgress['items']>[number]): string {
  return stepNames.value[item.step || ''] || (item.completed ? stepNames.value.completed : stepNames.value.unknown)
}

</script>

<template>
  <div class="project-deletion-progress" :class="{ 'project-deletion-progress--detailed': detailed }" data-test="project-deletion-progress">
    <v-progress-linear v-if="phase !== 'failed'" :model-value="value" :indeterminate="!determinate" color="warning"
      :height="detailed ? 6 : 4" rounded :aria-label="label" />
    <div class="project-deletion-progress__meta" aria-live="polite">
      <span>{{ label }}</span>
      <span v-if="hasCounts && totals">{{ t('training_core.projectDelete.progress.count', '{completed}/{total} 项', totals) }}</span>
    </div>
    <template v-if="detailed">
      <dl v-if="totals && hasCounts" class="project-deletion-progress__groups">
        <template v-for="group in sections" :key="group.key">
          <dt>{{ group.label }}</dt><dd>{{ group.counts?.completed }}/{{ group.counts?.total }}</dd>
        </template>
      </dl>
      <details v-for="group in sections.filter(group => itemsFor(group.key).length)" :key="group.key">
        <summary>{{ group.label }}</summary>
        <ul><li v-for="item in itemsFor(group.key)" :key="item.id">
          <v-icon size="small" :color="item.completed ? 'success' : 'medium-emphasis'" :icon="item.completed ? 'mdi-check-circle-outline' : 'mdi-progress-clock'" />
          <span>{{ item.name || item.id || t('training_core.projectDelete.progress.unnamed', '资源') }}</span>
          <small>{{ itemStep(item) }}</small>
        </li></ul>
      </details>
      <v-alert v-if="progress?.reason" :type="phase === 'failed' ? 'error' : 'info'" density="compact" variant="tonal">{{ progress.reason }}</v-alert>
    </template>
  </div>
</template>

<style scoped>
.project-deletion-progress { display: grid; gap: 5px; min-inline-size: 0; max-inline-size: 220px; margin-block-start: 6px; }
.project-deletion-progress--detailed { max-inline-size: none; gap: 12px; }
.project-deletion-progress__meta { display: flex; align-items: start; justify-content: space-between; flex-wrap: wrap; gap: 2px 8px; font-size: .75rem; line-height: 1.4; }
.project-deletion-progress__meta > :last-child { font-variant-numeric: tabular-nums; }
.project-deletion-progress__groups { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px 12px; font-size: .875rem; }
.project-deletion-progress__groups dd { margin: 0; font-variant-numeric: tabular-nums; }
.project-deletion-progress details ul { padding-inline-start: 20px; overflow-wrap: anywhere; }
.project-deletion-progress details li { display: flex; align-items: start; gap: 6px; margin-block: 6px; }
.project-deletion-progress details li span { min-inline-size: 0; flex: 1; }
.project-deletion-progress details li small { color: rgba(var(--v-theme-on-surface), .68); flex: 0 0 auto; max-inline-size: 40%; }
</style>
