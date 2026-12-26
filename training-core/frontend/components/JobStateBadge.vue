<template>
  <v-chip :color="entry.color" :prepend-icon="entry.icon" size="small" variant="tonal">
    {{ t(entry.labelKey, entry.fallback) }}
  </v-chip>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

const props = defineProps<{ state: string }>()
const { t } = useTrainingI18n()

interface JobStateBadgeEntry {
  labelKey: string
  fallback: string
  color: string
  icon?: string
}

const STATE_MAP: Record<string, JobStateBadgeEntry> = {
  queued: { labelKey: 'training_core.jobStates.queued', fallback: '排队中', color: 'on-surface-variant', icon: 'mdi-clock-outline' },
  pending_approval: { labelKey: 'training_core.jobStates.pendingApproval', fallback: '等待审批', color: 'orange', icon: 'mdi-clock-alert-outline' },
  pending_approval_unavailable: { labelKey: 'training_core.jobStates.pendingApprovalUnavailable', fallback: '审批不可用', color: 'orange-darken-2', icon: 'mdi-alert-circle-outline' },
  blocked_no_runner: { labelKey: 'training_core.jobStates.blockedNoRunner', fallback: '无可用 runner', color: 'orange', icon: 'mdi-server-network-off' },
  allocating: { labelKey: 'training_core.jobStates.allocating', fallback: '分配资源中', color: 'blue', icon: 'mdi-cog-outline' },
  scheduling: { labelKey: 'training_core.jobStates.scheduling', fallback: '调度中', color: 'blue', icon: 'mdi-cog-outline' },
  initializing: { labelKey: 'training_core.jobStates.initializing', fallback: '初始化中', color: 'blue', icon: 'mdi-progress-clock' },
  scheduled: { labelKey: 'training_core.jobStates.scheduled', fallback: '已调度', color: 'blue', icon: 'mdi-calendar-check' },
  dispatching: { labelKey: 'training_core.jobStates.dispatching', fallback: '派发中', color: 'blue', icon: 'mdi-send-outline' },
  running: { labelKey: 'training_core.jobStates.running', fallback: '运行中', color: 'cyan', icon: 'mdi-play-circle-outline' },
  finalizing: { labelKey: 'training_core.jobStates.finalizing', fallback: '收尾中', color: 'blue', icon: 'mdi-progress-clock' },
  completed: { labelKey: 'training_core.jobStates.completed', fallback: '已完成', color: 'green', icon: 'mdi-check-circle-outline' },
  failed: { labelKey: 'training_core.jobStates.failed', fallback: '失败', color: 'red', icon: 'mdi-alert-circle-outline' },
  cancelled: { labelKey: 'training_core.jobStates.cancelled', fallback: '已取消', color: 'on-surface-variant', icon: 'mdi-cancel' },
  preempted: { labelKey: 'training_core.jobStates.preempted', fallback: '被抢占', color: 'amber', icon: 'mdi-pause-circle-outline' },
  deleted: { labelKey: 'training_core.jobStates.deleted', fallback: '已删除', color: 'on-surface-variant', icon: 'mdi-trash-can-outline' },
}

const entry = computed<JobStateBadgeEntry>(() => STATE_MAP[props.state] ?? { labelKey: props.state, fallback: props.state, color: 'on-surface-variant' })
</script>
