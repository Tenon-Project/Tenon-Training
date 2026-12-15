// Training 域共享助手：临时验收数据集的命名约定（单一来源）。
// 上传 spec（浏览器建数据集）与生命周期 spec（API 回读版本）必须共用
// 同一名称推导——两处各自硬编码会让跨点寻址漂移（改了命名只改一处，
// 另一处永远找不到数据集）。
import { loadParams } from './params'

/** 临时验收数据集名（派生自运行名，去连字符截断 8 位；跨轮幂等复用）。 */
export function datasetName(): string {
  const runName = String(loadParams()['run_name'] || 'smtest')
  return `accds${runName.replace(/-/g, '').slice(0, 8)}`
}

/** 上传样例的固定版本号（与上传 spec 表单输入一致）。 */
export const DATASET_VERSION = 'v1.0.0'
