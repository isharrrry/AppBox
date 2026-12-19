import { request } from '@apphub/sdk'

/**
 * 应用端点的最小子集：服务屏只在「解绑应用托管服务」时需要读应用当前安装。
 *
 * 完整应用 API 归 `apphub-apps` 插件；服务插件不跨插件 import，只保留自己用到的
 * `getApp` 与它返回的两个类型（字段照契约原样声明，不改名、不补默认值）。
 */

const enc = encodeURIComponent

export interface InstallView {
  id: string
  app_id: string
  version: string
  name: string
  kind: string
  install_path: string
  entry: string
  args: string[]
  category: string
  description: string
  icon: string
  source_id: string
  source_url: string
  digest: string
  size_bytes: number
  risk: string
  active: boolean
  has_bundle: boolean
  bundle_services: string[]
  created_at?: number
  updated_at?: number
}

export interface AppView {
  id: string
  external_id?: string
  name: string
  category: string
  description: string
  icon: string
  active_install_id: string
  installs: InstallView[]
  has_bundle: boolean
  /** 契约只说明「部署服务摘要」，不同版本字段可能不同，界面按只读列表展示。 */
  bundle_services: unknown[]
  created_at?: number
  updated_at?: number
}

export const getApp = (appId: string) => request<AppView>(`/api/apps/${enc(appId)}`)
