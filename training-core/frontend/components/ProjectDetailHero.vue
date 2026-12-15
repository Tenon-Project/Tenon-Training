<template>
  <section class="project-detail-hero">
    <div class="project-detail-hero__breadcrumb">
      <v-btn
        class="project-detail-hero__back-btn"
        icon="mdi-arrow-left"
        color="default"
        variant="text"
        density="comfortable"
        rounded="lg"
        size="small"
        :aria-label="t('training_core.projectDetail.hero.backAria', '返回训练项目列表')"
        @click="emit('back')"
      />
      <button
        type="button"
        class="project-detail-hero__crumb-link"
        @click="emit('back')"
      >{{ t('training_core.projectDetail.eyebrow', '训练项目') }}</button>
      <v-icon icon="mdi-chevron-right" size="16" aria-hidden="true" />
      <span class="project-detail-hero__crumb-project">{{ project?.name || t('training_core.projectDetail.hero.fallbackName', '项目详情') }}</span>
      <v-icon icon="mdi-chevron-right" size="16" aria-hidden="true" />
      <span class="project-detail-hero__crumb-current">{{ sectionLabel || t('training_core.projectDetail.tabs.overview', '概览') }}</span>
    </div>

      <div class="project-detail-hero__content">
        <div class="project-detail-hero__copy">
          <div class="project-detail-hero__title-row">
            <h1>{{ project?.name || (props.loading ? t('training_core.common.loading', '加载中...') : t('training_core.projectDetail.hero.fallbackName', '项目详情')) }}</h1>
          </div>
          <p v-if="project?.description">{{ project.description }}</p>
          <dl class="project-detail-hero__meta">
            <div class="project-detail-hero__meta-item">
              <dt>{{ t('training_core.projectDetail.hero.owner', '负责人') }}</dt>
              <dd>{{ ownerLabel || t('training_core.common.empty', '-') }}</dd>
            </div>
            <div class="project-detail-hero__meta-item">
              <dt>{{ t('training_core.projectDetail.hero.members', '成员') }}</dt>
              <dd class="project-detail-hero__members">
                <span v-if="memberReadState !== 'available' || memberTotal === null || memberTotal === 0" class="project-detail-hero__muted">{{ t('training_core.common.empty', '-') }}</span>
                <span v-else>{{ t('training_core.projectDetail.hero.memberCount', '{count} 名成员', { count: memberTotal }) }}</span>
              </dd>
            </div>
            <div class="project-detail-hero__meta-item">
              <dt>{{ t('training_core.projectDetail.hero.projectStatus', '项目状态') }}</dt>
              <dd class="project-detail-hero__status">
                <span class="project-detail-hero__status-dot" :class="`project-detail-hero__status-dot--${statusColor}`" aria-hidden="true" />
                {{ statusLabel }}
              </dd>
            </div>
            <div v-if="createdAt" class="project-detail-hero__meta-item project-detail-hero__meta-item--created">
              <dt>{{ t('training_core.projectDetail.meta.createdAt', '创建时间') }}</dt>
              <dd>{{ createdAt }}</dd>
            </div>
          </dl>
        </div>
        <div class="project-detail-hero__actions" :class="{ 'project-detail-hero__actions--expanded': props.canSubmitJob && props.submitExperimentId }">
          <v-btn
            v-if="props.canSubmitJob && props.submitExperimentId"
            class="project-detail-hero__submit-btn"
            color="primary"
            variant="flat"
            size="small"
            rounded="lg"
            prepend-icon="mdi-play-circle-outline"
            @click="emit('submitJob')"
          >
            {{ t('training_core.projectDetail.hero.actions.submitJob', '提交训练任务') }}
          </v-btn>
          <v-btn
            icon="mdi-refresh"
            color="default"
            variant="text"
            size="small"
            rounded="lg"
            :aria-label="t('training_core.projectDetail.actions.refresh', '刷新')"
            :loading="props.loading"
            @click="emit('refresh')"
          />
          <slot name="tools" />
        </div>
      </div>
  </section>
</template>

<script setup lang="ts">
import { computed, type VNodeChild } from 'vue'
import type { UserIdentitySnapshot } from './UserIdentity.vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

interface ProjectHeroProject {
  name: string
  description?: string
  archived?: boolean
}

interface ProjectHeroMember {
  user_id: number | string
  username?: string
  user?: UserIdentitySnapshot | null
}

const props = withDefaults(defineProps<{
  project: ProjectHeroProject | null
  sectionLabel?: string
  ownerLabel: string
  createdAt: string
  members?: ProjectHeroMember[]
  memberCount?: number | null
  memberReadState?: 'available' | 'forbidden' | 'error'
  statusLabel: string
  statusColor?: 'success' | 'info' | 'warning' | 'error' | 'muted'
  submitExperimentId?: string | null
  canSubmitJob: boolean
  canManageProject: boolean
  loading: boolean
}>(), {
  members: () => [],
  memberCount: 0,
  memberReadState: 'available',
  statusColor: 'info',
  submitExperimentId: null,
})

const emit = defineEmits<{
  back: []
  submitJob: []
  openSettings: []
  refresh: []
  remove: []
}>()

defineSlots<{ tools?: () => VNodeChild }>()

const { t } = useTrainingI18n()
const memberTotal = computed(() => props.memberReadState === 'available' && props.memberCount !== null ? Math.max(props.memberCount || props.members.length, props.members.length) : null)

</script>

<style scoped>
.project-detail-hero {
  display: grid;
  gap: 10px;
  margin-bottom: 16px;
}

.project-detail-hero__breadcrumb {
  display: flex;
  align-items: center;
  min-width: 0;
  color: rgba(var(--v-theme-on-surface), 0.58);
  font-size: 12.5px;
  gap: 5px;
}

.project-detail-hero__breadcrumb :deep(.v-btn) {
  margin-left: -8px;
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
  border-radius: var(--sm-radius, 8px) !important;
}

.project-detail-hero__breadcrumb :deep(.v-btn:hover) {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.project-detail-hero__crumb-link {
  border: 0;
  padding: 2px 5px;
  margin: -2px -5px;
  border-radius: 5px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font: inherit;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-detail-hero__crumb-link:hover {
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.project-detail-hero__crumb-link:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

.project-detail-hero__crumb-project,
.project-detail-hero__crumb-current {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-detail-hero__crumb-current {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-weight: 500;
}

.project-detail-hero__crumb-project {
  max-width: min(360px, 32vw);
}

.project-detail-hero__content {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: flex-start;
  gap: 12px 24px;
  padding: 2px 0 4px;
}

.project-detail-hero__copy {
  min-width: 0;
  flex: 1;
}

.project-detail-hero__title-row {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 10px;
}

.project-detail-hero h1 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 24px;
  font-weight: 700;
  letter-spacing: 0;
  line-height: 1.25;
  overflow-wrap: anywhere;
}

.project-detail-hero p {
  max-width: 760px;
  margin: 6px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.64);
  font-size: 13.5px;
  line-height: 1.55;
  overflow-wrap: anywhere;
}

.project-detail-hero__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  margin: 10px 0 0;
  gap: 8px 0;
}

.project-detail-hero__meta-item {
  display: inline-flex;
  align-items: center;
  min-width: 0;
  gap: 7px;
  padding-right: 16px;
  margin-right: 16px;
  border-right: 1px solid rgba(var(--v-border-color), 0.22);
}

.project-detail-hero__meta-item:last-child {
  padding-right: 0;
  margin-right: 0;
  border-right: 0;
}

.project-detail-hero__meta-item dt {
  color: rgba(var(--v-theme-on-surface), 0.54);
  font-size: 12px;
  white-space: nowrap;
}

.project-detail-hero__meta-item dd {
  min-width: 0;
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  font-weight: 600;
}

.project-detail-hero__members,
.project-detail-hero__status {
  display: inline-flex;
  align-items: center;
}

.project-detail-hero__muted {
  color: rgba(var(--v-theme-on-surface), 0.56);
  font-weight: 400;
}

.project-detail-hero__status {
  gap: 6px;
}

.project-detail-hero__status-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: rgb(var(--v-theme-info));
}

.project-detail-hero__status-dot--success { background: rgb(var(--v-theme-success)); }
.project-detail-hero__status-dot--info { background: rgb(var(--v-theme-info)); }
.project-detail-hero__status-dot--warning { background: rgb(var(--v-theme-warning)); }
.project-detail-hero__status-dot--error { background: rgb(var(--v-theme-error)); }
.project-detail-hero__status-dot--muted { background: rgba(var(--v-theme-on-surface), 0.42); }

.project-detail-hero__meta-item--created dd {
  color: rgba(var(--v-theme-on-surface), 0.68);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-weight: 400;
  font-variant-numeric: tabular-nums;
}

.project-detail-hero__actions {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}

.project-detail-hero__actions :deep(.v-btn:not(.v-btn--icon)) {
  height: 32px;
  padding-inline: 12px;
  border-radius: var(--sm-radius, 8px) !important;
  font-size: 12.5px;
  font-weight: 600;
}

.project-detail-hero__actions :deep(.v-btn--icon) {
  width: 32px;
  height: 32px;
  border-radius: var(--sm-radius, 8px) !important;
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
}

.project-detail-hero__actions :deep(.v-btn--icon:hover) {
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-on-surface), 0.06);
}

@media (max-width: 1040px) {
  .project-detail-hero__content {
    grid-template-columns: minmax(0, 1fr);
  }

  .project-detail-hero__actions--expanded {
    width: 100%;
    justify-content: flex-start;
  }
}

@media (max-width: 600px) {
  .project-detail-hero {
    margin-bottom: 14px;
    gap: 8px;
  }

  .project-detail-hero__breadcrumb {
    font-size: 12px;
  }

  .project-detail-hero__crumb-project {
    max-width: 42vw;
  }

  .project-detail-hero__content {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
    min-height: 0;
    padding: 0;
  }

  .project-detail-hero__title-row {
    grid-column: 1;
    grid-row: 1;
  }

  .project-detail-hero h1 {
    font-size: 20px;
    line-height: 1.35;
    overflow-wrap: anywhere;
    white-space: normal;
  }

  .project-detail-hero p {
    grid-column: 1 / -1;
    margin: 0;
    font-size: 13px;
  }

  .project-detail-hero__meta {
    grid-column: 1 / -1;
    gap: 8px 14px;
  }

  .project-detail-hero__meta-item {
    padding-right: 0;
    margin-right: 0;
    border-right: 0;
  }

  .project-detail-hero__meta-item--created {
    display: none;
  }

  .project-detail-hero__actions {
    grid-column: 1;
    justify-content: flex-start;
  }

  .project-detail-hero__actions--expanded {
    grid-column: 1 / -1;
    grid-row: auto;
  }

  .project-detail-hero__actions :deep(.v-btn:not(.v-btn--icon)) {
    flex: 1 1 170px;
  }
}
</style>
