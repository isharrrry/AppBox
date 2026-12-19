import { request, uploadForm } from '@apphub/sdk'
import type { PluginDeployResult } from '../lib/plugin-deploy'

/**
 * 应用（§1）端点的类型化封装。
 *
 * 字段名严格照《API契约》的数据视图声明：这里只声明、不改名、不补默认值，
 * 「后端没给」与「后端给了空值」在界面上不是一回事。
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
  /** P7：应用包内插件的部署结果（由壳部署桥按 install_id 记录）；普通应用没有。 */
  plugin_deploy?: PluginDeployResult | null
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
  /** 最近一次安装版本的创建时间（AppView 顶层汇总，用于「安装时间」排序）。 */
  installed_at?: number
  /** 最近一次打开（启动）应用的时间；未打开过为 0。 */
  last_used_at?: number
  created_at?: number
  updated_at?: number
}

export interface AppListResult {
  apps: AppView[]
  categories: string[]
}

export type ImportKind = 'reference' | 'copy'

/** 应用列表排序：默认最近使用优先；安装时间支持新→旧与旧→新。 */
export type AppSort = 'recent' | 'installed_desc' | 'installed_asc' | 'category' | 'name'

export interface ImportAppBody {
  path: string
  kind: ImportKind
  name?: string
  version?: string
  category?: string
  description?: string
  entry?: string
  args?: string[]
}

export interface ImportAppResult {
  app: AppView
  install: InstallView
  created: boolean
  bundle: { present: boolean; services: unknown[] }
}

export interface UploadResult {
  path: string
  filename: string
  size: number
}

/** 旧 AppBox 配置预览的一项：字段是 InstallView 的子集，外加 duplicate 标记。 */
export interface AppBoxPreviewItem {
  id?: string
  app_id?: string
  name?: string
  version?: string
  kind?: string
  install_path?: string
  entry?: string
  category?: string
  description?: string
  icon?: string
  source_id?: string
  source_url?: string
  digest?: string
  size_bytes?: number
  risk?: string
  active?: boolean
  created_at?: number
  duplicate?: boolean
  [key: string]: unknown
}

export interface AppBoxPreviewResult {
  found: boolean
  config_path: string
  items: AppBoxPreviewItem[]
  skipped: Array<string | Record<string, unknown>>
}

export interface AppBoxImportResult {
  imported: string[]
  duplicates: string[]
  skipped: Array<string | Record<string, unknown>>
}

export interface OpenAppResult {
  opened: boolean
  method: 'process' | 'file' | 'url' | 'folder' | string
  path: string
}

export type OpenAppTarget = 'app' | 'install_dir' | 'package_dir'

export interface CopyPackageResult {
  copied: boolean
  path: string
  filename: string
  size_bytes: number
  kind: 'zip' | 'file' | string
}

export interface AppPatch {
  name?: string
  category?: string
  description?: string
  icon?: string
}

export function listApps(params: { q?: string; category?: string; sort?: AppSort } = {}): Promise<AppListResult> {
  const query = new URLSearchParams()
  if (params.q) query.set('q', params.q)
  if (params.category) query.set('category', params.category)
  if (params.sort) query.set('sort', params.sort)
  const suffix = query.toString() ? `?${query.toString()}` : ''
  return request<AppListResult>(`/api/apps${suffix}`)
}

export const getApp = (appId: string) => request<AppView>(`/api/apps/${enc(appId)}`)

export const importApp = (body: ImportAppBody) =>
  request<ImportAppResult>('/api/apps/import', { method: 'POST', body })

/**
 * 浏览器上传：multipart `file` 写到后端暂存区，回宿主机路径。
 * 上传本身不登记应用，随后还要调用 `importApp({path, kind: 'copy'})`。
 */
export function uploadApp(file: File, filename?: string): Promise<UploadResult> {
  const form = new FormData()
  form.append('file', file, filename || file.name)
  return uploadForm<UploadResult>('/api/apps/upload', form)
}

export const previewImportAppBox = (body: { config_path?: string } = {}) =>
  request<AppBoxPreviewResult>('/api/apps/import-appbox/preview', { method: 'POST', body })

export const importAppBox = (body: { config_path?: string; confirm: true }) =>
  request<AppBoxImportResult>('/api/apps/import-appbox', { method: 'POST', body })

export const openApp = (appId: string, body: { install_id?: string; target?: OpenAppTarget } = {}) =>
  request<OpenAppResult>(`/api/apps/${enc(appId)}/open`, { method: 'POST', body })

export const copyPackage = (appId: string, body: { install_id?: string; dest_dir: string }) =>
  request<CopyPackageResult>(`/api/apps/${enc(appId)}/copy-package`, { method: 'POST', body })

export const activateVersion = (appId: string, installId: string) =>
  request<AppView>(`/api/apps/${enc(appId)}/versions/${enc(installId)}/activate`, { method: 'POST' })

export const patchApp = (appId: string, patch: AppPatch) =>
  request<AppView>(`/api/apps/${enc(appId)}`, { method: 'PATCH', body: patch })
