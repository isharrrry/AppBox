import { request } from '@apphub/sdk'

/** 部署清单、服务绑定与卸载（§5）端点。 */

const enc = encodeURIComponent

export interface DeploymentMode {
  key?: string
  label?: string
  executable?: string
  args?: string[]
  cwd?: string
  ports?: number[]
  url?: string
  env?: Record<string, string>
  [key: string]: unknown
}

export interface DeploymentService {
  bundle_service_id: string
  service_id: string
  label: string
  group: string
  default_mode: string
  modes: DeploymentMode[]
  status: 'available' | 'conflict' | 'invalid' | string
  reason: string
  bound: boolean
}

export interface DeploymentBundle {
  bundle: { present: boolean; path: string; error?: string }
  services: DeploymentService[]
}

export interface DeploymentAddResult {
  added: Array<string | Record<string, unknown>>
  skipped: Array<string | Record<string, unknown>>
  conflicts: Array<string | Record<string, unknown>>
}

export interface DeploymentRemoveResult {
  removed: boolean
  stopped: boolean
}

export interface UninstallService {
  service_id: string
  label: string
  running: boolean
}

export interface UninstallPreview {
  kind: string
  install_id: string
  services: UninstallService[]
  files: string[]
  kept_user_data: string[]
}

export interface UninstallBody {
  stop_services?: boolean
  remove_files?: boolean
  remove_user_data?: boolean
}

export interface UninstallResult {
  removed_services: string[]
  removed_files: number
  kept_user_data: string[]
  errors: string[]
}

const base = (appId: string, installId: string) =>
  `/api/apps/${enc(appId)}/versions/${enc(installId)}`

export const getDeployments = (appId: string, installId: string) =>
  request<DeploymentBundle>(`${base(appId, installId)}/deployments`)

export const addDeployments = (appId: string, installId: string, serviceIds: string[]) =>
  request<DeploymentAddResult>(`${base(appId, installId)}/deployments`, {
    method: 'POST',
    body: { service_ids: serviceIds },
  })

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

export const previewUninstall = (appId: string, installId: string) =>
  request<UninstallPreview>(`${base(appId, installId)}/uninstall-preview`)

export const uninstallInstall = (appId: string, installId: string, body: UninstallBody = {}) =>
  request<UninstallResult>(`${base(appId, installId)}/uninstall`, { method: 'POST', body })
