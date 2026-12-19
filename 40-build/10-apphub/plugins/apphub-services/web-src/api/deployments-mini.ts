import { request } from '@apphub/sdk'

/**
 * 部署解绑端点（`DELETE /api/apps/{app}/versions/{install}/deployments/{bundleServiceId}`）。
 *
 * 服务屏的「解绑」只调这一个函数；完整部署 API 归 `apphub-apps` 插件，这里不跨插件
 * import，只保留最小形状。
 */

const enc = encodeURIComponent

export interface DeploymentRemoveResult {
  removed: boolean
  stopped: boolean
}

const base = (appId: string, installId: string) =>
  `/api/apps/${enc(appId)}/versions/${enc(installId)}`

export const removeDeployment = (
  appId: string,
  installId: string,
  bundleServiceId: string,
  body: { stop?: boolean } = { stop: true },
) =>
  request<DeploymentRemoveResult>(
    `${base(appId, installId)}/deployments/${enc(bundleServiceId)}`,
    { method: 'DELETE', body },
  )
