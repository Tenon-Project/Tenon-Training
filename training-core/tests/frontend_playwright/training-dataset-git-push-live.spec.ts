import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { expect, test, type Page } from '../../../../../../web_develop/node_modules/@playwright/test'

interface Account { username: string; password: string }

async function login(page: Page): Promise<string> {
  if (process.env.TRAINING_E2E_DISPOSABLE !== '1') throw new Error('需要一次性验收环境')
  const accountsFile = process.env.TRAINING_E2E_ACCOUNTS_FILE
  if (!accountsFile) throw new Error('需要私有验收账户文件')
  const accounts = JSON.parse(readFileSync(accountsFile, 'utf8')) as Record<string, Account>
  const account = accounts.apiadmin
  if (!account) throw new Error('缺少验收身份')
  await page.goto('/login')
  await page.getByRole('textbox', { name: '账户', exact: true }).fill(account.username)
  await page.getByRole('textbox', { name: '密码', exact: true }).fill(account.password)
  const authenticated = page.waitForResponse(response => response.url().endsWith('/api/auth/login') && response.request().method() === 'POST')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  const envelope = await (await authenticated).json()
  expect(envelope.status).toBe(1)
  expect(typeof envelope.data.access).toBe('string')
  await expect(page).not.toHaveURL(/\/login/)
  return envelope.data.access
}

function createRepository(): { directory: string; cleanup: () => void } {
  const directory = mkdtempSync(join(tmpdir(), 'tenon-git-push-'))
  const env = {
    ...process.env,
    GIT_TERMINAL_PROMPT: '0',
    GIT_AUTHOR_NAME: 'Tenon E2E',
    GIT_AUTHOR_EMAIL: 'e2e@example.com',
    GIT_COMMITTER_NAME: 'Tenon E2E',
    GIT_COMMITTER_EMAIL: 'e2e@example.com',
  }
  execFileSync('git', ['init', '-q', '-b', 'main'], { cwd: directory, env })
  writeFileSync(join(directory, 'dataset.txt'), 'dataset from git push\n')
  execFileSync('git', ['add', '.'], { cwd: directory, env })
  execFileSync('git', ['commit', '-q', '-m', 'dataset'], { cwd: directory, env })
  return {
    directory,
    cleanup: () => rmSync(directory, { recursive: true, force: true }),
  }
}

test('管理员通过 Git push 上传数据集并确认版本', async ({ page, context }) => {
  test.skip(process.env.TRAINING_E2E_GIT_PUSH !== '1', '需要 TRAINING_E2E_GIT_PUSH=1 的真实 Git 数据面')
  const projectId = process.env.TRAINING_E2E_PROJECT_ID
  if (!projectId) throw new Error('需要 TRAINING_E2E_PROJECT_ID')
  const token = await login(page)
  const datasetName = 'Git推送数据集-' + Date.now()
  const version = 'v' + Date.now()
  let datasetId = ''
  const repository = createRepository()

  try {
    await page.goto('/plugins/training-core/projects/' + projectId)
    await expect(page.getByRole('tab', { name: '数据集', exact: true })).toBeVisible({ timeout: 60_000 })
    await page.getByRole('tab', { name: '数据集', exact: true }).click()
    await expect(page.locator('.training-datasets')).toBeVisible({ timeout: 30_000 })
    await page.getByRole('button', { name: '上传数据', exact: true }).click()
    await expect(page.getByRole('heading', { name: '新建数据集', exact: true })).toBeVisible()
    await page.locator('[data-test="dataset-upload-name"] input').fill(datasetName)
    await page.locator('[data-test="dataset-upload-version"] input').fill(version)
    await page.getByRole('button', { name: 'Git', exact: true }).click()
    await expect(page.locator('[data-test="dataset-upload-external-file-name"]')).toHaveCount(0)
    const reserved = page.waitForResponse(response => response.url().endsWith('/datasets/reserve') && response.request().method() === 'POST')
    const prepared = page.waitForResponse(response => response.url().endsWith('/versions/prepare-upload') && response.request().method() === 'POST')
    await page.getByRole('button', { name: '签发推送凭证', exact: true }).click()
    const reserveResponse = await reserved
    expect(reserveResponse.status()).toBe(201)
    const reserveEnvelope = await reserveResponse.json()
    datasetId = reserveEnvelope.data.id
    const prepareResponse = await prepared
    expect(prepareResponse.status()).toBe(200)
    const prepareEnvelope = await prepareResponse.json()
    expect(prepareEnvelope.status).toBe(1)
    const ticket = prepareEnvelope.data
    expect(ticket.upload_mode).toBe('git_push')
    expect(ticket.token).toBeTruthy()
    expect(ticket.git_push_url).toContain('/git/datasets/' + datasetId + '/')

    const card = page.locator('[data-test="dataset-git-push-credentials"]')
    await expect(card).toBeVisible({ timeout: 30_000 })
    await expect(card).toContainText('已签发临时推送凭证')
    await expect(card).not.toContainText('Endpoint')
    await expect(card).not.toContainText('Access Key')
    await expect(card).not.toContainText('Session Token')
    await expect(page.locator('[data-test="dataset-git-command"]')).toContainText('••••••••')

    await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: new URL(page.url()).origin })
    await page.locator('[data-test="dataset-git-copy"]').click()
    const command = await page.evaluate(() => navigator.clipboard.readText())
    expect(command).toContain('git push https://oauth2:')
    expect(command).toContain('HEAD:main')
    expect(command).not.toContain('••••••••')

    const match = command.match(/^git push (\S+) HEAD:main$/)
    if (!match) throw new Error('复制的命令格式非法')
    execFileSync('git', ['push', match[1], 'HEAD:main'], {
      cwd: repository.directory,
      env: { ...process.env, GIT_TERMINAL_PROMPT: '0', GIT_SSL_NO_VERIFY: '1' },
      timeout: 120_000,
    })

    await expect(card).toContainText('服务端已接收', { timeout: 60_000 })
    const committed = page.waitForResponse(response => response.url().endsWith('/versions/commit-upload') && response.request().method() === 'POST')
    await page.locator('[data-test="dataset-upload-external-commit"]').click()
    const commitResponse = await committed
    expect(commitResponse.status()).toBe(201)
    const commitEnvelope = await commitResponse.json()
    expect(commitEnvelope.status).toBe(1)
    expect(commitEnvelope.data.version).toBe(version)
    expect(commitEnvelope.data.manifest_object_key).toContain('/' + version + '.bundle')
    expect(commitEnvelope.data.source_uri).toContain('refs/heads/main')
    await expect(page.getByText(datasetName, { exact: true }).filter({ visible: true })).toBeVisible()
  } finally {
    repository.cleanup()
    if (datasetId) {
      const deleted = await page.request.post('/api/plugins/training-core/datasets/' + datasetId + '/delete', {
        headers: { Authorization: 'Bearer ' + token },
        data: {},
        timeout: 30_000,
      })
      expect([200, 202]).toContain(deleted.status())
    }
  }
})
