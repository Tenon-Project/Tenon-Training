// @training-dataset-lifecycle 数据集生命周期验收（上传后版本回读）：
// 上传点（training_datasets_upload）经浏览器完成数据集创建后，本 spec 经
// 已登录会话的 API 回读数据集/版本 UUID（运行期资源识别——内部 UUID 不经
// UI 呈现，禁止硬编码），产出到统一参数表供依赖点消费；第二条用例消费
// 前一点产出的版本 UUID 回查 API，验证参数流（produces → requires）真实
// 生效且产出值是真实可查资源。
// 前置：上传点失败/跳过时本点经显式 depends 传递跳过（调度器记录 dep: 原因）。
import { expect, type Page } from '../../../../../../../web_develop/node_modules/@playwright/test'
import { test } from './support/pointResult'
import { produce } from './support/produce'
import { pStr } from './support/params'
import { DATASET_VERSION, datasetName } from './support/datasets'
import { getJson, projectIdFromUrl, type PaginatedData } from './support/api'
import { loginAs } from './support/login'
import { ensureProjectUrl } from './support/projects'

const API_PREFIX = '/api/plugins/training-core'

/** 经 API 定位运行名数据集（上传点创建），返回数据集行。 */
async function findDataset(page: Page, projectId: string) {
  const data = (await getJson(
    page, `${API_PREFIX}/projects/${projectId}/datasets?page=1&pageSize=200`)) as PaginatedData
  const name = datasetName()
  const row = data.list.find(r => r.name === name && r.archived === false)
  if (!row) {
    throw new Error(`API 中未找到数据集 ${name}（已归档或上传点未成功创建）`)
  }
  return row
}

test.describe('@training-dataset-lifecycle 数据集版本回读', () => {
  test('数据集版本 API 回读（上传后产出版本 UUID）', async ({ page }) => {
    await loginAs(page, 'admin')
    const url = await ensureProjectUrl(page)
    const projectId = projectIdFromUrl(url)

    const ds = await findDataset(page, projectId)
    const versions = (await getJson(
      page, `${API_PREFIX}/projects/${projectId}/datasets/${ds.id}/versions?page=1&pageSize=200`
    )) as PaginatedData
    const version = versions.list.find(r => r.version === DATASET_VERSION)
    if (!version) {
      throw new Error(`数据集 ${datasetName()} 未找到版本 ${DATASET_VERSION}`)
    }
    // 版本行完整性：有内容哈希、有文件、大小非零（样例 CSV 3 行）
    expect(String(version.content_hash)).not.toBe('')
    expect(Number(version.file_count)).toBeGreaterThanOrEqual(1)
    expect(Number(version.total_size_bytes)).toBeGreaterThan(0)

    produce('dataset_version_id', String(version.id))
  })

  test('数据集版本参数流回读（消费产出版本 UUID）', async ({ page }) => {
    // 参数来自统一参数表：前一点（produces）运行期注入；缺失时调度器已按
    // 环境跳过处理本点，这里防御性取值（直跑 spec 时给出可诊断报错）
    const producedId = pStr('dataset_version_id')

    await loginAs(page, 'admin')
    const url = await ensureProjectUrl(page)
    const projectId = projectIdFromUrl(url)

    const ds = await findDataset(page, projectId)
    const versions = (await getJson(
      page, `${API_PREFIX}/projects/${projectId}/datasets/${ds.id}/versions?page=1&pageSize=200`
    )) as PaginatedData
    const row = versions.list.find(r => String(r.id) === producedId)
    if (!row) {
      throw new Error(`产出值 ${producedId} 不是该数据集下可查的版本`)
    }
    // 产出值归属校验：同一项目、同一数据集、固定版本号——参数流消费的是
    // 真实资源，而非串味的其他版本/项目
    expect(String(row.dataset_id)).toBe(String(ds.id))
    expect(String(row.project_id)).toBe(projectId)
    expect(row.version).toBe(DATASET_VERSION)
  })
})
