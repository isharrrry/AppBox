import { request } from '@apphub/sdk'
import type { PluginDeployResult } from '../lib/plugin-deploy'

/** 传输与下载（§3）端点。 */

const enc = encodeURIComponent

export interface TransferView {
  id: string
  source_id: string
  app_key: string
  version: string
  name: string
  kind: string
  state: string
  total_bytes: number
  received_bytes: number
  speed_bps: number
  error: string
  cleanup_pending?: boolean
  install_id: string
  digest_expected: string
  digest_actual: string
  /** P7：本次安装对应的包内插件部署结果；普通应用没有该字段。 */
  plugin_deploy?: PluginDeployResult | null
  created_at: number
  updated_at: number
}

export interface StartDownloadBody {
  source_id: string
  app_key: string
  version: string
  name?: string
  url?: string
  init_file?: string
  item_type?: number | string
  digest?: string
  size_bytes?: number
  /** 下载确认弹窗的「下载后部署并启用包内 apphub 插件」勾选值。 */
  deploy_plugins?: boolean
}

export const listTransfers = () => request<{ tasks: TransferView[] }>('/api/transfers')

export const clearTransferHistory = (ids: string[]) =>
  request<{ removed: number }>('/api/transfers/clear', { method: 'POST', body: { ids } })

export const startDownload = (body: StartDownloadBody) =>
  request<TransferView>('/api/transfers/download', { method: 'POST', body })

export const pauseTransfer = (id: string) =>
  request<TransferView>(`/api/transfers/${enc(id)}/pause`, { method: 'POST' })

export const resumeTransfer = (id: string) =>
  request<TransferView>(`/api/transfers/${enc(id)}/resume`, { method: 'POST' })

export const cancelTransfer = (id: string) =>
  request<TransferView>(`/api/transfers/${enc(id)}/cancel`, { method: 'POST' })

export const cleanupTransfer = (id: string) =>
  request<TransferView | Record<string, unknown>>(`/api/transfers/${enc(id)}/cleanup`, { method: 'POST' })
