<template>
  <v-container fluid class="tracking-sdk-guide pa-0">
    <div class="d-flex align-center ga-3 mb-4">
      <v-btn icon="mdi-arrow-left" variant="text" :to="`/plugins/training-core/projects/${projectId}`" />
      <h2 class="text-h6 mb-0">{{ t('trackingSdkGuide.title', 'Tracking SDK 接入指南') }}</h2>
      <v-spacer />
    </div>

    <v-alert type="info" variant="tonal" class="mb-4" :text="t('trackingSdkGuide.note', 'Runner 会自动注入 SM_* 环境变量并签发短期 token，无需手动配置凭证。请勿在日志或前端暴露 token。')" />

    <v-alert v-if="loadState === 'loading'" type="info" variant="tonal" class="mb-4">
      {{ t('trackingSdkGuide.loading', '正在读取接入信息…') }}
    </v-alert>
    <v-alert v-else-if="loadState === 'error'" type="error" variant="tonal" class="mb-4">
      <div class="d-flex align-center ga-3 flex-wrap">
        <span>{{ t('trackingSdkGuide.loadFailed', '接入信息读取失败。') }}</span>
        <v-btn size="small" variant="text" @click="load">{{ t('training_core.common.actions.retry', '重试') }}</v-btn>
      </div>
    </v-alert>

    <template v-if="loadState === 'ready'">
      <v-card variant="outlined" class="mb-4">
        <v-card-title class="text-subtitle-1">{{ t('trackingSdkGuide.install', '安装') }}</v-card-title>
        <v-card-text>
          <code class="d-block pa-2 rounded bg-grey-lighten-4 font-mono">{{ guide.install }}</code>
        </v-card-text>
      </v-card>

      <v-card variant="outlined" class="mb-4">
        <v-card-title class="text-subtitle-1">{{ t('trackingSdkGuide.envVars', 'Runner 注入的环境变量') }}</v-card-title>
        <v-card-text>
          <v-list density="compact">
            <v-list-item v-for="env in guide.env_vars" :key="env.name" density="compact">
              <v-list-item-title class="font-mono"><strong>{{ env.name }}</strong></v-list-item-title>
              <v-list-item-subtitle>{{ env.description }}</v-list-item-subtitle>
            </v-list-item>
          </v-list>
        </v-card-text>
      </v-card>

      <v-card variant="outlined">
        <v-card-title class="text-subtitle-1">{{ t('trackingSdkGuide.snippets', '框架接入示例') }}</v-card-title>
        <v-card-text>
          <v-tabs v-model="tab" color="primary">
            <v-tab v-for="fw in guide.frameworks" :key="fw" :value="fw">{{ fw }}</v-tab>
          </v-tabs>
          <v-window v-model="tab" :touch="false" class="mt-2">
            <v-window-item v-for="fw in guide.frameworks" :key="fw" :value="fw" :transition="false" :reverse-transition="false">
              <pre class="pa-3 rounded bg-grey-lighten-4 font-mono text-body-2 overflow-auto">{{ frameworkSnippet(fw) }}</pre>
            </v-window-item>
          </v-window>
        </v-card-text>
      </v-card>
    </template>
  </v-container>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'

interface EnvVar { name: string; description: string }
interface SdkGuide {
  project_id: string
  install: string
  base_snippet: string
  frameworks: string[]
  framework_snippets: Record<string, string>
  env_vars: EnvVar[]
  note: string
}

const props = defineProps<{ projectId: string }>()
const { apiCall } = useTrainingApi()
const { t } = useTrainingI18n()

const guide = ref<SdkGuide>({ project_id: '', install: '', base_snippet: '', frameworks: [], framework_snippets: {}, env_vars: [], note: '' })
const tab = ref('')
const loadState = ref<'loading' | 'ready' | 'error'>('loading')

async function load() {
  loadState.value = 'loading'
  try {
    const resp = await apiCall<SdkGuide>(c => c.get<SdkGuide>(trainingEndpoints.tracking.sdkGuide(props.projectId)), { silent: true })
    guide.value = resp || guide.value
    if (guide.value.frameworks.length) tab.value = guide.value.frameworks[0]
    loadState.value = 'ready'
  } catch {
    loadState.value = 'error'
  }
}

function frameworkSnippet(framework: string): string {
  return guide.value.framework_snippets[framework] || guide.value.base_snippet
}

onMounted(load)
</script>

<style scoped>
.font-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

/* 卡片底色：Vuetify outlined/tonal 卡片默认透明（仅暗色被宿主 .v-theme--dark .v-card 补底），
   亮色下会透出页面背景导致"卡片少底色"；此处按宿主设计语言补齐 surface 底色。 */
:deep(.v-card--variant-outlined),
:deep(.v-card--variant-tonal) {
  background: rgb(var(--v-theme-surface));
}
</style>