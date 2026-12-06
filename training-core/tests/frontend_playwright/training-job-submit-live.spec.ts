import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import JSZip from '../../../../web_develop/node_modules/jszip'
import { expect, test, type Page } from '../../../../web_develop/node_modules/@playwright/test'

interface Account { username: string; password: string }

function stackDirectory(): string {
  const statePath = process.env.TRAINING_GPU_E2E_STATE
  if (!statePath) throw new Error('需要 TRAINING_GPU_E2E_STATE')
  return dirname(statePath)
}

async function login(page: Page): Promise<string> {
  if (process.env.TRAINING_E2E_DISPOSABLE !== '1') throw new Error('需要一次性验收环境')
  const directory = stackDirectory()
  const account = (JSON.parse(readFileSync(join(directory, 'accounts.json'), 'utf8')) as Record<string, Account>).admin
  if (!account) throw new Error('缺少验收管理员')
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

async function createSnapshot(page: Page, token: string, projectId: string, filename: string): Promise<string> {
  const source = [
    'import csv', 'from pathlib import Path', 'import torch',
    "files = list(Path('/workspace/datasets').rglob('samples.csv'))",
    'assert len(files) == 1, files',
    'with files[0].open() as stream: rows = list(csv.DictReader(stream))',
    'assert len(rows) == 8', 'assert torch.cuda.is_available()', 'torch.manual_seed(7)',
    "x = torch.tensor([[float(row['x'])] for row in rows], device='cuda')",
    "y = torch.tensor([[float(row['y'])] for row in rows], device='cuda')",
    "model = torch.nn.Linear(1, 1).cuda()", 'optimizer = torch.optim.SGD(model.parameters(), lr=0.01)',
    'initial = torch.nn.functional.mse_loss(model(x), y).item()',
    'for step in range(200):', '    optimizer.zero_grad()',
    '    loss = torch.nn.functional.mse_loss(model(x), y)', '    loss.backward()', '    optimizer.step()',
    'final = torch.nn.functional.mse_loss(model(x), y).item()', 'assert final < initial * 0.05, (initial, final)',
    "torch.save(model.state_dict(), '/workspace/checkpoints/model.pt')",
    "print(f'BROWSER_GPU_SUBMIT_READY rows={len(rows)} device={x.device} loss={final:.6f}', flush=True)",
  ].join('\n') + '\n'
  const zip = new JSZip()
  zip.file('train.py', source)
  const content = await zip.generateAsync({ type: 'nodebuffer' })
  const headers = { Authorization: 'Bearer ' + token }
  // 代码页不再提供「上传代码包」入口：版本一律来自 Git 提交。
  // 本用例仍需一份可用代码镜像，因此直接走上传包 API 准备（与 UI 解耦）。
  const preparedResponse = await page.request.post('/api/plugins/training-core/code-uploads', {
    headers,
    data: { project_id: projectId, source_filename: filename, size_bytes: content.length },
  })
  expect(preparedResponse.status()).toBe(201)
  const prepared = (await preparedResponse.json()).data as { id: string; presigned_put_url: string }
  await page.request.put(prepared.presigned_put_url, {
    headers: { 'Content-Type': 'application/zip' },
    data: content,
  })
  const completed = page.waitForResponse(response => response.url().endsWith('/complete') && response.request().method() === 'POST')
  await page.request.post('/api/plugins/training-core/code-uploads/' + prepared.id + '/complete', { headers })
  const complete = await completed
  expect(complete.status()).toBe(202)
  const completeEnvelope = await complete.json()
  expect(completeEnvelope.status).toBe(1)
  const snapshotId = completeEnvelope.data.snapshot.id as string
  const deadline = Date.now() + 180_000
  while (Date.now() < deadline) {
    const listing = await page.request.get('/api/plugins/training-core/code-snapshots?project_id=' + projectId, { headers })
    expect(listing.status()).toBe(200)
    const envelope = await listing.json()
    const snapshot = envelope.data.list.find((item: { id: string }) => item.id === snapshotId)
    if (snapshot?.status === 'ready') return snapshotId
    if (snapshot?.status === 'failed') throw new Error('代码镜像准备失败')
    await page.waitForTimeout(2000)
  }
  throw new Error('代码镜像未在限定时间就绪')
}

async function uploadDataset(page: Page, projectId: string): Promise<{ id: string; label: string }> {
  const label = '回归训练样本-' + Date.now()
  await page.goto('/plugins/training-core/projects/' + projectId)
  await page.getByRole('tab', { name: '数据集', exact: true }).click()
  await page.getByRole('button', { name: '上传数据', exact: true }).click()
  await page.locator('[data-test="dataset-upload-name"] input').fill(label)
  await page.locator('[data-test="dataset-upload-version"] input').fill('v1')
  await page.locator('.dataset-upload input[type="file"]').first().setInputFiles({
    name: 'samples.csv', mimeType: 'text/csv',
    buffer: Buffer.from('x,y\n0,1\n1,3\n2,5\n3,7\n4,9\n5,11\n6,13\n7,15\n'),
  })
  const committed = page.waitForResponse(response => response.url().endsWith('/commit-upload') && response.request().method() === 'POST')
  await page.locator('[data-test="dataset-upload-web-submit"]').click()
  const response = await committed
  expect(response.status()).toBe(201)
  const payload = await response.json()
  expect(payload.status).toBe(1)
  expect(payload.data.id).toMatch(/^[0-9a-f-]{36}$/)
  await expect(page.getByRole('heading', { name: '新建数据集', exact: true })).toHaveCount(0)
  return { id: payload.data.id, label }
}

test('管理员通过页面上传数据和代码、提交真实 GPU 训练并读取日志', async ({ page }, testInfo) => {
  const directory = stackDirectory()
  const resources = JSON.parse(readFileSync(join(directory, 'job.json'), 'utf8')) as {
    project_id: string
    experiment_id: string
  }
  const token = await login(page)
  const dataset = await uploadDataset(page, resources.project_id)
  const filename = 'browser-gpu-submit-' + Date.now() + '.zip'
  const snapshotId = await createSnapshot(page, token, resources.project_id, filename)
  const submitPath = '/plugins/training-core/experiments/' + resources.experiment_id + '/jobs/submit'
  await page.goto(submitPath)
  await expect(page.getByRole('heading', { name: '提交训练任务', exact: true })).toBeVisible({ timeout: 60_000 })

  const envPreset = page.getByLabel('环境预设', { exact: true })
  await envPreset.locator('xpath=ancestor::div[contains(@class,"v-field")][1]').click()
  await page.getByRole('option', { name: /YOLO GPU 验收/ }).click()
  await expect(page.getByLabel('环境版本', { exact: true })).not.toHaveValue('')

  // 代码镜像默认选中最新一条（无需手选）；这里只断言已有一个非空版本。
  const codeVersion = page.getByLabel('代码镜像', { exact: true })
  await expect(codeVersion).not.toHaveValue('')
  await expect(page.getByLabel('入口命令', { exact: true })).toHaveValue('train.py')
  await page.getByRole('button', { name: '修改数据集', exact: true }).click()
  await page.getByLabel('数据集版本（可选）', { exact: true }).locator('xpath=ancestor::div[contains(@class,"v-field")][1]').click()
  await page.getByRole('option', { name: new RegExp(dataset.label) }).click()
  await page.keyboard.press('Escape')

  const vendor = page.getByLabel('GPU 厂商', { exact: true })
  if (!(await vendor.inputValue()).trim()) {
    await vendor.locator('xpath=ancestor::div[contains(@class,"v-field")][1]').click()
    await page.getByRole('option').first().click()
  }
  const submitted = page.waitForResponse(response =>
    response.url().endsWith('/experiments/' + resources.experiment_id + '/jobs/submit') && response.request().method() === 'POST')
  await page.getByRole('button', { name: '提交任务', exact: true }).click()
  const response = await submitted
  const responseText = await response.text()
  expect(response.status(), responseText).toBe(201)
  const envelope = JSON.parse(responseText)
  expect(envelope.status).toBe(1)
  const jobId = envelope.data.job_id as string
  expect(jobId).toMatch(/^[0-9a-f-]{36}$/)
  await expect(page).toHaveURL(new RegExp('/jobs/' + jobId), { timeout: 30_000 })

  const headers = { Authorization: 'Bearer ' + token }
  await expect.poll(async () => {
    const current = await page.request.get('/api/plugins/training-core/jobs/' + jobId, { headers })
    const payload = await current.json()
    return payload.data?.state
  }, { timeout: 300_000, intervals: [3000] }).toBe('completed')

  const detail = await page.request.get('/api/plugins/training-core/jobs/' + jobId, { headers })
  const detailEnvelope = await detail.json()
  expect(detailEnvelope.data.code_snapshot_id).toBe(snapshotId)
  expect(detailEnvelope.data.dataset_version_ids).toEqual([dataset.id])
  expect(detailEnvelope.data.exit_code).toBe(0)

  await page.goto('/plugins/training-core/jobs/' + jobId + '?tab=logs')
  await page.getByRole('tab', { name: '日志', exact: true }).click()
  await expect(page.getByText('BROWSER_GPU_SUBMIT_READY', { exact: false })).toBeVisible({ timeout: 60_000 })
  await expect(page.getByText('rows=8 device=cuda:0', { exact: false })).toBeVisible()
  await page.reload()
  await expect(page.getByText('BROWSER_GPU_SUBMIT_READY', { exact: false })).toBeVisible({ timeout: 60_000 })
  await page.screenshot({ path: testInfo.outputPath('job-submit-final.png'), fullPage: true })
})
