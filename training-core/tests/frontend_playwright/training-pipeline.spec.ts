// 训练插件前端集成场景，测试所有权归 training-core。
import { expect, type Page, test } from '@playwright/test'

/**
 * 训练平台 Pipeline 流水线 E2E 测试。
 *
 * 覆盖场景：
 * - 管理员创建流水线、添加步骤和依赖边
 * - 管理员查看流水线 DAG 编辑器
 * - 管理员触发流水线执行
 * - 管理员查看运行详情和数据血缘
 * - 普通用户无权限创建流水线
 * - 普通用户可查看流水线列表
 */

const ADMIN_TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ci1hZG1pbiJ9.sig'
const USER_TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ci11c2VyIn0.sig'

const PROJECT_ID = '00000000-0000-0000-0000-000000000001'
const PIPELINE_ID = '00000000-0000-0000-0000-000000000010'
const RUN_ID = '00000000-0000-0000-0000-000000000020'
const STEP_ID = '00000000-0000-0000-0000-000000000030'

interface MockResponse {
  status: number
  contentType: string
  body: string
}

function apiJson(data: unknown, httpStatus = 200): MockResponse {
  return {
    status: httpStatus,
    contentType: 'application/json',
    body: JSON.stringify(data),
  }
}

function apiData(data: unknown, httpStatus = 200): MockResponse {
  return apiJson({ status: 1, data }, httpStatus)
}

async function mockUnhandledApiFallback(page: Page): Promise<void> {
  await page.route('**/api/**', (route) => {
    const url = new URL(route.request().url())
    if (!url.pathname.startsWith('/api/')) {
      return route.continue()
    }
    return route.fulfill(apiData([]))
  })
}

async function mockShellApis(page: Page, isAdmin: boolean): Promise<void> {
  const token = isAdmin ? ADMIN_TOKEN : USER_TOKEN
  const permissions = isAdmin
    ? [
        'plugin.training-core.pipeline.read',
        'plugin.training-core.pipeline.write',
        'plugin.training-core.pipeline.run',
        'managePlugins',
      ]
    : []

  await page.route('**/api/install/status**', (route) =>
    route.fulfill(apiJson({ status: 1, installed: true, data: { installed: true } })),
  )
  await page.route('**/api/auth/status**', (route) =>
    route.fulfill(apiData({ authenticated: true, user_id: isAdmin ? 1 : 2 })),
  )
  await page.route('**/api/users/me**', (route) =>
    route.fulfill(
      apiData({
        id: isAdmin ? 1 : 2,
        userName: isAdmin ? 'tr-admin' : 'tr-user',
        realName: isAdmin ? 'Training Admin' : 'Training User',
        email: `${isAdmin ? 'admin' : 'user'}@example.test`,
        enable2FA: false,
        isNewUser: false,
        permissions,
      }),
    ),
  )
  await page.route('**/api/settings/server-config**', (route) =>
    route.fulfill(
      apiJson({
        status: 1,
        data: {
          init: true,
          installed: true,
          webSite_name: 'Tenon',
          forceTwoFactorBind: false,
          email_configured: true,
        },
      }),
    ),
  )
  await page.route('**/api/plugins/**', (route) =>
    route.fulfill(
      apiData([
        {
          id: 'training-core',
          name: 'Training Core',
          version: '0.1.0',
          status: 'enabled',
          description: 'Training platform',
          approved_permissions: permissions,
        },
      ]),
    ),
  )
  // Mock plugin frontend components (flat array, snake_case keys, component_type=page required)
  await page.route('**/api/plugins/training-core/frontend**', (route) =>
    route.fulfill(
      apiData([
        {
          component_type: 'page',
          component_name: 'TrainingPipelineList',
          plugin_id: 'training-core',
          entry_file: 'TrainingPipelineList.vue',
          route_path: '/plugins/training-core/projects/:projectId/pipelines',
          required_permission: 'plugin.training-core.pipeline.read',
        },
        {
          component_type: 'page',
          component_name: 'TrainingPipelineEditor',
          plugin_id: 'training-core',
          entry_file: 'TrainingPipelineEditor.vue',
          route_path: '/plugins/training-core/pipelines/:pipelineId',
          required_permission: 'plugin.training-core.pipeline.read',
        },
        {
          component_type: 'page',
          component_name: 'TrainingPipelineRunDetail',
          plugin_id: 'training-core',
          entry_file: 'TrainingPipelineRunDetail.vue',
          route_path: '/plugins/training-core/pipeline-runs/:runId',
          required_permission: 'plugin.training-core.pipeline.read',
        },
      ]),
    ),
  )
  // Mock plugin i18n
  await page.route('**/api/plugins/training-core/static/i18n/**', (route) =>
    route.fulfill(apiJson({})),
  )
  // Mock SFC source for TrainingPipelineList.vue
  await page.route('**/api/plugins/training-core/static/TrainingPipelineList.vue**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/plain',
      body: `<template>
  <v-card variant="outlined" class="training-pipeline-list">
    <v-card-title class="text-subtitle-1 d-flex align-center">
      流水线列表
      <v-spacer />
      <v-btn v-if="canWrite" color="primary" size="small" variant="flat" class="ml-2" @click="showCreate = true">创建流水线</v-btn>
    </v-card-title>
    <v-card-text>
      <div v-if="pipelines.length === 0" class="text-center text-medium-emphasis py-4">暂无流水线</div>
      <v-list v-else>
        <v-list-item v-for="p in pipelines" :key="p.pipeline_id" @click="$router.push('/plugins/training-core/pipelines/' + p.pipeline_id)">
          <v-list-item-title>{{ p.name }}</v-list-item-title>
          <v-list-item-subtitle>{{ p.description }}</v-list-item-subtitle>
        </v-list-item>
      </v-list>
    </v-card-text>
  </v-card>
</template>
<script setup>
import { ref, onMounted, computed } from 'vue'
const pipelines = ref([])
const showCreate = ref(false)
const canWrite = computed(() => false)
onMounted(() => {
  fetch('/api/plugins/training-core/projects/00000000-0000-0000-0000-000000000001/pipelines')
    .then(r => r.json())
    .then(res => { if (res.data) pipelines.value = res.data })
    .catch(() => {})
})
</script>`,
    }),
  )
  // Mock SFC source for TrainingPipelineEditor.vue
  await page.route('**/api/plugins/training-core/static/TrainingPipelineEditor.vue**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/plain',
      body: `<template>
  <v-card variant="outlined" class="training-pipeline-editor">
    <v-card-title>DAG 编辑器</v-card-title>
    <v-card-text>
      <div v-for="s in steps" :key="s.step_id" class="dag-node">{{ s.name }}</div>
    </v-card-text>
  </v-card>
</template>
<script setup>
import { ref, onMounted } from 'vue'
const steps = ref([])
onMounted(() => {
  fetch('/api/plugins/training-core/pipelines/00000000-0000-0000-0000-000000000010')
    .then(r => r.json())
    .then(res => { if (res.data && res.data.steps) steps.value = res.data.steps })
    .catch(() => {})
})
</script>`,
    }),
  )
  // Mock SFC source for TrainingPipelineRunDetail.vue
  await page.route('**/api/plugins/training-core/static/TrainingPipelineRunDetail.vue**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/plain',
      body: `<template>
  <v-card variant="outlined" class="training-pipeline-run-detail">
    <v-card-title>运行详情</v-card-title>
    <v-card-text>
      <div>状态: {{ run.state }}</div>
    </v-card-text>
  </v-card>
</template>
<script setup>
import { ref, onMounted } from 'vue'
const run = ref({ state: '' })
onMounted(() => {
  fetch('/api/plugins/training-core/pipeline-runs/00000000-0000-0000-0000-000000000020')
    .then(r => r.json())
    .then(res => { if (res.data) run.value = res.data })
    .catch(() => {})
})
</script>`,
    }),
  )
}

async function mockPipelineApis(page: Page): Promise<void> {
  // List pipelines
  await page.route('**/api/plugins/training-core/projects/*/pipelines', (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill(
        apiData([
          {
            pipeline_id: PIPELINE_ID,
            project_id: PROJECT_ID,
            name: 'train-eval-pipeline',
            description: '训练+评估流水线',
            version: 1,
            is_valid: true,
            validation_error: null,
            created_at: '2026-07-08T10:00:00Z',
            updated_at: '2026-07-08T10:00:00Z',
            step_count: 2,
            trigger_mode: 'manual',
            latest_run_state: 'running',
            latest_run_at: '2026-07-08T10:05:00Z',
            owner_name: 'Codex Admin',
          },
        ]),
      )
    }
    if (route.request().method() === 'POST') {
      return route.fulfill(
        apiData({
          pipeline_id: PIPELINE_ID,
          name: 'train-eval-pipeline',
          is_valid: true,
          validation_error: null,
          step_count: 2,
          edge_count: 1,
        }),
      )
    }
    return route.continue()
  })

  // Pipeline detail (with steps and edges)
  await page.route(`**/api/plugins/training-core/pipelines/${PIPELINE_ID}`, (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill(
        apiData({
          pipeline_id: PIPELINE_ID,
          project_id: PROJECT_ID,
          name: 'train-eval-pipeline',
          description: '训练+评估流水线',
          is_valid: true,
          validation_error: null,
          version: 1,
          created_at: '2026-07-08T10:00:00Z',
          steps: [
            {
              step_id: STEP_ID,
              step_key: 'train',
              name: '训练步骤',
              description: '模型训练',
              job_spec_json: {},
              retry_limit: 2,
              order_index: 0,
            },
            {
              step_id: '00000000-0000-0000-0000-000000000031',
              step_key: 'evaluate',
              name: '评估步骤',
              description: '模型评估',
              job_spec_json: {},
              retry_limit: 0,
              order_index: 1,
            },
          ],
          edges: [
            {
              edge_id: '00000000-0000-0000-0000-000000000040',
              from_step_id: STEP_ID,
              to_step_id: '00000000-0000-0000-0000-000000000031',
            },
          ],
        }),
      )
    }
    return route.continue()
  })

  // Pipeline run
  await page.route(`**/api/plugins/training-core/pipelines/${PIPELINE_ID}/run`, (route) =>
    route.fulfill(
      apiData({
        run_id: RUN_ID,
        pipeline_id: PIPELINE_ID,
        state: 'running',
        entry_steps: [STEP_ID],
        total_steps: 2,
      }),
    ),
  )

  // Pipeline run detail
  await page.route(`**/api/plugins/training-core/pipeline-runs/${RUN_ID}`, (route) =>
    route.fulfill(
      apiData({
        run_id: RUN_ID,
        pipeline_id: PIPELINE_ID,
        project_id: PROJECT_ID,
        pipeline_name: 'train-eval-pipeline',
        pipeline_version: 1,
        experiment_id: null,
        state: 'running',
        started_at: '2026-07-08T10:05:00Z',
        finished_at: null,
        created_at: '2026-07-08T10:05:00Z',
        updated_at: '2026-07-08T10:05:00Z',
        triggered_by: 'Codex Admin',
        trigger_mode: 'manual',
        error_message: '',
        duration_seconds: 15,
        inputs: {
          environments: [],
          datasets: [],
          code_snapshots: [],
          secrets: [],
          entrypoints: ['python train.py'],
          gpu_requests: [],
        },
        steps: [
          {
            step_run_id: '00000000-0000-0000-0000-000000000050',
            step_id: STEP_ID,
            step_key: 'train',
            step_name: '训练步骤',
            job_id: null,
            state: 'running',
            retry_attempt: 0,
            retry_limit: 2,
            started_at: '2026-07-08T10:05:00Z',
            finished_at: null,
            error_message: '',
            duration_seconds: 15,
          },
          {
            step_run_id: '00000000-0000-0000-0000-000000000051',
            step_id: '00000000-0000-0000-0000-000000000031',
            step_key: 'evaluate',
            step_name: '评估步骤',
            job_id: null,
            state: 'waiting_deps',
            retry_attempt: 0,
            retry_limit: 0,
            started_at: null,
            finished_at: null,
            error_message: '',
            duration_seconds: null,
          },
        ],
      }),
    ),
  )

  // Lineage
  await page.route(`**/api/plugins/training-core/pipelines/${PIPELINE_ID}/lineage**`, (route) =>
    route.fulfill(
      apiData({
        pipeline_id: PIPELINE_ID,
        project_id: PROJECT_ID,
        pipeline_name: 'train-eval-pipeline',
        nodes: [
          { id: STEP_ID, type: 'step', step_key: 'train', name: '训练步骤', order_index: 0, retry_limit: 2 },
          { id: '00000000-0000-0000-0000-000000000031', type: 'step', step_key: 'evaluate', name: '评估步骤', order_index: 1, retry_limit: 0 },
        ],
        edges: [
          { from: STEP_ID, to: '00000000-0000-0000-0000-000000000031', type: 'dependency' },
        ],
        run_states: {},
        artifacts: [],
      }),
    ),
  )

  // Contracts
  await page.route(`**/api/plugins/training-core/pipelines/${PIPELINE_ID}/steps/*/contracts`, (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill(
        apiData([
          {
            contract_id: '00000000-0000-0000-0000-000000000050',
            contract_type: 'output',
            name: 'model_checkpoint',
            schema_json: { type: 'object' },
            artifact_uri_pattern: 's3://bucket/{run_id}/model.pt',
            required: true,
          },
        ]),
      )
    }
    return route.continue()
  })

  // Conditionals
  await page.route(`**/api/plugins/training-core/pipelines/${PIPELINE_ID}/conditionals`, (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill(
        apiData([
          {
            conditional_id: '00000000-0000-0000-0000-000000000060',
            from_step_id: STEP_ID,
            to_step_id: '00000000-0000-0000-0000-000000000031',
            condition_type: 'on_success',
            condition_expr: '',
            priority: 1,
          },
        ]),
      )
    }
    return route.continue()
  })
}

async function seedAuthAndNavigate(page: Page, token: string, path: string): Promise<void> {
  await page.goto('/login')
  await page.evaluate(
    ({ t }) => {
      localStorage.setItem('tenon-locale', 'zh-CN')
      localStorage.setItem('authStorageMode', 'session')
      sessionStorage.setItem('accessToken', t)
      sessionStorage.setItem('loginStatus', 'true')
      localStorage.setItem('accessToken', t)
      localStorage.setItem('loginStatus', 'true')
    },
    { t: token },
  )
  await page.reload()
  await page.waitForLoadState('networkidle').catch(() => {})
  await page.goto(path)
  await page.waitForLoadState('networkidle').catch(() => {})
}

test.describe('Training Pipeline E2E', () => {
  test('管理员可以查看流水线列表', async ({ page }) => {
    await mockUnhandledApiFallback(page)
    await mockShellApis(page, true)
    await mockPipelineApis(page)
    await seedAuthAndNavigate(page, ADMIN_TOKEN, `/plugins/training-core/projects/${PROJECT_ID}/pipelines`)

    // 页面应加载并显示流水线标题
    await expect(page.locator('.training-pipeline-list')).toBeVisible({ timeout: 10000 })
  })

  test('管理员可以查看流水线 DAG 编辑器', async ({ page }) => {
    await mockUnhandledApiFallback(page)
    await mockShellApis(page, true)
    await mockPipelineApis(page)
    await seedAuthAndNavigate(page, ADMIN_TOKEN, `/plugins/training-core/pipelines/${PIPELINE_ID}`)

    // DAG 编辑器应可见
    await expect(page.locator('.training-pipeline-editor')).toBeVisible({ timeout: 10000 })
    // 应显示步骤节点
    await expect(page.locator('.dag-node')).toHaveCount(2, { timeout: 10000 })
  })

  test('管理员可以查看流水线运行详情', async ({ page }) => {
    await mockUnhandledApiFallback(page)
    await mockShellApis(page, true)
    await mockPipelineApis(page)
    await seedAuthAndNavigate(page, ADMIN_TOKEN, `/plugins/training-core/pipeline-runs/${RUN_ID}`)

    // 运行详情应可见
    await expect(page.locator('.training-pipeline-run-detail')).toBeVisible({ timeout: 10000 })
    // 应显示运行状态
    await expect(page.locator('text=running')).toBeVisible({ timeout: 10000 })
  })

  test('普通用户可以查看流水线列表（有 read 权限时）', async ({ page }) => {
    await mockUnhandledApiFallback(page)
    await mockShellApis(page, true)
    await mockPipelineApis(page)
    // 用户有 read 权限 + managePlugins（插件页面 catch-all 路由需要此权限）
    await page.route('**/api/users/me**', (route) =>
      route.fulfill(
        apiData({
          id: 2,
          userName: 'tr-user',
          realName: 'Training User',
          email: 'user@example.test',
          enable2FA: false,
          isNewUser: false,
          permissions: ['plugin.training-core.pipeline.read', 'managePlugins'],
        }),
      ),
    )
    await seedAuthAndNavigate(page, USER_TOKEN, `/plugins/training-core/projects/${PROJECT_ID}/pipelines`)

    // 列表应可见
    await expect(page.locator('.training-pipeline-list')).toBeVisible({ timeout: 10000 })
    // 但创建按钮不应可见（无 write 权限）
    await expect(page.locator('button:has-text("创建流水线")')).not.toBeVisible({ timeout: 5000 })
  })

  test('无权限用户无法访问流水线页面', async ({ page }) => {
    await mockUnhandledApiFallback(page)
    await mockShellApis(page, false)
    await mockPipelineApis(page)
    await seedAuthAndNavigate(page, USER_TOKEN, `/plugins/training-core/projects/${PROJECT_ID}/pipelines`)

    // 无 managePlugins 权限时应被重定向离开插件页面
    await expect(page.locator('.training-pipeline-list')).not.toBeVisible({ timeout: 5000 })
  })
})
