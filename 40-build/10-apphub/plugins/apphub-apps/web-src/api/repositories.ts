import { request } from '@apphub/sdk'
import { callApi, type ApiRequester } from './request'

/**
 * 仓库与配置（§2）端点。
 *
 * 令牌是写-only：GET 只回掩码（不同字段名都由后端定，这里做兼容读取），
 * PUT 时省略令牌字段 = 不改；回传空串可能被当作清空，所以前端永远只在用户输入时带上。
 */

const enc = encodeURIComponent

export interface RepositorySource {
  id?: string
  name: string
  url: string
  protocol: 'appbox' | 'native' | string
  enabled: boolean
  is_public?: boolean
  /** 写-only：仅提交时用。 */
  token?: string
  write_token?: string
  /** 只读掩码（兼容后端可能的几种命名）。 */
  token_mask?: string
  read_token_mask?: string
  token_hint?: string
  write_token_mask?: string
  write_token_hint?: string
  has_token?: boolean
  has_write_token?: boolean
  /** 钉盘源：绑定的钉钉授权与空间/目录。 */
  auth_id?: string
  space_id?: string
  space_type?: string
  space_name?: string
  root_folder_id?: string
  folder_id?: string
  folder_path?: string
  scan_depth?: number
  /** 设置接口顺带回的源连接状态（用于保存/刷新后展示）。 */
  last_ok_at?: number | null
  last_error?: string
  stale?: boolean
  entry_count?: number
}

export interface ResourceServerSettings {
  enabled: boolean
  bind_host: string
  bind_port: number
  allow_upload: boolean
}

export interface RepositorySettings {
  unlocked: boolean
  sources: RepositorySource[]
  resource_server: ResourceServerSettings
  has_token: boolean
  token_mask?: string
}

export interface RepositorySettingsUpdate {
  sources: Array<{
    id?: string
    name: string
    url: string
    protocol?: string
    token?: string
    write_token?: string
    enabled?: boolean
    is_public?: boolean
    auth_id?: string
    space_id?: string
    space_type?: string
    space_name?: string
    root_folder_id?: string
    folder_id?: string
    folder_path?: string
    scan_depth?: number
  }>
  token?: string
}

export interface RepositorySourceStatus {
  id: string
  name: string
  protocol: string
  enabled: boolean
  /** 后端在目录摘要里补齐时为 true；公开源只读，不参与推送。 */
  is_public?: boolean
  last_ok_at: number | null
  last_error: string
  stale: boolean
  entry_count: number
  auth_id?: string
  space_id?: string
  space_type?: string
  space_name?: string
  folder_id?: string
  folder_path?: string
  scan_depth?: number
}

export interface CatalogItem {
  has_icon?: boolean
  app_id?: string
  published_at?: string | number | null
  updated_at?: string | number | null
  catalog_updated_at?: number
  source_id: string
  source_name: string
  app_key: string
  version: string
  name: string
  category: string
  description: string
  init_file: string
  item_type: number
  size_text: string
  digest: string
  installed: boolean
  install_id: string
  transfer_id: string
  /** 人工登记的同源 ZIP 直链条目；远端同步条目没有该标记。 */
  manual?: boolean
  /** P7：AppBox 目录标记了 `AppHubPlugin: true` 时提前显示「含插件」徽标（非识别前提）。 */
  plugin_hint?: boolean
  /** 钉盘源内的相对路径（目录/文件名）；HTTP 源为空。 */
  rel_path?: string
  /** 来源协议：appbox / native / dingtalk。 */
  protocol?: string
  /** 钉盘条目的完整定位信息（非钉盘源为空串）。 */
  space_name?: string
  folder_path?: string
  zip_name?: string
  full_path?: string
  yml_name?: string
  source_kind?: 'filename' | 'appitem' | string
}

export interface CatalogResult {
  unlocked: boolean
  sources: RepositorySourceStatus[]
  items: CatalogItem[]
  categories?: string[]
  total: number
  version_total?: number
}

export interface CatalogQuery {
  q?: string
  category?: string
  source_id?: string
  page?: number
  page_size?: number
  grouped?: boolean
  refresh?: boolean
}

export interface RefreshResult {
  refreshed: Array<{
    source_id: string
    ok: boolean
    count: number
    error: string
    warnings?: string[]
  }>
}

export interface ConfigPreview {
  added: Array<string | Record<string, unknown>>
  updated: Array<string | Record<string, unknown>>
  removed: Array<string | Record<string, unknown>>
  token_changes: Array<string | Record<string, unknown>>
  warnings: Array<string | Record<string, unknown>>
}

/**
 * 仓库刷新要覆盖钉盘递归扫描：dws 逐目录列文件较慢（示例空间 3 层扫描约 14 秒），
 * 不能沿用 8 秒的普通请求默认超时，否则前端会先报超时，而后端其实仍在正常返回。
 */
export const REPOSITORY_REFRESH_TIMEOUT_MS = 180_000

export const getRepositorySettings = () =>
  request<RepositorySettings>('/api/repositories/settings')

export const updateRepositorySettings = (
  body: RepositorySettingsUpdate,
  requester: ApiRequester = request,
) =>
  callApi<RepositorySettings>(
    requester,
    '/api/repositories/settings',
    { method: 'PUT', body },
  )

export function listRepositories(query: CatalogQuery = {}): Promise<CatalogResult> {
  const params = new URLSearchParams()
  if (query.q) params.set('q', query.q)
  if (query.category) params.set('category', query.category)
  if (query.source_id) params.set('source_id', query.source_id)
  if (query.page) params.set('page', String(query.page))
  if (query.page_size) params.set('page_size', String(query.page_size))
  if (query.grouped) params.set('grouped', '1')
  if (query.refresh) params.set('refresh', '1')
  const suffix = params.toString() ? `?${params.toString()}` : ''
  return request<CatalogResult>(`/api/repositories${suffix}`)
}

export const addRepositoryItem = (body: {
  source_id: string
  app_key: string
  name: string
  version: string
  download_url: string
  category?: string
  description?: string
  init_file?: string
  digest?: string
  size_text?: string
}) => request<{ source_id: string; app_key: string; version: string; name: string }>(
  '/api/repositories/items', { method: 'POST', body },
)

/**
 * 移除人工登记的直链条目。
 *
 * 后端按 source_id + app_key + version 定位，只允许删除 manual 条目，
 * 不能覆盖或删除远端目录同步下来的同名条目。
 */
export const removeRepositoryItem = (body: {
  source_id: string
  app_key: string
  version: string
}) => request<{ source_id: string; app_key: string; version: string; removed: boolean }>(
  '/api/repositories/items/remove', { method: 'POST', body },
)

export const refreshRepositories = (sourceId?: string) =>
  request<RefreshResult>('/api/repositories/refresh', {
    method: 'POST',
    body: sourceId ? { source_id: sourceId } : {},
    timeoutMs: REPOSITORY_REFRESH_TIMEOUT_MS,
  })

export const exportRepoConfig = (includeSecrets = false) =>
  request<{ text: string }>('/api/repositories/config/export', {
    method: 'POST',
    body: { include_secrets: includeSecrets },
  })

export const previewRepoConfig = (text: string) =>
  request<ConfigPreview>('/api/repositories/config/preview', { method: 'POST', body: { text } })

export const importRepoConfig = (
  text: string,
  requester: ApiRequester = request,
) =>
  callApi<RepositorySettings>(
    requester,
    '/api/repositories/config/import',
    {
      method: 'POST',
      body: { text, confirm: true },
    },
  )

export const restoreRepoConfig = (requester: ApiRequester = request) =>
  callApi<RepositorySettings>(
    requester,
    '/api/repositories/config/restore',
    { method: 'POST' },
  )

/** 读令牌掩码：兼容后端可能给的几种字段名，缺了就当没有。 */
export function readTokenMask(source: RepositorySource): string {
  return source.read_token_mask || source.token_mask || source.token_hint || ''
}

export function writeTokenMask(source: RepositorySource): string {
  return source.write_token_mask || source.write_token_hint || ''
}
