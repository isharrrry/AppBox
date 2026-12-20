import { request } from '@apphub/sdk'
import { callApi, type ApiRequester } from './request'

/** 钉盘授权与钉盘仓库源（`/api/repositories/dingtalk/*`）端点。 */

const enc = encodeURIComponent

export interface DingTalkSettings {
  dws_path: string
  dws_available: boolean
  dws_resolved_path: string
  dws_error: string
}

export interface DingTalkAccount {
  id: string
  display_name: string
  corp_id: string
  corp_name: string
  user_id: string
  user_name: string
  client_id?: string
  status: 'active' | 'expired' | 'error' | string
  last_error: string
  last_checked_at?: number | null
  created_at: number
  updated_at: number
  source_count: number
}

export interface DingTalkAccountsResult {
  settings: DingTalkSettings
  accounts: DingTalkAccount[]
}

export interface DingTalkLoginSession {
  session_id: string
  status: 'starting' | 'pending' | 'success' | 'failed' | 'canceled' | string
  auth_url: string
  error: string
  account_id: string
  account?: DingTalkAccount
}

export interface DingTalkSpace {
  space_id: string
  space_name: string
  space_type: 'mySpace' | 'orgSpace' | string
  root_folder_id: string
  readable: boolean
  error: string
  source_count?: number
  root_source_id?: string
}

export interface DingTalkSpacesResult {
  account_id: string
  spaces: DingTalkSpace[]
  warnings: string[]
}

export interface DingTalkFolder {
  folder_id: string
  name: string
}

export interface DingTalkFoldersResult {
  account_id: string
  folder_id: string
  folders: DingTalkFolder[]
  truncated: boolean
}

export interface DingTalkAddSourceItem {
  space_id: string
  folder_id?: string
  folder_path?: string
  folder_name?: string
  name?: string
  scan_depth?: number
}

export interface DingTalkAddSourcesResult {
  added: Array<Record<string, unknown>>
  duplicates: string[]
  settings: {
    unlocked: boolean
    sources: Array<Record<string, unknown>>
    [key: string]: unknown
  }
}

export const getDingTalkAccounts = () =>
  request<DingTalkAccountsResult>('/api/repositories/dingtalk/accounts')

export const updateDingTalkSettings = (
  body: { dws_path?: string },
  requester: ApiRequester = request,
) =>
  callApi<DingTalkAccountsResult>(
    requester,
    '/api/repositories/dingtalk/settings',
    { method: 'PUT', body },
  )

export const startDingTalkLogin = (accountId?: string) =>
  request<DingTalkLoginSession>('/api/repositories/dingtalk/accounts/login', {
    method: 'POST',
    body: accountId ? { account_id: accountId } : {},
  })

export const getDingTalkLogin = (sessionId: string) =>
  request<DingTalkLoginSession>(
    `/api/repositories/dingtalk/accounts/login/${enc(sessionId)}`,
  )

export const cancelDingTalkLogin = (sessionId: string) =>
  request<DingTalkLoginSession>(
    `/api/repositories/dingtalk/accounts/login/${enc(sessionId)}/cancel`,
    { method: 'POST' },
  )

export const getDingTalkSpaces = (accountId: string) =>
  request<DingTalkSpacesResult>(
    `/api/repositories/dingtalk/accounts/${enc(accountId)}/spaces`,
  )

export const getDingTalkFolders = (accountId: string, folderId: string) =>
  request<DingTalkFoldersResult>(
    `/api/repositories/dingtalk/accounts/${enc(accountId)}/folders?folder_id=${enc(folderId)}`,
  )

export const addDingTalkSources = (
  accountId: string,
  items: DingTalkAddSourceItem[],
  requester: ApiRequester = request,
) =>
  callApi<DingTalkAddSourcesResult>(
    requester,
    `/api/repositories/dingtalk/accounts/${enc(accountId)}/spaces/add`,
    { method: 'POST', body: { items } },
  )

export const deleteDingTalkAccount = (
  accountId: string,
  requester: ApiRequester = request,
) =>
  callApi<{ deleted: boolean; id: string }>(
    requester,
    `/api/repositories/dingtalk/accounts/${enc(accountId)}`,
    { method: 'DELETE' },
  )
