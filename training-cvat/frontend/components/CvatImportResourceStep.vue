<script setup lang="ts">
import { computed } from 'vue'
import type { CvatResourceSummary } from '../cvatImportTypes.ts'
import { useCvatI18n } from '../composables/useCvatI18n.ts'

const props = defineProps<{
  projects: CvatResourceSummary[]
  tasks: CvatResourceSummary[]
  busy: boolean
  tasksLoading: boolean
  tasksError: boolean
  sourceLocked?: boolean
}>()

const emit = defineEmits<{
  back: []
  next: []
  retryTasks: []
}>()

const sourceKind = defineModel<'project' | 'task'>('sourceKind', { required: true })
const projectId = defineModel<number | null>('projectId', { required: true })
const taskId = defineModel<number>('taskId', { required: true })
const { t } = useCvatI18n()

const selectedProject = computed(() => props.projects.find(item => item.id === Number(projectId.value)) || null)
const selectedTask = computed(() => props.tasks.find(item => item.id === Number(taskId.value)) || null)
const selectedResource = computed(() => sourceKind.value === 'project' ? selectedProject.value : selectedTask.value)
const canContinue = computed(() => Boolean(selectedResource.value))

function formatUpdatedAt(value?: string) {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString()
}
</script>

<template>
  <section class="cvat-step-panel" aria-labelledby="cvat-resource-step-title">
    <header class="cvat-step-header text-wrap">
      <v-avatar color="primary" size="36" variant="tonal">2</v-avatar>
      <div>
        <div id="cvat-resource-step-title" class="text-h6">{{ t('training_cvat.resourceStep.title', '选择要训练的数据') }}</div>
      </div>
    </header>

    <div class="cvat-step-body">
      <v-radio-group v-model="sourceKind" :disabled="sourceLocked" class="mt-0" hide-details>
        <v-row>
          <v-col cols="12" md="6">
            <v-sheet class="cvat-choice-card pa-4" rounded="lg" border>
              <v-radio value="project" :label="t('training_cvat.resourceStep.projectOption.title', '导入整个 Project')" color="primary" />
              <p class="text-body-2 text-medium-emphasis ms-8 mb-0">
                {{ t('training_cvat.resourceStep.projectOption.description', '适合完整训练集') }}
              </p>
            </v-sheet>
          </v-col>
          <v-col cols="12" md="6">
            <v-sheet class="cvat-choice-card pa-4" rounded="lg" border>
              <v-radio value="task" :label="t('training_cvat.resourceStep.taskOption.title', '只导入一个 Task')" color="primary" />
              <p class="text-body-2 text-medium-emphasis ms-8 mb-0">
                {{ t('training_cvat.resourceStep.taskOption.description', '适合小批次或增量标注') }}
              </p>
            </v-sheet>
          </v-col>
        </v-row>
      </v-radio-group>

      <v-autocomplete
        v-model="projectId"
        data-testid="cvat-project-select"
        :items="props.projects"
        item-title="name"
        item-value="id"
        :label="t('training_cvat.resourceStep.projectLabel', 'CVAT Project')"
        variant="outlined"
        density="comfortable"
        hide-details="auto"
        required
        :clearable="!sourceLocked"
        :readonly="sourceLocked"
        prepend-inner-icon="mdi-folder-multiple-image"
        :loading="props.busy"
        :no-data-text="t('training_cvat.resourceStep.projectEmpty', '当前连接下没有可用 Project')"
        class="mt-5"
      />

      <v-autocomplete
        v-if="sourceKind === 'task'"
        v-model="taskId"
        data-testid="cvat-task-select"
        :items="props.tasks"
        item-title="name"
        item-value="id"
        :label="t('training_cvat.resourceStep.taskLabel', 'CVAT Task')"
        variant="outlined"
        density="comfortable"
        hide-details="auto"
        required
        :clearable="!sourceLocked"
        :readonly="sourceLocked"
        prepend-inner-icon="mdi-checkbox-marked-circle-auto-outline"
        :disabled="!projectId"
        :loading="props.tasksLoading"
        :no-data-text="t('training_cvat.resourceStep.taskEmpty', '所选 Project 下没有可用 Task')"
        class="mt-4"
      />

      <v-alert v-if="props.tasksError" type="error" variant="tonal" class="mt-4" role="alert">
        <div class="font-weight-medium">{{ t('training_cvat.resourceStep.tasksError.title', '无法读取所选 Project 的 Task') }}</div>
        <div class="text-body-2 mb-3">{{ t('training_cvat.resourceStep.tasksError.description', 'Task 列表加载失败，当前没有可确认的数据。') }}</div>
        <v-btn variant="outlined" color="error" prepend-icon="mdi-refresh" :loading="props.tasksLoading" @click="emit('retryTasks')">
          {{ t('training_cvat.resourceStep.tasksError.retry', '重新加载 Task') }}
        </v-btn>
      </v-alert>

      <v-alert v-if="selectedResource" type="info" variant="tonal" class="mt-4">
        <div class="font-weight-medium">{{ t('training_cvat.resourceStep.selected', '已选择：{name}', { name: selectedResource.name }) }}</div>
        <div v-if="formatUpdatedAt(selectedResource.updated_date)" class="text-body-2">
          {{ t('training_cvat.resourceStep.updatedAt', 'CVAT 最近更新于 {time}', { time: formatUpdatedAt(selectedResource.updated_date) }) }}
        </div>
      </v-alert>
    </div>

    <div class="cvat-step-divider" />
    <footer class="cvat-step-actions">
      <v-btn variant="text" prepend-icon="mdi-arrow-left" @click="emit('back')">{{ t('training_cvat.resourceStep.actions.back', '返回连接') }}</v-btn>
      <v-spacer />
      <v-btn color="primary" append-icon="mdi-arrow-right" :disabled="!canContinue" @click="emit('next')">
        {{ t('training_cvat.resourceStep.actions.next', '下一步：选择训练模板') }}
      </v-btn>
    </footer>
  </section>
</template>

<style scoped>
.cvat-step-panel {
  overflow: visible;
  background: transparent;
}

.cvat-step-header {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 0 12px;
}

.cvat-step-body {
  padding: 0 0 16px;
}

.cvat-step-divider {
  border-top: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}

.cvat-step-actions {
  display: flex;
  align-items: center;
  padding: 16px 0 0;
}

.cvat-choice-card {
  min-height: 112px;
  background: rgb(var(--v-theme-surface));
}

@media (max-width: 599px) {
  .cvat-step-actions {
    align-items: stretch;
  }

  .cvat-step-actions :deep(.v-spacer) {
    display: none;
  }

  .cvat-step-actions :deep(.v-btn) {
    width: 100%;
  }
}
</style>
