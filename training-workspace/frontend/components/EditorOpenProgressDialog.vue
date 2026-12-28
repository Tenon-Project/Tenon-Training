<script setup lang="ts">
import { computed } from 'vue'
import { useWorkspaceI18n } from '../composables/useWorkspaceI18n.ts'

const props = defineProps<{
  modelValue: boolean
  step: 1 | 2 | 3 | 4
  showPrivacyHint: boolean
  storageRecovery?: boolean
  storageRecoveryVerification?: boolean
  imagePreparing?: boolean
  errorMessage?: string
  canRetry?: boolean
  quotaSettings?: boolean
  switching?: boolean
  ready?: boolean
  storageStopping?: boolean
  workspaceState?: string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  cancel: []
  retry: []
  switchWorkspace: []
  openEditor: []
}>()

const { t } = useWorkspaceI18n()

const steps = computed(() => [
  {
    number: 1 as const,
    label: t('training_workspace.editor.progress.steps.prepare', '准备环境'),
    mobileLabel: t('training_workspace.editor.progress.steps.prepareMobile', '准备开发容器环境'),
  },
  {
    number: 2 as const,
    label: t('training_workspace.editor.progress.steps.restore', '恢复会话'),
    mobileLabel: t('training_workspace.editor.progress.steps.restoreMobile', '挂载项目代码'),
  },
  {
    number: 3 as const,
    label: t('training_workspace.editor.progress.steps.load', '连接服务'),
    mobileLabel: t('training_workspace.editor.progress.steps.loadMobile', '检查编辑器服务'),
  },
  {
    number: 4 as const,
    label: t('training_workspace.editor.progress.steps.ready', '就绪'),
    mobileLabel: t('training_workspace.editor.progress.steps.readyMobile', '连接到编辑器'),
  },
])

const statusText = computed(() => props.ready
  ? t('training_workspace.editor.progress.readyText', '工作区已就绪。若浏览器阻止了自动打开，请点击打开编辑器。')
  : props.storageStopping
    ? t('training_workspace.editor.progress.stoppingText', '正在等待当前工作区安全停止…')
    : props.step === 1
      ? t('training_workspace.editor.progress.checkingText', '正在检查权限、工作区状态和运行环境…')
      : props.step === 2
        ? props.workspaceState === 'queued'
          ? t('training_workspace.editor.progress.queuedText', '工作区已排队，正在等待分配运行资源…')
          : props.workspaceState === 'provisioning'
            ? t('training_workspace.editor.progress.provisioningText', '正在创建工作区和存储…')
            : props.workspaceState === 'starting'
              ? t('training_workspace.editor.progress.startingText', '运行环境正在初始化，等待编辑器服务就绪…')
              : t('training_workspace.editor.progress.initializingText', '正在创建或恢复工作区，等待运行环境就绪…')
        : t('training_workspace.editor.progress.connectingText', '运行环境已就绪，正在验证编辑器访问与连接…'))

const dialogModel = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

function close(): void {
  emit('cancel')
}
</script>

<template>
  <v-dialog v-model="dialogModel" max-width="560" persistent class="editor-open-progress-dialog">
    <v-card class="editor-open-progress-dialog__card" elevation="8">
      <v-card-title class="editor-open-progress-dialog__titlebar">
        <div class="editor-open-progress-dialog__title-group">
          <span class="editor-open-progress-dialog__icon" aria-hidden="true">
            <v-icon icon="mdi-code-tags" size="25" />
          </span>
          <span v-if="switching" class="editor-open-progress-dialog__title">{{ t('training_workspace.editor.actions.switchTitle') }}</span>
          <span v-else-if="errorMessage" class="editor-open-progress-dialog__title">{{ t('training_workspace.editor.states.errorTitle', '暂时无法打开编辑环境') }}</span>
          <span v-else-if="ready" class="editor-open-progress-dialog__title">{{ t('training_workspace.editor.progress.readyTitle', '工作区已就绪') }}</span>
          <span v-else class="editor-open-progress-dialog__title">{{ imagePreparing ? t('training_workspace.editor.progress.imagePreparationTitle', '正在准备运行镜像') : storageRecovery && !storageRecoveryVerification ? t('training_workspace.environment.recoveryOpening','正在打开文件恢复环境') : t('training_workspace.editor.progress.title', '正在打开编辑器') }}</span>
        </div>
        <v-btn icon="mdi-close" variant="text" density="comfortable" :aria-label="t('training_workspace.common.actions.close', '关闭')" @click="close" />
      </v-card-title>

      <v-card-text class="editor-open-progress-dialog__body">
        <ol v-if="!errorMessage" class="editor-open-progress-dialog__steps" :aria-label="t('training_workspace.editor.progress.stepsAria', '编辑器打开进度')">
          <li
            v-for="item in steps"
            :key="item.number"
            class="editor-open-progress-dialog__step"
            :class="{
              'editor-open-progress-dialog__step--active': item.number === step && !ready,
              'editor-open-progress-dialog__step--done': item.number < step || ready,
            }"
          >
            <span class="editor-open-progress-dialog__step-marker">
              <v-icon v-if="item.number < step || ready" icon="mdi-check" size="16" />
              <span v-else class="editor-open-progress-dialog__step-dot" aria-hidden="true" />
            </span>
            <span class="editor-open-progress-dialog__step-label editor-open-progress-dialog__step-label--desktop">{{ item.label }}</span>
            <span class="editor-open-progress-dialog__step-label editor-open-progress-dialog__step-label--mobile">{{ item.mobileLabel }}</span>
          </li>
        </ol>

        <p v-if="switching" class="text-body-1">{{ errorMessage }}</p>
        <v-alert v-else-if="errorMessage" class="editor-open-progress-dialog__error" type="error" variant="tonal" role="alert">{{ errorMessage }}</v-alert>
        <div v-else-if="imagePreparing" class="editor-open-progress-dialog__privacy" role="status">
          <strong class="editor-open-progress-dialog__hint-title">
            <v-icon icon="mdi-download-outline" size="20" aria-hidden="true" />
            <span>{{ t('training_workspace.editor.progress.imagePreparationTitle', '正在准备运行镜像') }}</span>
          </strong>
          <p>{{ t('training_workspace.editor.progress.imagePreparationText', '首次拉取可能需要几分钟，镜像就绪后才会分配运行资源。') }}</p>
        </div>
        <div v-else-if="storageRecovery && !ready" class="editor-open-progress-dialog__privacy" role="status">
          <strong class="editor-open-progress-dialog__hint-title">
            <v-icon icon="mdi-folder-information-outline" size="20" aria-hidden="true" />
            <span>{{ storageRecoveryVerification ? t('training_workspace.environment.recoveryVerifyingTitle', '正在校验存储状态') : t('training_workspace.environment.recoveryTitle', '磁盘空间已超出新配额') }}</span>
          </strong>
          <p>{{ storageRecoveryVerification ? t('training_workspace.environment.recoveryVerifyingText', '正在核对原有工作区磁盘计量，校验完成后自动恢复正常编辑。') : t('training_workspace.environment.recoveryText', '文件不会自动删除。你可以导出或确认删除指定文件，释放空间后恢复正常编辑。') }}</p>
        </div>
        <div v-else-if="showPrivacyHint" class="editor-open-progress-dialog__privacy">
          <strong class="editor-open-progress-dialog__hint-title">
            <v-icon icon="mdi-lock-outline" size="20" aria-hidden="true" />
            <span>{{ t('training_workspace.editor.progress.privateTitle', '私有 · 仅本人可见') }}</span>
          </strong>
          <p>{{ t('training_workspace.editor.progress.privateText', '会话数据仅本人可见，不会向其他成员共享。') }}</p>
        </div>

        <slot />
        <p v-if="!switching && !errorMessage && !imagePreparing && (!storageRecovery || ready)" role="status" aria-live="polite" class="editor-open-progress-dialog__status">{{ statusText }}</p>
      </v-card-text>

      <v-card-actions class="editor-open-progress-dialog__actions justify-center" :class="{ 'flex-wrap': quotaSettings || ready }">
        <v-btn v-if="ready" color="primary" variant="flat" prepend-icon="mdi-open-in-new" @click="emit('openEditor')">{{ t('training_workspace.editor.progress.openEditor', '打开编辑器') }}</v-btn>
        <v-btn v-if="switching" color="primary" variant="flat" @click="emit('switchWorkspace')">{{ t('training_workspace.editor.actions.switchWorkspace') }}</v-btn>
        <v-btn v-if="errorMessage && quotaSettings && !switching" href="/plugins/training-core/pools/users" target="_blank" rel="noopener noreferrer" variant="outlined">{{ t('training_workspace.editor.actions.quotaSettings', '查看用户额度') }}</v-btn>
        <v-btn v-if="!switching && errorMessage && canRetry" color="primary" @click="emit('retry')">{{ t('training_workspace.editor.actions.retry', '重试') }}</v-btn>
        <v-btn variant="outlined" @click="close">{{ t('training_workspace.common.actions.cancel', '取消') }}</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.editor-open-progress-dialog__error { white-space: pre-line; overflow-wrap: anywhere; }
.editor-open-progress-dialog__card { overflow: hidden; border: 1px solid rgba(var(--v-border-color), .6); border-radius: 12px; }
.editor-open-progress-dialog__titlebar { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 22px 24px 16px; font-size: 22px; font-weight: 700; }
.editor-open-progress-dialog__title-group { display: flex; align-items: center; gap: 12px; }
.editor-open-progress-dialog__icon { display: inline-flex; align-items: center; justify-content: center; width: 44px; height: 44px; border-radius: 50%; color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .1); }
.editor-open-progress-dialog__body { display: grid; gap: 28px; padding: 10px 28px 24px; }
.editor-open-progress-dialog__steps { display: grid; grid-template-columns: repeat(3, 1fr); gap: 0; position: relative; padding: 0; margin: 0; list-style: none; }
.editor-open-progress-dialog__steps::before { content: ''; position: absolute; top: 17px; right: 16%; left: 16%; height: 2px; background: rgba(var(--v-border-color), .3); }
.editor-open-progress-dialog__step { position: relative; z-index: 1; display: grid; justify-items: center; gap: 10px; color: rgba(var(--v-theme-on-surface), .55); font-size: 13px; text-align: center; }
.editor-open-progress-dialog__step-marker { display: inline-flex; align-items: center; justify-content: center; width: 34px; height: 34px; border: 2px solid rgba(var(--v-border-color), .55); border-radius: 50%; color: rgba(var(--v-theme-on-surface), .55); background: rgb(var(--v-theme-surface)); font-weight: 650; }
.editor-open-progress-dialog__step--active, .editor-open-progress-dialog__step--done { color: rgb(var(--v-theme-on-surface)); font-weight: 650; }.editor-open-progress-dialog__step--active .editor-open-progress-dialog__step-marker, .editor-open-progress-dialog__step--done .editor-open-progress-dialog__step-marker { border-color: rgb(var(--v-theme-primary)); color: rgb(var(--v-theme-on-primary)); background: rgb(var(--v-theme-primary)); }
/* Center the icon and title together, independent of the description width. */
.editor-open-progress-dialog__privacy {
  display: grid;
  justify-items: center;
  gap: 4px;
  padding: 14px 18px;
  border-radius: 9px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), .08);
  text-align: center;
}
.editor-open-progress-dialog__hint-title {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  max-inline-size: 100%;
  font-size: 14px;
  line-height: 1.5;
}
.editor-open-progress-dialog__hint-title :deep(.v-icon) { flex: none; }
.editor-open-progress-dialog__hint-title > span { min-inline-size: 0; overflow-wrap: anywhere; }
.editor-open-progress-dialog__privacy p {
  margin: 0;
  color: rgba(var(--v-theme-on-surface), .64);
  font-size: 12px;
  overflow-wrap: anywhere;
}
.editor-open-progress-dialog__status { margin: 0; color: rgba(var(--v-theme-on-surface), .62); font-size: 13px; text-align: center; }
.editor-open-progress-dialog__actions { display: flex; justify-content: center !important; padding: 0 24px 22px; }.editor-open-progress-dialog__actions :deep(.v-btn) { min-width: 112px; }
@media (max-width: 600px) { .editor-open-progress-dialog__titlebar { padding: 18px 18px 12px; font-size: 20px; }.editor-open-progress-dialog__body { gap: 24px; padding: 8px 18px 20px; }.editor-open-progress-dialog__step { font-size: 11px; }.editor-open-progress-dialog__step-marker { width: 30px; height: 30px; }.editor-open-progress-dialog__steps::before { top: 15px; right: 14%; left: 14%; }.editor-open-progress-dialog__actions { padding: 0 18px 18px; }.editor-open-progress-dialog__actions :deep(.v-btn) { width: min(100%, 304px); } }
/* P19 aligns the transient dialog with the reference: centered hero, four
   lifecycle stages on desktop, and the same stages as a readable vertical
   sequence on narrow screens. */
.editor-open-progress-dialog__titlebar {
  position: relative;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 28px 56px 10px;
  text-align: center;
}
.editor-open-progress-dialog__title-group {
  display: grid;
  justify-items: center;
  gap: 10px;
}
.editor-open-progress-dialog__titlebar > :deep(.v-btn) {
  position: absolute;
  top: 14px;
  right: 14px;
}
.editor-open-progress-dialog__icon {
  width: 52px;
  height: 52px;
}
.editor-open-progress-dialog__title {
  color: rgb(var(--v-theme-on-surface));
  font-size: 22px;
  font-weight: 750;
  line-height: 1.25;
}
.editor-open-progress-dialog__subtitle {
  color: rgba(var(--v-theme-on-surface), .62);
  font-size: 13px;
  font-weight: 500;
}
.editor-open-progress-dialog__body {
  gap: 24px;
  padding: 12px 28px 20px;
}
.editor-open-progress-dialog__steps {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.editor-open-progress-dialog__steps::before {
  right: 12.5%;
  left: 12.5%;
}
.editor-open-progress-dialog__step {
  min-width: 0;
}
.editor-open-progress-dialog__step-marker {
  border-width: 3px;
}
.editor-open-progress-dialog__step-dot {
  display: block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: rgba(var(--v-border-color), .7);
}
.editor-open-progress-dialog__step--active .editor-open-progress-dialog__step-marker {
  border-color: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-primary));
  background: rgb(var(--v-theme-surface));
  box-shadow: 0 0 0 4px rgba(var(--v-theme-primary), .12);
}
.editor-open-progress-dialog__step--active .editor-open-progress-dialog__step-dot {
  width: 10px;
  height: 10px;
  background: rgb(var(--v-theme-primary));
}
.editor-open-progress-dialog__step--done .editor-open-progress-dialog__step-marker {
  border-color: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
  background: rgb(var(--v-theme-primary));
}
.editor-open-progress-dialog__step-label--mobile {
  display: none;
}
.editor-open-progress-dialog__actions {
  padding-bottom: 24px;
}
@media (max-width: 600px) {
  .editor-open-progress-dialog__titlebar {
    padding: 24px 48px 12px;
  }
  .editor-open-progress-dialog__title {
    font-size: 20px;
  }
  .editor-open-progress-dialog__body {
    gap: 20px;
    padding: 8px 24px 18px;
  }
  .editor-open-progress-dialog__steps {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: 0;
    padding: 0 4px;
  }
  .editor-open-progress-dialog__steps::before {
    top: 28px;
    bottom: 28px;
    left: 20px;
    right: auto;
    width: 2px;
    height: auto;
  }
  .editor-open-progress-dialog__step {
    display: grid;
    grid-template-columns: 34px minmax(0, 1fr);
    justify-items: start;
    align-items: center;
    gap: 16px;
    min-height: 56px;
    font-size: 14px;
    text-align: left;
  }
  .editor-open-progress-dialog__step-marker {
    width: 34px;
    height: 34px;
  }
  .editor-open-progress-dialog__step-label--desktop {
    display: none;
  }
  .editor-open-progress-dialog__step-label--mobile {
    display: inline;
  }
  .editor-open-progress-dialog__privacy {
    padding: 14px 12px;
  }
  .editor-open-progress-dialog__actions {
    padding: 0 24px 22px;
    flex-wrap: wrap;
    gap: 8px;
  }
  .editor-open-progress-dialog__actions :deep(.v-btn) {
    width: min(100%, 304px);
    margin-inline-start: 0;
  }
}
</style>
