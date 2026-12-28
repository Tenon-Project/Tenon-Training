import { expect, test } from '@playwright/test'
import { mkdir, readFile } from 'node:fs/promises'
import { join, resolve, sep } from 'node:path'
import { apiData, loginThroughUi } from './support/auth'

const plugin = 'training-core'
const root = resolve(process.cwd(), '../src/plugins/training/training-core/frontend')
const routePath = `/plugins/${plugin}/projects`

const meta = {
  plugin_id: plugin,
  plugin_name: 'Training Core',
  component_name: 'TrainingProjectsList',
  component_type: 'page',
  entry_file: 'TrainingProjectsList.vue',
  route_path: routePath,
  title: '训练项目',
  required_permission: 'plugin.training-core.project.read',
  frontend_dependencies: ['vue-router'],
}

const user = {
  id: 1,
  userName: 'admin',
  realName: 'Admin',
  email: 'admin@example.test',
  enable2FA: false,
  isNewUser: false,
  roleId: null,
  roleIds: [],
  roleName: null,
  permissions: [
    'plugin.training-core.project.read',
    'plugin.training-core.project.write',
    'plugin.training-core.project.admin',
    'plugin.training-core.job.read',
  ],
}

const sampleProjects = [
  {
    id: '123e4567-e89b-12d3-a456-426614174011',
    name: 'YOLO11 行人检测',
    description: '',
    default_resource_pool: { slug: 'tesla-p4', name: 'Tesla P4' },
    project_status: 'idle',
    experiment_count: 1,
    running_job_count: 0,
    member_count: 1,
    can_manage_project: true,
    created_by: { id: 1, username: 'admin', display_name: 'Admin' },
    created_by_id: 1,
    updated_at: '2026-12-25T22:32:00+08:00',
  },
  {
    id: '123e4567-e89b-12d3-a456-426614174012',
    name: '图像分类基线训练',
    description: '基于 PyTorch 的视觉分类基准实验与评估',
    default_resource_pool: { slug: 'tesla-p4', name: 'Tesla P4' },
    project_status: 'idle',
    experiment_count: 2,
    running_job_count: 0,
    member_count: 3,
    can_manage_project: true,
    created_by: { id: 1, username: 'admin', display_name: 'Admin' },
    created_by_id: 1,
    updated_at: '2026-12-25T20:15:00+08:00',
  },
]

test('新建训练项目模态框交互、折叠配置与创建提交流程', async ({ page }) => {
  test.setTimeout(120_000)
  const consoleErrors: string[] = []
  page.on('console', msg => {
    if (msg.type() === 'error') consoleErrors.push(msg.text())
  })
  page.on('pageerror', err => consoleErrors.push(err.message))

  await loginThroughUi(page, { user, redirectTo: '/' })
  await page.unrouteAll({ behavior: 'ignoreErrors' })

  let createdPayload: Record<string, unknown> | null = null
  const screenshotDir = process.env.MODAL_SCREENSHOT_DIR || ''

  await page.route(/^https?:\/\/[^/]+\/api\//, async route => {
    const pathname = new URL(route.request().url()).pathname
    const method = route.request().method()
    if (pathname === '/api/install/status') return route.fulfill(apiData({ installed: true }))
    if (pathname === '/api/auth/status') return route.fulfill(apiData({ authenticated: true, user_id: user.id }))
    if (pathname === '/api/users/me') return route.fulfill(apiData(user))
    if (pathname === '/api/settings/server-config') {
      return route.fulfill(apiData({ init: true, installed: true, webSite_name: 'Tenon', forceTwoFactorBind: false }))
    }
    if (pathname === '/api/plugins/') {
      return route.fulfill(apiData([{ id: plugin, name: 'Training Core', status: 'enabled', desired_status: 'enabled', loaded: true }]))
    }
    if (pathname === '/api/plugins/components' || pathname === '/api/plugins/training-core/frontend') {
      return route.fulfill(apiData([meta]))
    }
    if (pathname.startsWith('/api/plugins/training-core/static/')) {
      const file = resolve(root, decodeURIComponent(pathname.slice('/api/plugins/training-core/static/'.length)))
      if (!file.startsWith(root + sep)) return route.fulfill({ status: 404 })
      try {
        return route.fulfill({ status: 200, contentType: 'text/plain', body: await readFile(file, 'utf8') })
      } catch {
        return route.fulfill({ status: 404 })
      }
    }
    if (pathname === '/api/plugins/training-core/pools/me' && method === 'GET') {
      return route.fulfill(apiData({ is_system_admin: true, configured: true, unlimited: true, remaining_this_cycle: null }))
    }
    if (pathname === '/api/plugins/training-core/projects' && method === 'GET') {
      return route.fulfill(apiData({ list: sampleProjects, maxPage: 1, currentPage: 1 }))
    }
    if (pathname === '/api/plugins/training-core/container-images' && method === 'GET') {
      return route.fulfill(apiData({
        list: [
          {
            id: 'img-1',
            name: 'pytorch',
            repository: 'pytorch/pytorch',
            tag: '2.4.0-cuda12.1',
            architecture: 'x86_64',
            push_reference: 'registry.local/pytorch/pytorch:2.4.0-cuda12.1',
          },
        ],
      }))
    }
    if (pathname === '/api/plugins/training-core/projects/create' && method === 'POST') {
      createdPayload = route.request().postDataJSON() as Record<string, unknown>
      return route.fulfill(apiData({ id: '123e4567-e89b-12d3-a456-426614174099', ...createdPayload }))
    }
    return route.fulfill(apiData([]))
  })

  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(routePath)
  await expect(page.getByText('YOLO11 行人检测', { exact: true }).first()).toBeVisible({ timeout: 60_000 })

  // 1. 取消关闭会清空脏草稿
  await page.getByRole('button', { name: '新建项目' }).first().click()
  const dialog = page.locator('.training-project-form')
  await expect(dialog).toBeVisible({ timeout: 15_000 })
  await dialog.locator('[data-test="training-project-name"] input').fill('临时草稿')
  await dialog.locator('[data-test="training-project-quota"] input').fill('-5')
  await expect(dialog.getByText('配额不能为负')).toBeVisible()
  await dialog.locator('[data-test="training-project-cancel"]').click()
  await expect(dialog).toBeHidden()

  // 2. 重新打开：草稿已重置，默认零配额提示可见，高级配置默认折叠
  await page.getByRole('button', { name: '新建项目' }).first().click()
  await expect(dialog).toBeVisible({ timeout: 15_000 })
  await expect(dialog.getByRole('heading', { name: '新建训练项目' })).toBeVisible()
  await expect(dialog.locator('[data-test="training-project-name"] input')).toHaveValue('')
  await expect(dialog.locator('[data-test="training-project-quota"] input')).toHaveValue('0')
  await expect(dialog.locator('[data-test="training-project-quota"] input')).toHaveAttribute('type', 'text')
  await expect(dialog.locator('[data-test="quota-zero-warning"]')).toBeVisible()
  const advancedDetails = dialog.locator('[data-test="training-project-advanced"]')
  await expect(advancedDetails).not.toHaveAttribute('open', '')
  await expect(dialog.locator('[data-test="training-project-submit"]')).toBeDisabled()

  if (screenshotDir) {
    await page.waitForTimeout(350)
    await mkdir(screenshotDir, { recursive: true })
    await page.screenshot({ path: join(screenshotDir, 'project-modal-default-full.png') })
    await dialog.screenshot({ path: join(screenshotDir, 'project-modal-default.png') })
  }

  // 2.5 先点快捷配额芯片和展开高级配置不应提前触发「项目名称必填」错误，且高级面板内输入框高度与外部紧凑框一致（40px）
  await dialog.locator('[data-test="training-project-quota-preset-50"]').click()
  await expect(dialog.getByText('项目名称必填')).toHaveCount(0)
  await dialog.locator('[data-test="training-project-advanced-toggle"]').click()
  await expect(advancedDetails).toHaveAttribute('open', '')
  await expect(dialog.getByText('项目名称必填')).toHaveCount(0)

  const compactHeight = async (selector: string) =>
    dialog.locator(`${selector} .v-field`).evaluate(el => Math.round(el.getBoundingClientRect().height))
  const nameHeight = await compactHeight('[data-test="training-project-name"]')
  const quotaHeight = await compactHeight('[data-test="training-project-quota"]')
  const slugHeight = await compactHeight('[data-test="training-project-slug"]')
  const thresholdHeight = await compactHeight('[data-test="training-project-threshold"]')
  const imageHeight = await compactHeight('[data-test="training-project-image"]')
  expect(nameHeight).toBe(40)
  expect(quotaHeight).toBe(40)
  expect(slugHeight).toBe(40)
  expect(thresholdHeight).toBe(40)
  expect(imageHeight).toBe(40)

  // 清空配额失焦后 GPU·小时 后缀仍保持可见
  const quotaInput = dialog.locator('[data-test="training-project-quota"] input')
  await quotaInput.fill('')
  await quotaInput.blur()
  const quotaSuffixOpacity = await dialog.locator('[data-test="training-project-quota"] .v-text-field__suffix')
    .evaluate(el => Number(getComputedStyle(el).opacity))
  expect(quotaSuffixOpacity).toBe(1)

  // 折叠回高级配置以继续完整流程
  await dialog.locator('[data-test="training-project-advanced-toggle"]').click()
  await expect(advancedDetails).not.toHaveAttribute('open', '')

  // 3. 项目名称按 Enter 跳转至描述框，不误提交
  const nameInput = dialog.locator('[data-test="training-project-name"] input')
  await nameInput.fill('多模态检索微调')
  await nameInput.press('Enter')
  await expect(dialog.locator('[data-test="training-project-description"] textarea')).toBeFocused()
  expect(createdPayload).toBeNull()

  await dialog.locator('[data-test="training-project-description"] textarea').fill('用于图文跨模态向量检索模型微调与评测')
  await dialog.locator('[data-test="training-project-quota-preset-100"]').click()
  await expect(dialog.locator('[data-test="training-project-quota"] input')).toHaveValue('100')
  await expect(dialog.locator('[data-test="training-project-quota-preset-100"]')).toHaveAttribute('aria-pressed', 'true')
  await expect(dialog.locator('[data-test="quota-zero-warning"]')).toBeHidden()
  await expect(dialog.locator('[data-test="training-project-submit"]')).toBeEnabled()

  // 4. 展开高级与可选配置，检查默认镜像占位符、刷新按钮及 Combobox 内回车不误提交
  await dialog.locator('[data-test="training-project-advanced-toggle"]').click()
  await expect(advancedDetails).toHaveAttribute('open', '')
  const imageInput = dialog.locator('[data-test="training-project-image"] input')
  await expect(imageInput).toHaveAttribute('placeholder', /镜像引用/)
  await expect(dialog.locator('[data-test="training-project-image-refresh"]')).toBeVisible()

  await dialog.locator('[data-test="training-project-slug"] input').fill('multimodal-retrieval')
  await dialog.locator('[data-test="training-project-threshold"] input').fill('50')
  await expect(dialog.locator('[data-test="training-project-advanced-toggle"]')).toContainText('已填写 2 项')

  if (screenshotDir) {
    await page.waitForTimeout(280)
    await dialog.screenshot({ path: join(screenshotDir, 'project-modal-expanded.png') })
    await page.screenshot({ path: join(screenshotDir, 'project-modal-expanded-full.png') })
  }

  // 验证提交前对前后空白做规范裁剪
  await dialog.locator('[data-test="training-project-slug"] input').fill('  multimodal-retrieval  ')

  // 在 Combobox 输入自定义镜像并按 Enter 确认，不应意外触发弹窗提交
  await imageInput.fill('pytorch/pytorch:2.4.0-cuda12.1')
  await imageInput.press('Enter')
  await expect(dialog).toBeVisible()
  expect(createdPayload).toBeNull()
  await expect(dialog.locator('[data-test="training-project-advanced-toggle"]')).toContainText('已填写 3 项')

  // 5. 正式提交并验证裁剪后的请求载荷
  await dialog.locator('[data-test="training-project-submit"]').click()
  await expect(dialog).toBeHidden({ timeout: 15_000 })
  expect(createdPayload).toMatchObject({
    name: '多模态检索微调',
    pool_total_gpu_hours: '100',
    description: '用于图文跨模态向量检索模型微调与评测',
    slug: 'multimodal-retrieval',
    agent_auto_approve_threshold_gpu_hours: '50',
    default_image: 'pytorch/pytorch:2.4.0-cuda12.1',
  })
  expect(consoleErrors).toEqual([])
})
