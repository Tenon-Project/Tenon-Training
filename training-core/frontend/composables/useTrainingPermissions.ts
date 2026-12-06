import { inject } from 'vue'

export type TrainingPermissionInput = string | string[]

export interface TrainingPluginSdkPermissions {
  hasPermission?: (permission: TrainingPermissionInput) => boolean
}

export interface TrainingPermissions {
  hasPermission: (permission: TrainingPermissionInput) => boolean
}

/**
 * 读取宿主注入的插件权限判断能力。
 *
 * 独立预览环境没有宿主 SDK 时默认拒绝权限，用于保护训练管理写操作入口。
 */
export function useTrainingPermissions(): TrainingPermissions {
  const pluginSDK = inject<TrainingPluginSdkPermissions | null>('pluginSDK', null)

  /** 判断当前用户是否拥有指定训练管理权限。 */
  function hasPermission(permission: TrainingPermissionInput): boolean {
    try {
      return Boolean(pluginSDK?.hasPermission?.(permission))
    } catch {
      return false
    }
  }

  return { hasPermission }
}
