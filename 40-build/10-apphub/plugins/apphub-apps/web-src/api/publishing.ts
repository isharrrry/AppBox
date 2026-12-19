import { request } from '@apphub/sdk'

/** 发布、资源服务与推送（§4）端点。 */

export interface PublishingSettings {
  enabled: boolean
  bind_host: string
  bind_port: number
  allow_upload: boolean
  public_url?: string
}

export interface PublishingServer {
  running: boolean
  host: string
  port: number
  error: string
}

export interface PublishedView {
  id: string
  install_id: string
  name: string
  version: string
  category: string
  description: string
  entry: string
  digest: string
  size_bytes: number
  filename: string
  visible: boolean
  created_at: number
  deleted_at: number | null
}

export interface ShareView {
  id: string
  label: string
  permission: string
  scopes: string[]
  token_prefix: string
  created_at: number
  expires_at: number | null
  revoked_at: number | null
}

export interface PublishingView {
  settings: PublishingSettings
  server: PublishingServer
  items: PublishedView[]
  shares: ShareView[]
}

export interface PushResult {
  digest?: string
  source_id?: string
  [key: string]: unknown
}

export const getPublishing = () => request<PublishingView>('/api/publishing')

export const updatePublishingSettings = (patch: Partial<PublishingSettings>) =>
  request<PublishingView>('/api/publishing/settings', { method: 'PUT', body: patch })

export const pushInstall = (body: { install_id: string; source_id: string }) =>
  request<PushResult>('/api/publishing/push', { method: 'POST', body })

export interface CreatePublishedItemBody {
  install_id: string
  name?: string
  version?: string
  visible?: boolean
}

export const createPublishedItem = (body: CreatePublishedItemBody) =>
  request<PublishedView>('/api/publishing/items', { method: 'POST', body })

export const deletePublishedItem = (id: string) =>
  request<PublishedView>(`/api/publishing/items/${encodeURIComponent(id)}`, { method: 'DELETE' })

export interface CreateShareBody {
  label?: string
  permission?: 'read' | 'write'
  scopes?: string[]
  expires_in_s?: number
  public_url?: string
}

export interface ShareCreated {
  share: ShareView
  config_text: string
  token: string
}

export const createShare = (body: CreateShareBody) =>
  request<ShareCreated>('/api/publishing/shares', { method: 'POST', body })

export const revokeShare = (id: string) =>
  request<ShareView>(`/api/publishing/shares/${encodeURIComponent(id)}`, { method: 'DELETE' })
