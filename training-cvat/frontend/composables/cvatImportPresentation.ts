import type { CvatI18nParams } from './useCvatI18n.ts'

export interface CvatImportStatusMeta {
  label: string
  description: string
  color: string
  icon: string
  terminal: boolean
}

export type CvatTranslate = (key: string, fallback: string, params?: CvatI18nParams) => string

interface StatusDefinition {
  label: string
  description: string
  color: string
  icon: string
  terminal: boolean
}

const STATUS_META: Record<string, StatusDefinition> = {
  queued: { label: '等待开始', description: '等待后台处理', color: 'secondary', icon: 'mdi-clock-outline', terminal: false },
  exporting: { label: '正在请求导出', description: '正在向 CVAT 请求导出数据', color: 'primary', icon: 'mdi-cloud-upload-outline', terminal: false },
  waiting_cvat: { label: '等待 CVAT 生成文件', description: 'CVAT 正在打包图像与标注', color: 'primary', icon: 'mdi-progress-clock', terminal: false },
  importing: { label: '正在保存数据', description: '正在解包并写入数据集存储', color: 'primary', icon: 'mdi-database-arrow-down-outline', terminal: false },
  validating: { label: '正在校验数据', description: '正在检查目录结构和训练入口', color: 'info', icon: 'mdi-shield-check-outline', terminal: false },
  completed: { label: '导入完成', description: '数据集版本已准备好，可以用于训练', color: 'success', icon: 'mdi-check-circle-outline', terminal: true },
  failed: { label: '导入失败', description: '导入未创建可用的数据集版本', color: 'error', icon: 'mdi-alert-circle-outline', terminal: true },
  cancelled: { label: '已取消', description: '导入已停止，未创建数据集版本', color: 'default', icon: 'mdi-cancel', terminal: true },
}

const TEMPLATE_LABELS: Record<string, string> = {
  'ultralytics-yolo-detect': 'Ultralytics YOLO 检测',
  'ultralytics-yolo-segment': 'Ultralytics YOLO 分割',
  'ultralytics-yolo-pose': 'Ultralytics YOLO 姿态估计',
  'ultralytics-yolo-obb': 'Ultralytics YOLO 旋转框',
  'coco-detection': 'COCO 检测',
}

const FALLBACK_STATUS: StatusDefinition = {
  label: '处理中',
  description: '系统正在处理此导入任务',
  color: 'primary',
  icon: 'mdi-progress-question',
  terminal: false,
}

export function cvatImportStatusMeta(status: string, t: CvatTranslate): CvatImportStatusMeta {
  const definition = STATUS_META[status] || FALLBACK_STATUS
  const key = STATUS_META[status] ? status : 'unknown'
  return {
    ...definition,
    label: t(`training_cvat.status.${key}.label`, definition.label),
    description: t(`training_cvat.status.${key}.description`, definition.description),
  }
}

export function cvatSourceLabel(kind: string, name: string | undefined, t: CvatTranslate): string {
  const type = kind === 'task'
    ? t('training_cvat.common.task', 'CVAT Task')
    : t('training_cvat.common.project', 'CVAT Project')
  return `${type} · ${name || t('training_cvat.common.resourceFallback', '未命名资源')}`
}

export function cvatTemplateLabel(templateId: string, t: CvatTranslate): string {
  const fallback = TEMPLATE_LABELS[templateId]
  return fallback
    ? t(`training_cvat.templates.${templateId}`, fallback)
    : t('training_cvat.templates.unknown', '未知模板')
}

export function cvatDateTimeLabel(value: string | null | undefined, t: CvatTranslate): string {
  if (!value) return t('training_cvat.common.notAvailable', '—')
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}
