<script setup lang="ts">
import { computed, inject, nextTick, onActivated, onBeforeUnmount, onDeactivated, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Card,
  Icon,
  PageHead,
  StatusPill,
  PLUGIN_CTX_KEY,
  describeError,
  emitPluginEvent,
  request,
  type PluginCtx,
} from '@apphub/sdk'
import type { ConfigPreview, RepositorySettings } from './api/repositories'
import type { ApiRequester } from './api/request'
import {
  exportRepoConfig,
  getRepositorySettings,
  importRepoConfig,
  previewRepoConfig,
  readTokenMask,
  refreshRepositories,
  restoreRepoConfig,
  updateRepositorySettings,
  writeTokenMask,
} from './api/repositories'
import type { PublishingView, ShareCreated } from './api/publishing'
import {
  createPublishedItem,
  createShare,
  deletePublishedItem,
  getPublishing,
  pushInstall,
  revokeShare,
  updatePublishingSettings,
} from './api/publishing'
import { listApps, type AppView } from './api/apps'
import type {
  DingTalkAccount,
  DingTalkAddSourceItem,
  DingTalkFolder,
  DingTalkLoginSession,
  DingTalkSettings,
  DingTalkSpace,
} from './api/dingtalk'
import {
  addDingTalkSources,
  cancelDingTalkLogin,
  deleteDingTalkAccount,
  dingTalkSpaceTypeLabel,
  getDingTalkAccounts,
  getDingTalkFolders,
  getDingTalkLogin,
  getDingTalkSpaces,
  isWikiSpaceType,
  startDingTalkLogin,
  updateDingTalkSettings,
} from './api/dingtalk'

/**
 * 「应用和仓库」设置 Tab（§6.2 中 P6 的全部设置行）。
 *
 * 这是插件自带的二级子 Tab 容器（不是壳的顶层 Tab），把原先散在旧 Settings.vue 的
 * 四块设置与新增的「插件包处理」偏好收在一起：
 * 1. 资源源：GET/PUT `/api/repositories/settings`（沿用旧业务 API，不走 /settings）；
 * 2. 资源服务：GET `/api/publishing` + PUT `/api/publishing/settings`（监听/上传/对外地址）；
 * 3. 发布与分享：发布快照 / 推送安装 / 已发布快照下架 / 分享凭证签发、复制与撤销；
 * 4. 配置备份：仓库配置导出、预览、导入、恢复四端点；
 * 5. 插件包处理：GET/PUT `/api/plugins/apphub-apps/settings` 的纯偏好（自动部署/自动启用）。
 *
 * 说明：仓库源、发布、分享这几块不经过插件通用 `/settings` 通道（§4.7 第 3 条），
 * 所以这里直接调原有业务端点；只有第 5 块是 `SettingsHub` 的纯偏好。
 */

const PLUGIN_ID = 'apphub-apps'
const MIN_PORT = 1
const MAX_PORT = 65535

/** 有插件上下文时用 ctx.events.emit；无 provider 的单测里落到 SDK 的内存事件总线。 */
const pluginCtx = inject(PLUGIN_CTX_KEY, null) as PluginCtx | null

/**
 * 真实壳里优先走 `ctx.api.request`：非 GET 成功后会通知壳重拉 `/api/plugins`，
 * 让 `repo.unlocked` 变化后顶部「仓库」导航无需手动刷新页面即可出现/隐藏。
 * 单测的 ctx 只注入 events 时返回 undefined，继续沿用 SDK 的裸 `request`。
 */
const maybeCtx = pluginCtx as Partial<PluginCtx> | null
const ctxRequest: ApiRequester | undefined =
  typeof maybeCtx?.api?.request === 'function'
    ? (maybeCtx!.api!.request as ApiRequester)
    : undefined

function emitSettingsChanged(): void {
  if (pluginCtx) pluginCtx.events.emit('apps:settings-changed')
  else emitPluginEvent('apps:settings-changed')
}

/* ------------------------------------------------------------ 二级子 Tab */

type SubTab = 'sources' | 'dingtalk' | 'service' | 'publishing' | 'backup' | 'packages'

const activeTab = ref<SubTab>('sources')
const subTabs: Array<{ id: SubTab; label: string; icon: string }> = [
  { id: 'sources', label: '资源源', icon: 'download' },
  { id: 'dingtalk', label: '钉钉授权', icon: 'users' },
  { id: 'service', label: '资源服务', icon: 'upload' },
  { id: 'publishing', label: '发布与分享', icon: 'list' },
  { id: 'backup', label: '配置备份', icon: 'layers' },
  { id: 'packages', label: '插件包处理', icon: 'chip' },
]

function selectTab(tab: SubTab): void {
  activeTab.value = tab
  if (tab === 'dingtalk' && !dtLoaded.value && !dtLoading.value) {
    void loadDingTalk()
  }
  if (tab === 'publishing' && !publishingApps.value.length && !appsLoading.value) {
    void loadAppsForPublishing()
  }
}

/* ------------------------------------------------------------ 资源源（多源 + 令牌） */

interface RepoSourceForm {
  id?: string
  name: string
  url: string
  protocol: string
  enabled: boolean
  is_public?: boolean
  token: string
  write_token: string
  token_mask: string
  write_token_mask: string
  auth_id?: string
  space_id?: string
  space_type?: string
  space_name?: string
  root_folder_id?: string
  folder_id?: string
  folder_path?: string
  scan_depth?: number
  last_error?: string
  entry_count?: number
  last_ok_at?: number | null
  stale?: boolean
}

const repoSettings = ref<RepositorySettings | null>(null)
const repoSources = ref<RepoSourceForm[]>([])
const repoToken = ref('')
const repoDefaultMask = ref('')
const repoLoading = ref(false)
const repoSaving = ref(false)
const repoError = ref('')
/** 保存成功后展示的「刷新目录」入口与结果反馈。 */
const repoSaved = ref(false)
const repoRefreshing = ref(false)
const repoRefreshFeedback = ref('')
/** v-for 里的 URL 输入框引用：点顶部「添加仓库」时定位并聚焦新行。 */
const repoUrlInputs = ref<HTMLInputElement[]>([])

function applyRepoSettings(next: RepositorySettings): void {
  repoSettings.value = next
  repoDefaultMask.value = next.token_mask || ''
  // 令牌是写-only 的：后端只回掩码，输入框永远从空开始（留空 = 不改）。
  repoToken.value = ''
  repoSources.value = (next.sources ?? []).map((source) => ({
    id: source.id,
    name: source.name || '',
    url: source.url || '',
    protocol: source.protocol || 'appbox',
    enabled: source.enabled !== false,
    is_public: source.is_public,
    token: '',
    write_token: '',
    token_mask: readTokenMask(source),
    write_token_mask: writeTokenMask(source),
    auth_id: source.auth_id || '',
    space_id: source.space_id || '',
    space_type: source.space_type || '',
    space_name: source.space_name || '',
    root_folder_id: source.root_folder_id || '',
    folder_id: source.folder_id || '',
    folder_path: source.folder_path || '',
    scan_depth: source.scan_depth ?? 3,
    last_error: source.last_error || '',
    entry_count: source.entry_count ?? undefined,
    last_ok_at: source.last_ok_at ?? null,
    stale: source.stale,
  }))
  if (repoSources.value.some((row) => row.protocol === 'dingtalk') && !dtLoaded.value && !dtLoading.value) {
    void loadDingTalk(true)
  }
}

async function loadRepo(): Promise<void> {
  repoLoading.value = true
  try {
    applyRepoSettings(await getRepositorySettings())
    repoError.value = ''
  } catch (error) {
    repoError.value = describeError(error)
  } finally {
    repoLoading.value = false
  }
}

/**
 * 保存 / 导入 / 恢复之后重新读一次解锁态。
 *
 * 旧版这里调 store 的 `refreshRepositoryUnlocked()` 同步外壳侧状态；插件化后
 * 导航可见性由壳按 `repo.unlocked` capability 重算（非 GET 请求后 300ms 防抖刷新），
 * 本组件只需把新的 `unlocked` 回填到自己的状态，供「刷新目录」按钮的禁用态使用。
 */
async function refreshUnlocked(): Promise<void> {
  try {
    const latest = await getRepositorySettings()
    if (repoSettings.value) {
      repoSettings.value = {
        ...repoSettings.value,
        unlocked: Boolean(latest.unlocked),
        has_token: latest.has_token ?? repoSettings.value.has_token,
        token_mask: latest.token_mask ?? repoSettings.value.token_mask,
      }
    } else {
      repoSettings.value = latest
    }
  } catch {
    // 读失败保持原状态，由操作本身的成功提示说明已落盘。
  }
}

function addRepoSource(): void {
  repoSources.value = [
    ...repoSources.value,
    {
      name: '',
      url: '',
      protocol: 'appbox',
      enabled: true,
      is_public: false,
      token: '',
      write_token: '',
      token_mask: '',
      write_token_mask: '',
      scan_depth: 3,
      last_error: '',
      entry_count: undefined,
      last_ok_at: null,
    },
  ]
}

function removeRepoSource(index: number): void {
  repoSources.value = repoSources.value.filter((_, current) => current !== index)
}

/** 读取「从仓库页点添加仓库跳过来」的一次性意图，并清掉查询串避免刷新后重复加行。 */
function consumeAddRepoIntent(): boolean {
  if (typeof window === 'undefined') return false
  const hash = window.location.hash || ''
  if (!/[?&]addRepo=1(?:&|$)/.test(hash)) return false
  try {
    const [path, query = ''] = hash.split('?')
    // 只摘掉 addRepo，保留 tab 等其它查询参数（`#/settings?tab=apphub-apps&addRepo=1`）。
    const kept = query.split('&').filter((part) => part && !part.startsWith('addRepo='))
    const nextHash = kept.length ? `${path}?${kept.join('&')}` : path
    window.history.replaceState(window.history.state, '', nextHash || '#/settings')
  } catch {
    // 地址栏改写失败不影响本次加行
  }
  return true
}

/** 名称留空时给一个可读默认值：取地址的主机/端口部分，取不到再用序号。 */
function defaultRepoSourceName(row: RepoSourceForm, index: number): string {
  const raw = row.url.trim()
  const host = raw
    .replace(/^[a-z][a-z0-9+.-]*:\/\//i, '')
    .replace(/[/?#].*$/, '')
  return host || `资源源 ${index + 1}`
}

/** 顶部「添加仓库」：优先定位已有的空白行，否则新增一行并滚动聚焦 URL 输入框。 */
function setRepoUrlInput(element: Element | null, index: number): void {
  if (element instanceof HTMLInputElement) repoUrlInputs.value[index] = element
}

function quickAddRepoSource(): void {
  // 本组件的默认子 Tab 就是「资源源」，这里不需要再切 Tab；只处理读取中/已有空行两种情况。
  activeTab.value = 'sources'
  if (repoLoading.value && !repoSettings.value) {
    ElMessage.info('正在读取仓库设置，请稍候')
    return
  }
  const existingBlank = repoSources.value.findIndex(
    (row) => !row.id && !row.name.trim() && !row.url.trim(),
  )
  if (existingBlank < 0) addRepoSource()
  const targetIndex = existingBlank >= 0 ? existingBlank : repoSources.value.length - 1
  void nextTick(() => {
    const input = repoUrlInputs.value[targetIndex]
    const row = input?.closest('.repo-source-row')
    if (row && typeof (row as HTMLElement).scrollIntoView === 'function') {
      ;(row as HTMLElement).scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
    input?.focus()
  })
}

function repoSourceStatusText(row: RepoSourceForm): string {
  if (row.last_error) return `连接失败：${row.last_error}`
  if (row.last_ok_at || (row.entry_count ?? 0) > 0) {
    return `连接成功：${row.entry_count ?? 0} 条`
  }
  return ''
}

/** 保存后刷新目录：把成功/失败源数与成功源的条目数汇总给用户。 */
async function onRefreshRepoCatalog(): Promise<void> {
  if (!repoSettings.value?.unlocked) {
    ElMessage.warning('仓库尚未解锁：先保存启用的资源源与令牌，或勾选公开源匿名访问')
    return
  }
  if (repoRefreshing.value) return
  repoRefreshing.value = true
  repoRefreshFeedback.value = '正在刷新目录…'
  try {
    const result = await refreshRepositories()
    const list = result.refreshed ?? []
    const failed = list.filter((item) => !item.ok)
    const succeeded = list.filter((item) => item.ok)
    const totalCount = succeeded.reduce((sum, item) => sum + (Number(item.count) || 0), 0)
    const nameById = new Map(
      repoSources.value
        .filter((row) => Boolean(row.id))
        .map((row) => [row.id as string, row.name.trim() || (row.id as string)]),
    )
    const failures = failed.map(
      (item) => `${nameById.get(item.source_id) || item.source_id}：${item.error || '连接失败'}`,
    )
    const warnings = list.flatMap((item) =>
      Array.isArray(item.warnings) ? item.warnings.map((text) => String(text)) : [],
    )
    for (const item of list) {
      const row = repoSources.value.find((candidate) => candidate.id === item.source_id)
      if (!row) continue
      row.last_error = item.ok ? '' : item.error || '连接失败'
      row.entry_count = Number(item.count) || 0
      if (item.ok) row.last_ok_at = Date.now() / 1000
    }
    let summary = failures.length
      ? `目录刷新：成功 ${succeeded.length} 个源（共 ${totalCount} 条），失败 ${failed.length} 个源（${failures.join('；')}）`
      : `目录刷新：成功 ${succeeded.length} 个源，共 ${totalCount} 条`
    if (warnings.length) {
      const preview = warnings.slice(0, 2).join('；')
      summary += `；提示：${preview}${warnings.length > 2 ? ` 等 ${warnings.length} 条` : ''}`
    }
    repoRefreshFeedback.value = summary
    if (failures.length) ElMessage.warning(summary)
    else ElMessage.success(summary)
  } catch (error) {
    const message = `目录刷新失败：${describeError(error)}`
    repoRefreshFeedback.value = message
    ElMessage.error(message)
  } finally {
    repoRefreshing.value = false
  }
}

async function onSaveRepo(): Promise<void> {
  if (repoSaving.value) return
  const rows = repoSources.value
  for (let index = 0; index < rows.length; index += 1) {
    if (rows[index].protocol !== 'dingtalk' && !rows[index].url.trim()) {
      ElMessage.warning(`第 ${index + 1} 个资源源缺少 URL`)
      return
    }
  }
  // 私有源（未勾选匿名）仍要能解锁：本机没有任何默认令牌/源令牌时先拦下，避免保存完仓库还是锁着的。
  const hasDefaultToken = Boolean(repoToken.value || repoSettings.value?.has_token)
  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index]
    if (
      row.enabled &&
      row.protocol !== 'dingtalk' &&
      !row.is_public &&
      !row.token &&
      !row.token_mask &&
      !hasDefaultToken
    ) {
      ElMessage.warning(`第 ${index + 1} 个资源源是私有源，请填写读令牌（或填写仓库默认令牌）`)
      return
    }
  }
  repoSaving.value = true
  let refreshAfterSave = false
  try {
    const payload = rows.map((row, index) => {
      const isPublic = Boolean(row.is_public)
      const isDingtalk = row.protocol === 'dingtalk'
      const item: {
        id?: string
        name: string
        url: string
        protocol: string
        token?: string
        write_token?: string
        enabled: boolean
        is_public?: boolean
        auth_id?: string
        space_id?: string
        space_type?: string
        space_name?: string
        root_folder_id?: string
        folder_id?: string
        folder_path?: string
        scan_depth?: number
      } = {
        name: row.name.trim() || (isDingtalk ? (row.space_name || '钉钉空间') : defaultRepoSourceName(row, index)),
        url: isDingtalk
          ? (row.url || `dingtalk://${row.space_id || row.root_folder_id || ''}/${row.folder_id || ''}`)
          : row.url.trim(),
        protocol: row.protocol,
        enabled: row.enabled,
        is_public: isDingtalk ? false : isPublic,
      }
      if (row.id) item.id = row.id
      if (isDingtalk) {
        item.auth_id = row.auth_id || ''
        item.space_id = row.space_id || ''
        item.space_type = row.space_type || ''
        item.space_name = row.space_name || ''
        item.root_folder_id = row.root_folder_id || ''
        item.folder_id = row.folder_id || ''
        item.folder_path = row.folder_path || ''
        item.scan_depth = Number(row.scan_depth) || 3
      } else if (!isPublic) {
        // 公开源按匿名访问：令牌输入禁用，也不把用户可能残留的令牌提交上去。
        if (row.token) item.token = row.token
        if (row.write_token) item.write_token = row.write_token
      }
      return item
    })
    const settingsBody = {
      sources: payload,
      ...(repoToken.value ? { token: repoToken.value } : {}),
    }
    const next = ctxRequest
      ? await updateRepositorySettings(settingsBody, ctxRequest)
      : await updateRepositorySettings(settingsBody)
    applyRepoSettings(next)
    await refreshUnlocked()
    emitSettingsChanged()
    ElMessage.success('已保存仓库设置')
    repoSaved.value = true
    repoRefreshFeedback.value = ''
    if (next.unlocked) {
      refreshAfterSave = true
    } else {
      repoRefreshFeedback.value = '仓库尚未解锁：请启用公开源匿名访问或填写令牌后再刷新目录'
    }
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    repoSaving.value = false
  }
  if (refreshAfterSave) {
    // 保存已完成，刷新目录另起一段：避免远端源慢时「保存中…」一直卡着。
    await onRefreshRepoCatalog()
  }
}

/* ------------------------------------------------------------ 钉钉授权（钉盘仓库源） */

const dtLoaded = ref(false)
const dtLoading = ref(false)
const dtError = ref('')
const dtSettings = ref<DingTalkSettings | null>(null)
const dtAccounts = ref<DingTalkAccount[]>([])
const dtDwsPath = ref('')
const dtSavingPath = ref(false)
const dtDeletingId = ref('')
const dtFeedback = ref('')

const dtLoginOpen = ref(false)
const dtLoginBusy = ref(false)
const dtLoginError = ref('')
const dtLoginSession = ref<DingTalkLoginSession | null>(null)
const dtLoginTarget = ref<DingTalkAccount | null>(null)
const dtCopyHint = ref('')
let dtLoginTimer: ReturnType<typeof setTimeout> | undefined
let dtCopyTimer: ReturnType<typeof setTimeout> | undefined

const dtSpaceOpen = ref(false)
const dtSpaceAccount = ref<DingTalkAccount | null>(null)
const dtSpacesLoading = ref(false)
const dtSpacesError = ref('')
const dtSpaces = ref<DingTalkSpace[]>([])
const dtSelectedSpaceIds = ref<Set<string>>(new Set())
const dtSelectedFolders = ref<Record<string, { folder_id: string; folder_path: string; name: string }>>({})
const dtScanDepth = ref(3)
const dtAddingSpaces = ref(false)

const dtBrowserSpaceId = ref('')
const dtBrowserStack = ref<Array<{ folder_id: string; name: string }>>([])
const dtBrowserFolders = ref<DingTalkFolder[]>([])
const dtBrowserLoading = ref(false)
const dtBrowserError = ref('')
const dtBrowserTruncated = ref(false)
let dtSpaceSeq = 0
let dtBrowserSeq = 0

function stopLoginPolling(): void {
  if (dtLoginTimer !== undefined) {
    clearTimeout(dtLoginTimer)
    dtLoginTimer = undefined
  }
}

async function loadDingTalk(quiet = false): Promise<void> {
  if (dtLoading.value) return
  dtLoading.value = true
  try {
    const res = await getDingTalkAccounts()
    dtSettings.value = res?.settings ?? null
    dtAccounts.value = Array.isArray(res?.accounts) ? res.accounts : []
    dtDwsPath.value = res?.settings?.dws_path ?? ''
    dtError.value = ''
    dtLoaded.value = true
  } catch (error) {
    dtError.value = describeError(error)
    if (!quiet) ElMessage.error(dtError.value)
  } finally {
    dtLoading.value = false
  }
}

function dingTalkAccountName(authId?: string): string {
  if (!authId) return '未绑定授权'
  const found = dtAccounts.value.find((item) => item.id === authId)
  return found ? found.display_name || found.corp_name || found.id : authId
}

function dingTalkStatusTone(account: DingTalkAccount): 'normal' | 'warn' | 'fault' {
  if (account.status === 'active') return 'normal'
  if (account.status === 'expired') return 'warn'
  return 'fault'
}

function dingTalkStatusText(account: DingTalkAccount): string {
  if (account.status === 'active') return '已授权'
  if (account.status === 'expired') return '需重新授权'
  return '授权异常'
}

async function onSaveDwsPath(): Promise<void> {
  if (dtSavingPath.value) return
  dtSavingPath.value = true
  try {
    const settingsBody = { dws_path: dtDwsPath.value.trim() }
    const res = ctxRequest
      ? await updateDingTalkSettings(settingsBody, ctxRequest)
      : await updateDingTalkSettings(settingsBody)
    dtSettings.value = res?.settings ?? null
    dtAccounts.value = Array.isArray(res?.accounts) ? res.accounts : dtAccounts.value
    dtDwsPath.value = res?.settings?.dws_path ?? ''
    dtLoaded.value = true
    dtError.value = ''
    ElMessage.success(res?.settings?.dws_available ? '已保存 dws 路径' : '已保存；仍未检测到可用的 dws')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    dtSavingPath.value = false
  }
}

function openLoginModal(account: DingTalkAccount | null = null): void {
  dtLoginTarget.value = account
  dtLoginSession.value = null
  dtLoginError.value = ''
  dtCopyHint.value = ''
  dtLoginOpen.value = true
  void beginLogin()
}

async function beginLogin(): Promise<void> {
  if (dtLoginBusy.value) return
  if (dtSettings.value && !dtSettings.value.dws_available) {
    dtLoginError.value = dtSettings.value.dws_error || '未检测到 dws，请先安装或填写 dws 路径'
    return
  }
  dtLoginBusy.value = true
  dtLoginError.value = ''
  try {
    const session = await startDingTalkLogin(dtLoginTarget.value?.id)
    if (!dtLoginOpen.value) {
      // 启动请求还没返回时用户已关闭弹窗：立即撤销后台登录会话，避免留下等待中的进程。
      if (session?.session_id) {
        try {
          await cancelDingTalkLogin(session.session_id)
        } catch {
          // 会话可能已结束，忽略。
        }
      }
      return
    }
    dtLoginSession.value = session
    if (session?.status === 'success') {
      await onLoginSuccess(session)
    } else if (session?.status === 'failed') {
      dtLoginError.value = session.error || '钉钉授权失败'
    } else {
      scheduleLoginPoll()
    }
  } catch (error) {
    dtLoginError.value = describeError(error)
  } finally {
    dtLoginBusy.value = false
  }
}

function scheduleLoginPoll(): void {
  stopLoginPolling()
  dtLoginTimer = setTimeout(() => {
    void pollLoginOnce()
  }, 1000)
}

async function pollLoginOnce(): Promise<void> {
  const current = dtLoginSession.value
  if (!current || !dtLoginOpen.value) return
  if (current.status !== 'starting' && current.status !== 'pending') return
  const sessionId = current.session_id
  stopLoginPolling()
  try {
    const next = await getDingTalkLogin(sessionId)
    // 迟到的响应不能把已关闭/已取消/已切换的会话重新写回界面。
    if (
      !dtLoginOpen.value ||
      dtLoginSession.value?.session_id !== sessionId ||
      dtLoginSession.value?.status === 'canceled'
    ) {
      return
    }
    dtLoginSession.value = next
    if (next.status === 'success') {
      await onLoginSuccess(next)
      return
    }
    if (next.status === 'failed') {
      dtLoginError.value = next.error || '钉钉授权失败'
      return
    }
    if (next.status === 'canceled') {
      dtLoginError.value = '已取消授权'
      return
    }
    scheduleLoginPoll()
  } catch (error) {
    dtLoginError.value = describeError(error)
  }
}

async function onLoginSuccess(session: DingTalkLoginSession): Promise<void> {
  stopLoginPolling()
  dtLoginError.value = ''
  const name = session.account?.display_name || session.account?.user_name || '钉钉账号'
  ElMessage.success(`钉钉授权成功：${name}`)
  await loadDingTalk(true)
  await loadRepo()
  emitSettingsChanged()
}

async function copyAuthUrl(): Promise<void> {
  const url = dtLoginSession.value?.auth_url
  if (!url) return
  try {
    if (!navigator.clipboard?.writeText) throw new Error('clipboard unavailable')
    await navigator.clipboard.writeText(url)
    dtCopyHint.value = '授权链接已复制'
  } catch {
    dtCopyHint.value = '复制失败，请手动选中链接复制'
  }
  if (dtCopyTimer !== undefined) clearTimeout(dtCopyTimer)
  dtCopyTimer = setTimeout(() => {
    dtCopyHint.value = ''
  }, 2500)
}

async function cancelLogin(): Promise<void> {
  stopLoginPolling()
  const session = dtLoginSession.value
  dtLoginOpen.value = false
  dtLoginSession.value = null
  dtLoginError.value = ''
  if (session && (session.status === 'starting' || session.status === 'pending')) {
    try {
      await cancelDingTalkLogin(session.session_id)
    } catch {
      // 会话可能刚好完成或已结束；关闭弹窗不受影响。
    }
  }
}

function closeLoginModal(): void {
  void cancelLogin()
}

async function onDeleteAccount(account: DingTalkAccount): Promise<void> {
  if (dtDeletingId.value) return
  try {
    await ElMessageBox.confirm(
      `删除钉钉授权「${account.display_name || account.user_name}」？只清除 apphub 保存的隔离授权，不影响系统钉钉登录；仍被仓库源引用时需先移除相关仓库源。`,
      '删除钉钉授权',
      { type: 'warning', confirmButtonText: '删除授权', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  dtDeletingId.value = account.id
  try {
    if (ctxRequest) await deleteDingTalkAccount(account.id, ctxRequest)
    else await deleteDingTalkAccount(account.id)
    ElMessage.success('已删除钉钉授权')
    dtFeedback.value = ''
    await loadDingTalk(true)
    await loadRepo()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    dtDeletingId.value = ''
  }
}

function resetSpacePicker(): void {
  dtSpaceSeq += 1
  dtBrowserSeq += 1
  dtSpaces.value = []
  dtSelectedSpaceIds.value = new Set()
  dtSelectedFolders.value = {}
  dtSpacesError.value = ''
  dtBrowserSpaceId.value = ''
  dtBrowserStack.value = []
  dtBrowserFolders.value = []
  dtBrowserError.value = ''
  dtBrowserTruncated.value = false
}

async function loadDingTalkSpaces(): Promise<void> {
  const account = dtSpaceAccount.value
  if (!account) return
  resetSpacePicker()
  const seq = ++dtSpaceSeq
  const accountId = account.id
  dtSpacesLoading.value = true
  dtSpacesError.value = ''
  try {
    const res = await getDingTalkSpaces(account.id)
    if (seq !== dtSpaceSeq || !dtSpaceOpen.value || dtSpaceAccount.value?.id !== accountId) return
    dtSpaces.value = Array.isArray(res?.spaces) ? res.spaces : []
  } catch (error) {
    if (seq !== dtSpaceSeq || !dtSpaceOpen.value || dtSpaceAccount.value?.id !== accountId) return
    dtSpacesError.value = describeError(error)
  } finally {
    if (seq === dtSpaceSeq) dtSpacesLoading.value = false
  }
}

async function openSpacePicker(account: DingTalkAccount): Promise<void> {
  dtSpaceAccount.value = account
  dtSelectedSpaceIds.value = new Set()
  dtSelectedFolders.value = {}
  dtSpaceOpen.value = true
  await loadDingTalkSpaces()
}

function closeSpacePicker(): void {
  dtSpaceOpen.value = false
  dtSpaceAccount.value = null
  dtSpacesLoading.value = false
  resetSpacePicker()
}

function ensureSpaceSelected(space: DingTalkSpace): void {
  if (dtSelectedSpaceIds.value.has(space.space_id)) return
  const next = new Set(dtSelectedSpaceIds.value)
  next.add(space.space_id)
  dtSelectedSpaceIds.value = next
}

function spaceCheckboxChecked(space: DingTalkSpace): boolean {
  if (dtSelectedSpaceIds.value.has(space.space_id)) return true
  return Boolean(space.root_source_id) && !dtSelectedFolders.value[space.space_id]
}

function spaceCheckboxDisabled(space: DingTalkSpace): boolean {
  if (!space.readable) return true
  return Boolean(space.root_source_id) && !dtSelectedFolders.value[space.space_id]
}

function toggleSpaceSelection(space: DingTalkSpace): void {
  if (!space.readable) return
  const next = new Set(dtSelectedSpaceIds.value)
  if (next.has(space.space_id)) {
    next.delete(space.space_id)
    const folders = { ...dtSelectedFolders.value }
    delete folders[space.space_id]
    dtSelectedFolders.value = folders
    if (dtBrowserSpaceId.value === space.space_id) dtBrowserSpaceId.value = ''
  } else {
    next.add(space.space_id)
  }
  dtSelectedSpaceIds.value = next
}

const dtSelectedCount = computed(
  () =>
    dtSpaces.value.filter(
      (space) =>
        space.readable &&
        dtSelectedSpaceIds.value.has(space.space_id) &&
        !(space.root_source_id && !dtSelectedFolders.value[space.space_id]),
    ).length,
)

const dtBrowserCurrentPath = computed(() => {
  const names = dtBrowserStack.value.slice(1).map((item) => item.name)
  return names.length ? names.join(' / ') : '空间根目录'
})

async function loadBrowserFolders(folderId: string): Promise<void> {
  const account = dtSpaceAccount.value
  const space = dtSpaces.value.find((item) => item.space_id === dtBrowserSpaceId.value)
  if (!account || !space) {
    dtBrowserFolders.value = []
    return
  }
  // 钉盘空间必须有根目录 ID；知识库根节点的 rootFolderId 可能为空，
  // 空 folder_id 表示「库根目录」，仍应请求后端列出根节点。
  if (!folderId && !isWikiSpaceType(space.space_type)) {
    dtBrowserFolders.value = []
    return
  }
  const seq = ++dtBrowserSeq
  const spaceId = space.space_id
  const accountId = account.id
  dtBrowserLoading.value = true
  dtBrowserError.value = ''
  dtBrowserTruncated.value = false
  try {
    const res = await getDingTalkFolders(account.id, folderId, {
      spaceId: space.space_id,
      spaceType: space.space_type,
    })
    if (seq !== dtBrowserSeq || dtBrowserSpaceId.value !== spaceId || dtSpaceAccount.value?.id !== accountId) return
    dtBrowserFolders.value = Array.isArray(res?.folders) ? res.folders : []
    dtBrowserTruncated.value = Boolean(res?.truncated)
  } catch (error) {
    if (seq !== dtBrowserSeq || dtBrowserSpaceId.value !== spaceId || dtSpaceAccount.value?.id !== accountId) return
    dtBrowserFolders.value = []
    dtBrowserError.value = describeError(error)
  } finally {
    if (seq === dtBrowserSeq) dtBrowserLoading.value = false
  }
}

async function openSpaceBrowser(space: DingTalkSpace): Promise<void> {
  if (!dtSpaceAccount.value || !space.readable) return
  if (dtBrowserSpaceId.value === space.space_id) {
    dtBrowserSeq += 1
    dtBrowserSpaceId.value = ''
    dtBrowserLoading.value = false
    return
  }
  dtBrowserSeq += 1
  if (!space.root_source_id) ensureSpaceSelected(space)
  dtBrowserSpaceId.value = space.space_id
  dtBrowserStack.value = [{ folder_id: space.root_folder_id, name: space.space_name }]
  dtBrowserFolders.value = []
  dtBrowserError.value = ''
  dtBrowserTruncated.value = false
  await loadBrowserFolders(space.root_folder_id)
}

async function browseInto(folder: DingTalkFolder): Promise<void> {
  dtBrowserStack.value = [...dtBrowserStack.value, { folder_id: folder.folder_id, name: folder.name }]
  await loadBrowserFolders(folder.folder_id)
}

async function browseTo(index: number): Promise<void> {
  if (index < 0 || index >= dtBrowserStack.value.length) return
  dtBrowserStack.value = dtBrowserStack.value.slice(0, index + 1)
  await loadBrowserFolders(dtBrowserStack.value[index].folder_id)
}

function pickFolder(space: DingTalkSpace, folder: DingTalkFolder): void {
  ensureSpaceSelected(space)
  const parentPath = dtBrowserStack.value.slice(1).map((item) => item.name)
  dtSelectedFolders.value = {
    ...dtSelectedFolders.value,
    [space.space_id]: {
      folder_id: folder.folder_id,
      folder_path: [...parentPath, folder.name].join('/'),
      name: folder.name,
    },
  }
  dtBrowserSpaceId.value = ''
}

function pickCurrentFolder(space: DingTalkSpace): void {
  ensureSpaceSelected(space)
  const stack = dtBrowserStack.value
  if (stack.length <= 1) {
    clearSelectedFolder(space.space_id)
    dtBrowserSpaceId.value = ''
    return
  }
  const last = stack[stack.length - 1]
  dtSelectedFolders.value = {
    ...dtSelectedFolders.value,
    [space.space_id]: {
      folder_id: last.folder_id,
      folder_path: stack.slice(1).map((item) => item.name).join('/'),
      name: last.name,
    },
  }
  dtBrowserSpaceId.value = ''
}

function clearSelectedFolder(spaceId: string): void {
  const folders = { ...dtSelectedFolders.value }
  delete folders[spaceId]
  dtSelectedFolders.value = folders
  const space = dtSpaces.value.find((item) => item.space_id === spaceId)
  if (space?.root_source_id) {
    const next = new Set(dtSelectedSpaceIds.value)
    next.delete(spaceId)
    dtSelectedSpaceIds.value = next
  }
}

async function confirmAddSpaces(): Promise<void> {
  const account = dtSpaceAccount.value
  if (!account || dtAddingSpaces.value) return
  const seq = dtSpaceSeq
  const accountId = account.id
  const items: DingTalkAddSourceItem[] = []
  for (const space of dtSpaces.value) {
    if (!space.readable) continue
    if (!dtSelectedSpaceIds.value.has(space.space_id)) continue
    if (space.root_source_id && !dtSelectedFolders.value[space.space_id]) continue
    const folder = dtSelectedFolders.value[space.space_id]
    items.push({
      space_id: space.space_id,
      ...(folder
        ? {
            folder_id: folder.folder_id,
            folder_path: folder.folder_path,
            folder_name: folder.name,
          }
        : {}),
      scan_depth: dtScanDepth.value,
    })
  }
  if (!items.length) {
    ElMessage.warning('请先勾选至少一个可访问的钉盘空间或子目录')
    return
  }
  dtAddingSpaces.value = true
  try {
    const res = ctxRequest
      ? await addDingTalkSources(account.id, items, ctxRequest)
      : await addDingTalkSources(account.id, items)
    const addedCount = res?.added?.length ?? 0
    const dupCount = res?.duplicates?.length ?? 0
    if (addedCount) {
      dtFeedback.value = `已加入 ${addedCount} 个钉盘仓库源${dupCount ? `（${dupCount} 个已存在）` : ''}，正在刷新目录…`
      ElMessage.success(`已加入 ${addedCount} 个钉盘仓库源`)
    } else if (dupCount) {
      dtFeedback.value = '所选空间或目录已经在仓库源列表中。'
      ElMessage.info('所选空间或目录已经在仓库源列表中')
    } else {
      ElMessage.warning('没有新增仓库源')
    }
    const stillSameModal =
      dtSpaceOpen.value && dtSpaceAccount.value?.id === accountId && dtSpaceSeq === seq
    if (stillSameModal) closeSpacePicker()
    await loadDingTalk(true)
    await loadRepo()
    if (addedCount) {
      void onRefreshRepoCatalog().then(() => {
        const suffix = repoRefreshFeedback.value ? `；${repoRefreshFeedback.value}` : ''
        dtFeedback.value = `已加入 ${addedCount} 个钉盘仓库源${dupCount ? `（${dupCount} 个已存在）` : ''}${suffix}`
      })
    }
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    dtAddingSpaces.value = false
  }
}

/* ------------------------------------------------------------ 资源服务（监听与上传设置） */

const pubView = ref<PublishingView | null>(null)
const pubLoading = ref(false)
const pubSaving = ref(false)
const pubError = ref('')
const pubForm = reactive<{
  enabled: boolean
  bind_host: string
  bind_port: number | ''
  allow_upload: boolean
  public_url: string
}>({
  enabled: false,
  bind_host: '127.0.0.1',
  bind_port: '',
  allow_upload: false,
  public_url: '',
})

function applyPublishing(next: PublishingView): void {
  pubView.value = next
  const settings = next.settings
  if (settings) {
    pubForm.enabled = Boolean(settings.enabled)
    pubForm.bind_host = settings.bind_host || '127.0.0.1'
    pubForm.bind_port = settings.bind_port ?? ''
    pubForm.allow_upload = Boolean(settings.allow_upload)
    pubForm.public_url = settings.public_url || ''
  }
}

async function loadPublishing(): Promise<void> {
  pubLoading.value = true
  try {
    applyPublishing(await getPublishing())
    pubError.value = ''
  } catch (error) {
    pubError.value = describeError(error)
  } finally {
    pubLoading.value = false
  }
}

async function onSavePublishing(): Promise<void> {
  if (pubSaving.value) return
  const host = pubForm.bind_host.trim()
  if (!host) {
    ElMessage.warning('资源服务监听地址不能为空')
    return
  }
  const port = Number(pubForm.bind_port)
  if (!Number.isInteger(port) || port < MIN_PORT || port > MAX_PORT) {
    ElMessage.warning(`资源服务端口必须在 ${MIN_PORT}~${MAX_PORT} 之间`)
    return
  }
  pubSaving.value = true
  try {
    const next = await updatePublishingSettings({
      enabled: pubForm.enabled,
      bind_host: host,
      bind_port: port,
      allow_upload: pubForm.allow_upload,
      public_url: pubForm.public_url.trim(),
    })
    applyPublishing(next)
    ElMessage.success('已保存资源服务设置')
    if (next.server?.error) ElMessage.warning(`资源服务：${next.server.error}`)
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    pubSaving.value = false
  }
}

/* ------------------------------------------------------------ 发布与分享 */

const publishingApps = ref<AppView[]>([])
const appsLoading = ref(false)
const publishInstallId = ref('')
const publishBusy = ref(false)
const pushSourceId = ref('')
const pushBusy = ref(false)
const shareLabel = ref('')
const sharePermission = ref<'read' | 'write'>('read')
const shareExpires = ref<number | ''>('')
const shareCreating = ref(false)
const createdShare = ref<ShareCreated | null>(null)
const shareCopied = ref(false)

const publishInstalls = computed(() => {
  const rows: Array<{ id: string; name: string; version: string }> = []
  for (const app of publishingApps.value) {
    for (const install of app.installs ?? []) {
      rows.push({
        id: install.id,
        name: app.name || install.name || install.id,
        version: install.version || '',
      })
    }
  }
  return rows
})

const pushSources = computed(() =>
  (repoSettings.value?.sources ?? [])
    .filter((item) => Boolean(item.id) && item.enabled !== false && !item.is_public)
    .map((item) => ({ id: item.id as string, name: item.name || (item.id as string) })),
)

watch(
  publishInstalls,
  (list) => {
    if (!list.length) {
      publishInstallId.value = ''
      return
    }
    if (!list.some((item) => item.id === publishInstallId.value)) {
      publishInstallId.value = list[0].id
    }
  },
  { immediate: true },
)

watch(
  pushSources,
  (list) => {
    if (!list.length) {
      pushSourceId.value = ''
      return
    }
    if (!list.some((item) => item.id === pushSourceId.value)) {
      pushSourceId.value = list[0].id
    }
  },
  { immediate: true },
)

async function loadAppsForPublishing(): Promise<void> {
  appsLoading.value = true
  try {
    const result = await listApps()
    publishingApps.value = result.apps ?? []
  } catch {
    // 发布与分享里的应用列表只是可选项；读不到时保留空列表，由用户去「应用」页处理。
    publishingApps.value = []
  } finally {
    appsLoading.value = false
  }
}

async function onCreatePublishedItem(): Promise<void> {
  if (publishBusy.value) return
  const install = publishInstalls.value.find((item) => item.id === publishInstallId.value)
  if (!install) {
    ElMessage.warning('请先选择要发布的安装版本')
    return
  }
  try {
    await ElMessageBox.confirm(
      `将「${install.name}」版本 ${install.version || install.id} 打包发布为资源服务快照？`,
      '发布到资源服务',
      { type: 'info', confirmButtonText: '发布', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  publishBusy.value = true
  try {
    const res = await createPublishedItem({
      install_id: install.id,
      name: install.name,
      version: install.version || undefined,
    })
    ElMessage.success(`已发布（摘要 ${String(res.digest || '').slice(0, 12)}…）`)
    await loadPublishing()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    publishBusy.value = false
  }
}

async function onPushInstall(): Promise<void> {
  if (pushBusy.value) return
  const install = publishInstalls.value.find((item) => item.id === publishInstallId.value)
  if (!install) {
    ElMessage.warning('请先选择要推送的安装版本')
    return
  }
  if (!pushSourceId.value) {
    ElMessage.warning('请选择推送目标源')
    return
  }
  pushBusy.value = true
  try {
    const res = await pushInstall({ install_id: install.id, source_id: pushSourceId.value })
    const digest = res.digest ? `（摘要 ${String(res.digest).slice(0, 12)}…）` : ''
    ElMessage.success(`已推送到目标源${digest}`)
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    pushBusy.value = false
  }
}

async function onCreateShare(): Promise<void> {
  if (shareCreating.value) return
  shareCreating.value = true
  try {
    const payload: {
      label: string
      permission: 'read' | 'write'
      expires_in_s?: number
      public_url?: string
    } = { label: shareLabel.value.trim(), permission: sharePermission.value }
    const secs = Number(shareExpires.value)
    if (shareExpires.value !== '' && Number.isFinite(secs) && secs > 0) payload.expires_in_s = secs
    if (pubForm.public_url.trim()) payload.public_url = pubForm.public_url.trim()
    createdShare.value = await createShare(payload)
    shareCopied.value = false
    shareLabel.value = ''
    shareExpires.value = ''
    ElMessage.success('已创建分享凭证；明文 token 只显示一次，请立即复制配置')
    await loadPublishing()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    shareCreating.value = false
  }
}

async function onCopyShareConfig(): Promise<void> {
  const text = createdShare.value?.config_text || ''
  if (!text) return
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      throw new Error('clipboard unavailable')
    }
    shareCopied.value = true
    ElMessage.success('已复制分享配置')
  } catch {
    ElMessage.warning('浏览器不允许直接写剪贴板：请手动选中下方文本框复制')
  }
}

async function onRevokeShare(id: string): Promise<void> {
  try {
    await revokeShare(id)
    ElMessage.success('已撤销分享')
    await loadPublishing()
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

async function onDeletePublished(id: string): Promise<void> {
  try {
    await deletePublishedItem(id)
    ElMessage.success('已下架发布项')
    await loadPublishing()
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

/* ------------------------------------------------------------ 配置备份（复制 / 粘贴替换） */

const includeSecrets = ref(false)
const exportedText = ref('')
const exporting = ref(false)
const exportNote = ref('')
const pasteText = ref('')
const previewedText = ref('')
const configPreview = ref<ConfigPreview | null>(null)
const configPreviewing = ref(false)
const configImporting = ref(false)
const configRestoring = ref(false)

function entryText(value: unknown): string {
  if (typeof value === 'string') return value
  if (!value || typeof value !== 'object') return String(value ?? '')
  const record = value as Record<string, unknown>
  const hit = record.name ?? record.url ?? record.id ?? record.reason ?? record.message
  return hit !== undefined ? String(hit) : JSON.stringify(record)
}

async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 落到下面的 textarea 兜底
  }
  try {
    if (typeof document === 'undefined') return false
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false
    document.body.removeChild(area)
    return ok
  } catch {
    return false
  }
}

async function onExportConfig(): Promise<void> {
  if (exporting.value) return
  exporting.value = true
  try {
    const res = await exportRepoConfig(includeSecrets.value)
    exportedText.value = res.text || ''
    const copied = await copyToClipboard(exportedText.value)
    exportNote.value = copied ? '已复制到剪贴板' : '剪贴板不可用，请手动复制下面的文本'
    if (copied) ElMessage.success('已复制配置到剪贴板')
    else ElMessage.warning('浏览器不允许写剪贴板，已生成配置文本，请手动复制')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    exporting.value = false
  }
}

async function onPreviewConfig(): Promise<void> {
  if (configPreviewing.value) return
  const text = pasteText.value.trim()
  if (!text) {
    ElMessage.warning('请先粘贴要替换的配置文本')
    return
  }
  configPreviewing.value = true
  try {
    configPreview.value = await previewRepoConfig(text)
    previewedText.value = text
    ElMessage.info('已生成配置差异预览，请核对后确认替换')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    configPreviewing.value = false
  }
}

async function onConfirmImport(): Promise<void> {
  if (configImporting.value) return
  const text = pasteText.value.trim()
  if (!text) {
    ElMessage.warning('请先粘贴要替换的配置文本')
    return
  }
  if (!configPreview.value || previewedText.value !== text) {
    ElMessage.warning('请先预览当前配置文本，确认后再替换')
    return
  }
  configImporting.value = true
  try {
    const next = ctxRequest
      ? await importRepoConfig(text, ctxRequest)
      : await importRepoConfig(text)
    applyRepoSettings(next)
    await refreshUnlocked()
    emitSettingsChanged()
    configPreview.value = null
    previewedText.value = ''
    pasteText.value = ''
    ElMessage.success('已替换仓库配置')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    configImporting.value = false
  }
}

async function onRestoreConfig(): Promise<void> {
  if (configRestoring.value) return
  try {
    await ElMessageBox.confirm('恢复上次导入前的仓库配置？当前配置会被替换。', '恢复上次配置', {
      type: 'warning',
      confirmButtonText: '恢复',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  configRestoring.value = true
  try {
    const next = ctxRequest
      ? await restoreRepoConfig(ctxRequest)
      : await restoreRepoConfig()
    applyRepoSettings(next)
    await refreshUnlocked()
    emitSettingsChanged()
    configPreview.value = null
    previewedText.value = ''
    ElMessage.success('已恢复上次配置')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    configRestoring.value = false
  }
}

/* ------------------------------------------------------------ 插件包处理偏好（SettingsHub） */

const pluginPrefLoading = ref(false)
const pluginPrefLoaded = ref(false)
const pluginPrefSaving = ref(false)
const pluginPrefError = ref('')
const autoDeployPlugins = ref(true)
const autoEnablePlugins = ref(true)
const pluginPrefFingerprint = ref<string | undefined>(undefined)

interface PluginSettingsSnapshot {
  values?: Record<string, unknown>
  secrets?: Record<string, boolean>
  fingerprint?: string
  [key: string]: unknown
}

/** 两个布尔偏好缺省都按 true：老后端没有 schema 默认值时由前端兜住「默认勾选」。 */
function applyPluginPrefs(snapshot: PluginSettingsSnapshot | null | undefined): void {
  const values = snapshot?.values && typeof snapshot.values === 'object' ? snapshot.values : {}
  autoDeployPlugins.value =
    typeof values.auto_deploy_plugins === 'boolean' ? values.auto_deploy_plugins : true
  autoEnablePlugins.value =
    typeof values.auto_enable_plugins === 'boolean' ? values.auto_enable_plugins : true
  pluginPrefFingerprint.value =
    typeof snapshot?.fingerprint === 'string' ? snapshot.fingerprint : undefined
}

async function loadPluginSettings(): Promise<void> {
  pluginPrefLoading.value = true
  try {
    const snapshot = await request<PluginSettingsSnapshot>(
      `/api/plugins/${PLUGIN_ID}/settings`,
    )
    applyPluginPrefs(snapshot)
    pluginPrefError.value = ''
  } catch (error) {
    pluginPrefError.value = describeError(error)
  } finally {
    pluginPrefLoading.value = false
    pluginPrefLoaded.value = true
  }
}

async function onSavePluginSettings(): Promise<void> {
  if (pluginPrefSaving.value) return
  pluginPrefSaving.value = true
  try {
    const snapshot = await request<PluginSettingsSnapshot>(
      `/api/plugins/${PLUGIN_ID}/settings`,
      {
        method: 'PUT',
        body: {
          patch: {
            auto_deploy_plugins: autoDeployPlugins.value,
            auto_enable_plugins: autoEnablePlugins.value,
          },
          fingerprint: pluginPrefFingerprint.value,
        },
      },
    )
    applyPluginPrefs(snapshot)
    pluginPrefError.value = ''
    ElMessage.success('已保存插件包处理偏好')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    pluginPrefSaving.value = false
  }
}

/* ------------------------------------------------------------ 生命周期 */

/** 读取「钉钉授权」等子 Tab 的一次性跳转意图，并清掉查询串避免刷新后重复切。 */
function consumeSubTabIntent(): SubTab | null {
  if (typeof window === 'undefined') return null
  const hash = window.location.hash || ''
  const match = hash.match(/[?&]sub=([^&]+)/)
  if (!match) return null
  let value = ''
  try {
    value = decodeURIComponent(match[1])
  } catch {
    return null
  }
  if (!subTabs.some((tab) => tab.id === value)) return null
  try {
    const [path, query = ''] = hash.split('?')
    const kept = query.split('&').filter((part) => part && !part.startsWith('sub='))
    const nextHash = kept.length ? `${path}?${kept.join('&')}` : path
    window.history.replaceState(window.history.state, '', nextHash || '#/settings')
  } catch {
    // 地址栏改写失败不影响本次切 Tab。
  }
  return value as SubTab
}

function applySubTabIntent(): boolean {
  const wantSub = consumeSubTabIntent()
  if (!wantSub) return false
  activeTab.value = wantSub
  if (wantSub === 'dingtalk') void loadDingTalk()
  if (wantSub === 'publishing') void loadAppsForPublishing()
  return true
}

function cleanupDingTalkOnLeave(): void {
  stopLoginPolling()
  if (dtCopyTimer !== undefined) {
    clearTimeout(dtCopyTimer)
    dtCopyTimer = undefined
  }
  const session = dtLoginSession.value
  if (session && (session.status === 'starting' || session.status === 'pending')) {
    void cancelDingTalkLogin(session.session_id).catch(() => undefined)
  }
  dtLoginOpen.value = false
  dtLoginSession.value = null
  dtSpaceOpen.value = false
  dtSpaceAccount.value = null
  dtSpacesLoading.value = false
  resetSpacePicker()
}

onMounted(() => {
  const wantAddRepo = consumeAddRepoIntent()
  applySubTabIntent()
  void loadPublishing()
  void loadPluginSettings()
  void loadAppsForPublishing()
  void loadRepo().then(() => {
    if (wantAddRepo) quickAddRepoSource()
  })
})

onActivated(() => {
  // 从「仓库」页点「添加仓库」跳过来时，页面可能已在 KeepAlive 缓存里：
  // 这里补一次定位，消费完查询串后不会重复加空行。
  applySubTabIntent()
  if (!consumeAddRepoIntent()) return
  void loadRepo().then(() => quickAddRepoSource())
})

onBeforeUnmount(() => {
  cleanupDingTalkOnLeave()
})

onDeactivated(() => {
  cleanupDingTalkOnLeave()
})
</script>

<template>
  <div class="page apps-settings-page">
    <PageHead
      title="应用和仓库"
      sub="资源源、钉钉授权与钉盘空间仓库、资源服务、发布与分享、配置备份与插件包偏好"
    >
      <template #actions>
        <button
          class="btn btn-primary repo-quick-add"
          type="button"
          data-testid="settings-add-repo"
          @click="quickAddRepoSource"
        >
          <Icon name="plus" :size="14" />添加仓库
        </button>
      </template>
    </PageHead>

    <div class="apps-subtabs" role="tablist" aria-label="应用和仓库设置分组">
      <button
        v-for="tab in subTabs"
        :key="tab.id"
        class="apps-subtab"
        :class="{ 'is-active': activeTab === tab.id }"
        type="button"
        role="tab"
        :aria-selected="activeTab === tab.id"
        :data-subtab="tab.id"
        @click="selectTab(tab.id)"
      >
        <Icon :name="tab.icon" :size="14" />{{ tab.label }}
      </button>
    </div>

    <!-- ------------------------------------------------------ 资源源 -->
    <div v-if="activeTab === 'sources'" class="stack">
      <Card
        title="资源源"
        note="多源目录与令牌；保存后满足解锁条件时导航里才会出现「仓库」"
        class="repo-settings-card"
      >
        <div v-if="repoError" class="finding bad">
          <Icon name="alert" :size="14" />读取仓库设置失败：{{ repoError }}
        </div>
        <div v-if="repoLoading && !repoSettings" class="dim">正在读取仓库设置…</div>
        <template v-else>
          <div class="finding repo-dingtalk-hint">
            <Icon name="info" :size="14" />
            <span>钉盘空间仓库在「钉钉授权」中按授权添加和管理；这里可修改名称、启用状态与扫描深度。</span>
            <button class="btn btn-text repo-goto-dingtalk" type="button" @click="selectTab('dingtalk')">去钉钉授权</button>
          </div>
          <div class="repo-default-token">
            <label class="field">
              <span class="field-label">
                仓库默认令牌
                <em class="dim">
                  {{ repoSettings?.has_token ? `已设置${repoDefaultMask ? `（${repoDefaultMask}）` : ''}` : '未设置' }}
                </em>
              </span>
              <input
                v-model="repoToken"
                class="input"
                type="password"
                autocomplete="new-password"
                aria-label="仓库默认令牌"
                :placeholder="repoSettings?.has_token ? '已设置，留空表示不改' : '填写资源仓库访问令牌'"
              />
              <span class="field-hint">
                留空 = 不改；至少存在一个启用的资源源，且本机保存了非空仓库令牌（默认令牌或源读令牌），或该源勾选了公开源匿名访问，才会解锁仓库。改为公开源会清除该源原有读写令牌。
              </span>
            </label>
          </div>

          <div class="repo-sources" data-list="repo-sources">
            <div
              v-for="(row, index) in repoSources"
              :key="row.id || index"
              class="repo-source-row"
              :class="{ 'repo-source-row-dingtalk': row.protocol === 'dingtalk' }"
            >
              <label class="field">
                <span class="field-label">名称</span>
                <input
                  v-model="row.name"
                  class="input repo-source-name"
                  type="text"
                  :aria-label="`第 ${index + 1} 个资源源名称`"
                  placeholder="可留空，默认取地址"
                />
              </label>
              <template v-if="row.protocol === 'dingtalk'">
                <div class="field repo-source-dingtalk-info">
                  <span class="field-label">钉盘目录</span>
                  <div class="repo-dingtalk-dir">
                    <Icon name="folder" :size="13" />
                    <span>{{ dingTalkSpaceTypeLabel(row.space_type) }} · {{ row.space_name || '钉盘空间' }}{{ row.folder_path ? ` / ${row.folder_path}` : '' }}</span>
                  </div>
                  <span class="field-hint">授权：{{ dingTalkAccountName(row.auth_id) }} · 目录与授权在「钉钉授权」里管理</span>
                </div>
                <label class="field">
                  <span class="field-label">扫描深度</span>
                  <select
                    v-model.number="row.scan_depth"
                    class="select repo-source-depth"
                    :aria-label="`第 ${index + 1} 个钉盘源扫描深度`"
                  >
                    <option :value="1">1 层（仅当前）</option>
                    <option :value="2">2 层</option>
                    <option :value="3">3 层</option>
                    <option :value="4">4 层</option>
                    <option :value="5">5 层</option>
                  </select>
                </label>
                <label class="app-inline-check">
                  <input
                    v-model="row.enabled"
                    type="checkbox"
                    class="repo-source-enabled"
                    :aria-label="`第 ${index + 1} 个资源源启用`"
                  />
                  <span>启用</span>
                </label>
                <button
                  class="btn btn-text repo-source-remove"
                  type="button"
                  :title="`删除第 ${index + 1} 个资源源`"
                  @click="removeRepoSource(index)"
                >
                  <Icon name="x" :size="14" />删除
                </button>
              </template>
              <template v-else>
                <label class="field repo-source-url-field">
                  <span class="field-label">URL</span>
                  <input
                    :ref="(element: unknown) => setRepoUrlInput(element as Element | null, index)"
                    v-model="row.url"
                    class="input mono repo-source-url"
                    type="text"
                    spellcheck="false"
                    :aria-label="`第 ${index + 1} 个资源源 URL`"
                    placeholder="http://127.0.0.1:5090（可直接粘贴含中文的 URL）"
                  />
                </label>
                <label class="field">
                  <span class="field-label">协议</span>
                  <select
                    v-model="row.protocol"
                    class="select repo-source-protocol"
                    :aria-label="`第 ${index + 1} 个资源源协议`"
                  >
                    <option value="appbox">appbox</option>
                    <option value="native">native</option>
                  </select>
                </label>
                <label class="field">
                  <span class="field-label">读令牌 <em class="dim">{{ row.token_mask || '未设置' }}</em></span>
                  <input
                    v-model="row.token"
                    class="input repo-source-token"
                    type="password"
                    autocomplete="new-password"
                    :disabled="Boolean(row.is_public)"
                    :aria-label="`第 ${index + 1} 个资源源读令牌`"
                    :placeholder="row.is_public ? '公开源匿名访问，不发送令牌' : (row.token_mask ? '已设置，留空不改' : '私有源只读令牌')"
                  />
                </label>
                <label v-if="!row.is_public" class="field">
                  <span class="field-label">写令牌 <em class="dim">{{ row.write_token_mask || '未设置' }}</em></span>
                  <input
                    v-model="row.write_token"
                    class="input repo-source-write-token"
                    type="password"
                    autocomplete="new-password"
                    :aria-label="`第 ${index + 1} 个资源源写令牌`"
                    :placeholder="row.write_token_mask ? '已设置，留空不改' : '推送用写令牌（可空）'"
                  />
                </label>
                <label class="app-inline-check">
                  <input
                    v-model="row.enabled"
                    type="checkbox"
                    class="repo-source-enabled"
                    :aria-label="`第 ${index + 1} 个资源源启用`"
                  />
                  <span>启用</span>
                </label>
                <label class="app-inline-check" title="勾选后按匿名方式访问，不发送读令牌；公开源只读，保存后清除该源原有读写令牌">
                  <input
                    v-model="row.is_public"
                    type="checkbox"
                    class="repo-source-public"
                    :aria-label="`第 ${index + 1} 个资源源公开读取`"
                  />
                  <span>公开源（匿名访问，免令牌）</span>
                </label>
                <button
                  class="btn btn-text repo-source-remove"
                  type="button"
                  :title="`删除第 ${index + 1} 个资源源`"
                  @click="removeRepoSource(index)"
                >
                  <Icon name="x" :size="14" />删除
                </button>
              </template>
              <p
                v-if="repoSourceStatusText(row)"
                class="repo-source-status"
                :class="{ 'is-bad': Boolean(row.last_error) }"
                :data-source-status="row.id || ''"
              >
                {{ repoSourceStatusText(row) }}
              </p>
            </div>
            <p v-if="!repoSources.length" class="dim repo-sources-empty">
              还没有资源源。点右上角或下面「添加资源源」新建一行后保存；私有源需填令牌，公开源请明确勾选“公开源（匿名访问）”，公开源不发送令牌也不参与推送。
            </p>
          </div>

          <div class="repo-sources-actions">
            <button class="btn repo-source-add" type="button" @click="addRepoSource">
              <Icon name="plus" :size="14" />添加资源源
            </button>
            <button class="btn btn-primary repo-save" type="button" :disabled="repoSaving" @click="onSaveRepo">
              <Icon name="check" :size="14" />{{ repoSaving ? '保存中…' : '保存仓库设置' }}
            </button>
            <button
              class="btn repo-refresh-catalog"
              type="button"
              :disabled="repoRefreshing || !repoSettings?.unlocked"
              @click="onRefreshRepoCatalog"
            >
              <Icon name="refresh" :size="14" />{{ repoRefreshing ? '刷新目录中…' : '刷新目录' }}
            </button>
            <button class="btn" type="button" :disabled="repoLoading" @click="loadRepo">
              <Icon name="refresh" :size="14" />刷新仓库设置
            </button>
          </div>
          <div
            v-if="repoSaved || repoRefreshFeedback"
            class="repo-save-feedback"
            data-testid="repo-save-feedback"
          >
            <span v-if="repoSaved">仓库设置已保存。</span>
            <span
              v-if="repoRefreshFeedback"
              class="repo-refresh-summary"
              :class="{ 'is-bad': repoRefreshFeedback.includes('失败') }"
            >
              {{ repoRefreshFeedback }}
            </span>
            <button
              v-if="repoSaved"
              class="btn repo-refresh-after-save"
              type="button"
              :disabled="repoRefreshing || !repoSettings?.unlocked"
              @click="onRefreshRepoCatalog"
            >
              <Icon name="refresh" :size="14" />{{ repoRefreshing ? '刷新中…' : '立即刷新目录' }}
            </button>
          </div>
        </template>
      </Card>
    </div>

    <!-- ------------------------------------------------------ 钉钉授权 -->
    <div v-else-if="activeTab === 'dingtalk'" class="stack dt-settings">
      <Card
        title="钉钉授权"
        note="列表管理多个钉钉授权，并基于授权把可访问的钉盘空间或子目录加入仓库源"
        class="dt-accounts-card"
      >
        <div v-if="dtError" class="finding bad dt-error">
          <Icon name="alert" :size="14" />读取钉钉授权失败：{{ dtError }}
        </div>

        <div class="dt-dws-row">
          <div class="dt-dws-status">
            <StatusPill
              :tone="dtSettings?.dws_available ? 'normal' : 'fault'"
              :text="dtSettings?.dws_available ? 'dws 可用' : '未检测到 dws'"
            />
            <span v-if="dtSettings?.dws_resolved_path" class="mono dim dt-dws-resolved">{{ dtSettings.dws_resolved_path }}</span>
            <span v-else-if="dtSettings?.dws_error" class="dim dt-dws-error">{{ dtSettings.dws_error }}</span>
          </div>
          <div class="dt-dws-config">
            <label class="field dt-dws-field">
              <span class="field-label">dws 路径（可留空自动探测）</span>
              <input
                v-model="dtDwsPath"
                class="input mono dt-dws-path"
                type="text"
                spellcheck="false"
                aria-label="dws 可执行文件路径"
                placeholder="留空自动探测 PATH；也可填 dws 可执行文件或所在目录"
              />
            </label>
            <button
              class="btn dt-dws-save"
              type="button"
              :disabled="dtSavingPath || dtLoading"
              @click="onSaveDwsPath"
            >
              <Icon name="check" :size="14" />{{ dtSavingPath ? '保存中…' : '保存路径' }}
            </button>
            <button class="btn dt-refresh" type="button" :disabled="dtLoading" @click="loadDingTalk()">
              <Icon name="refresh" :size="14" />{{ dtLoading ? '读取中…' : '刷新' }}
            </button>
          </div>
        </div>

        <div class="dt-actions">
          <button
            class="btn btn-primary dt-add-account"
            type="button"
            :disabled="dtLoginBusy || dtLoading || dtSettings?.dws_available === false"
            @click="openLoginModal()"
          >
            <Icon name="plus" :size="14" />添加钉钉授权
          </button>
          <span class="field-hint">
            支持添加多个账号；每个授权在 apphub 数据目录下使用独立隔离的 dws 配置，不改动系统钉钉登录，也不会与本地 ~/.dws 冲突。
          </span>
        </div>

        <div v-if="dtFeedback" class="finding ok dt-feedback">
          <Icon name="check" :size="14" />
          <span>{{ dtFeedback }}</span>
          <button class="btn btn-text dt-goto-sources" type="button" @click="selectTab('sources')">去资源源</button>
        </div>

        <div v-if="dtLoading && !dtLoaded" class="dim dt-loading">正在读取钉钉授权…</div>
        <div v-else-if="!dtAccounts.length" class="empty dt-empty">
          <div class="empty-title">还没有钉钉授权</div>
          <p class="dim">
            点击「添加钉钉授权」，在弹出的钉钉授权页面完成授权后，即可按授权选择空间或子目录加入仓库源。
          </p>
        </div>
        <div v-else class="dt-account-list">
          <div
            v-for="account in dtAccounts"
            :key="account.id"
            class="dt-account-row"
            :data-account-id="account.id"
          >
            <div class="dt-account-main">
              <div class="dt-account-name">
                <Icon name="users" :size="15" />
                <span>{{ account.display_name || account.user_name || account.id }}</span>
                <StatusPill
                  :tone="dingTalkStatusTone(account)"
                  :text="dingTalkStatusText(account)"
                />
              </div>
              <div class="dt-account-meta dim">
                {{ account.corp_name || '未知企业' }} · {{ account.user_name || '未知用户' }} · 关联仓库源 {{ account.source_count }} 个
              </div>
              <div v-if="account.last_error" class="dt-account-error">
                <Icon name="alert" :size="13" />{{ account.last_error }}
              </div>
            </div>
            <div class="dt-account-actions">
              <button class="btn dt-select-spaces" type="button" @click="openSpacePicker(account)">
                <Icon name="folder" :size="14" />选择空间加入仓库
              </button>
              <button class="btn btn-text dt-reauth" type="button" @click="openLoginModal(account)">
                重新授权
              </button>
              <button
                class="btn btn-text btn-danger dt-delete-account"
                type="button"
                :disabled="dtDeletingId === account.id"
                @click="onDeleteAccount(account)"
              >
                {{ dtDeletingId === account.id ? '删除中…' : '删除' }}
              </button>
            </div>
          </div>
        </div>
      </Card>
    </div>

    <!-- ------------------------------------------------------ 资源服务 -->
    <div v-else-if="activeTab === 'service'" class="stack">
      <Card
        title="资源服务"
        note="独立端口对外提供目录与包下载；端口冲突时后端保持原状态并回错误"
        class="publishing-card"
      >
        <div v-if="pubError" class="finding bad">
          <Icon name="alert" :size="14" />读取资源服务状态失败：{{ pubError }}
        </div>
        <div v-if="pubLoading && !pubView" class="dim">正在读取资源服务状态…</div>
        <template v-else>
          <div class="form-row">
            <label class="field">
              <span class="field-label">监听地址</span>
              <input
                v-model="pubForm.bind_host"
                class="input"
                type="text"
                aria-label="资源服务监听地址"
                placeholder="127.0.0.1"
              />
            </label>
            <label class="field">
              <span class="field-label">端口</span>
              <input
                v-model.number="pubForm.bind_port"
                class="input"
                type="number"
                :min="MIN_PORT"
                :max="MAX_PORT"
                step="1"
                aria-label="资源服务端口"
              />
            </label>
          </div>
          <div class="form-row">
            <label class="field" style="flex: 1">
              <span class="field-label">对外访问地址（分享给别人时使用，可留空自动取本机地址）</span>
              <input
                v-model="pubForm.public_url"
                class="input pub-public-url"
                type="text"
                aria-label="资源服务对外访问地址"
                placeholder="http://192.0.2.10:7575"
              />
            </label>
          </div>
          <div class="pub-checks">
            <label class="app-inline-check">
              <input v-model="pubForm.enabled" type="checkbox" class="pub-enabled" />
              <span>启用资源服务</span>
            </label>
            <label class="app-inline-check">
              <input v-model="pubForm.allow_upload" type="checkbox" class="pub-allow-upload" />
              <span>允许上传（写令牌可 POST /v1/uploads）</span>
            </label>
          </div>
          <div class="pub-status">
            <span class="field-label">运行状态</span>
            <StatusPill
              v-if="pubView?.server?.running"
              tone="normal"
              :text="`已监听 ${pubView.server.host}:${pubView.server.port}`"
            />
            <StatusPill v-else tone="off" text="未运行" />
            <span v-if="pubView?.server?.error" class="pub-error">
              <Icon name="alert" :size="13" />{{ pubView.server.error }}
            </span>
          </div>
          <div class="repo-sources-actions">
            <button
              class="btn btn-primary pub-save"
              type="button"
              :disabled="pubSaving"
              @click="onSavePublishing"
            >
              <Icon name="check" :size="14" />{{ pubSaving ? '保存中…' : '保存资源服务设置' }}
            </button>
            <button class="btn" type="button" :disabled="pubLoading" @click="loadPublishing">
              <Icon name="refresh" :size="14" />刷新状态
            </button>
          </div>
        </template>
      </Card>
    </div>

    <!-- ------------------------------------------------------ 发布与分享 -->
    <div v-else-if="activeTab === 'publishing'" class="stack">
      <Card
        title="发布与分享"
        note="发布安装版本为资源服务快照、推送到其他资源源，以及签发分享凭证"
        class="publishing-share-card"
      >
        <div v-if="pubError" class="finding bad">
          <Icon name="alert" :size="14" />读取资源服务状态失败：{{ pubError }}
        </div>

        <div class="publishing-create">
          <div class="field-label">从安装版本发布或推送</div>
          <p class="field-hint">
            资源服务的启用、监听地址与对外访问地址在
            <button class="btn btn-text pub-goto-service" type="button" @click="selectTab('service')">「资源服务」</button>
            里配置；分享配置会带上当前的对外访问地址。
          </p>
          <div class="form-row">
            <label class="field">
              <span class="field-label">安装版本</span>
              <select
                v-model="publishInstallId"
                class="select publish-install-select"
                aria-label="选择安装版本"
                :disabled="appsLoading || !publishInstalls.length"
              >
                <option v-if="!publishInstalls.length" value="">
                  {{ appsLoading ? '正在读取应用…' : '还没有可发布的安装版本' }}
                </option>
                <option v-for="install in publishInstalls" :key="install.id" :value="install.id">
                  {{ install.name }} {{ install.version }}
                </option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">推送目标源</span>
              <select
                v-model="pushSourceId"
                class="select pub-push-source"
                aria-label="推送目标源"
                :disabled="!pushSources.length"
              >
                <option v-if="!pushSources.length" value="">没有可推送的私有源</option>
                <option v-for="source in pushSources" :key="source.id" :value="source.id">
                  {{ source.name }}
                </option>
              </select>
            </label>
          </div>
          <div class="repo-sources-actions">
            <button
              class="btn btn-primary pub-create-item"
              type="button"
              :disabled="publishBusy || !publishInstallId"
              @click="onCreatePublishedItem"
            >
              <Icon name="upload" :size="14" />{{ publishBusy ? '发布中…' : '发布快照' }}
            </button>
            <button
              class="btn pub-push"
              type="button"
              :disabled="pushBusy || !publishInstallId || !pushSourceId"
              @click="onPushInstall"
            >
              <Icon name="upload" :size="14" />{{ pushBusy ? '推送中…' : '推送到资源源' }}
            </button>
            <span class="field-hint">公开源只读、不参与推送；推送到钉盘源会生成「名称_版本.zip」与同名 AppItem .yml；发布快照只在本机资源服务中可见。</span>
          </div>
        </div>

        <div class="publishing-items">
          <div class="field-label">已发布的版本（资源服务只暴露这里的可见项）</div>
          <div v-if="!(pubView?.items || []).length" class="dim">还没有发布项：在上面的「发布快照」或「应用」页对某个安装版本点「发布」。</div>
          <table v-else class="pub-table">
            <thead><tr><th>名称</th><th>版本</th><th>摘要</th><th></th></tr></thead>
            <tbody>
              <tr v-for="item in pubView?.items || []" :key="item.id">
                <td>{{ item.name }}</td>
                <td>{{ item.version }}</td>
                <td><code>{{ (item.digest || '').slice(0, 12) }}</code></td>
                <td><button class="btn btn-text pub-delete-item" type="button" @click="onDeletePublished(item.id)">下架</button></td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="publishing-shares">
          <div class="field-label">分享给别人（令牌明文只在创建时显示一次）</div>
          <div class="form-row">
            <label class="field">
              <span class="field-label">标签</span>
              <input v-model="shareLabel" class="input share-label" type="text" aria-label="分享标签" placeholder="可选" />
            </label>
            <label class="field">
              <span class="field-label">权限</span>
              <select v-model="sharePermission" class="select share-permission" aria-label="分享权限">
                <option value="read">只读</option>
                <option value="write">可写</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">有效秒数（空 = 不过期）</span>
              <input v-model="shareExpires" class="input share-expires" type="number" min="0" step="1" aria-label="分享有效秒数" />
            </label>
          </div>
          <div class="repo-sources-actions">
            <button class="btn btn-primary pub-create-share" type="button" :disabled="shareCreating" @click="onCreateShare">
              {{ shareCreating ? '创建中…' : '创建分享' }}
            </button>
          </div>
          <div v-if="createdShare" class="share-created">
            <div class="dim">把下面的配置发给对方，在对方 Hub 的「设置 → 应用和仓库 → 配置备份」里粘贴、预览、替换即可。</div>
            <textarea class="input share-config-text" readonly rows="5" :value="createdShare.config_text" aria-label="分享配置文本" />
            <div class="repo-sources-actions">
              <button class="btn btn-primary copy-share-config" type="button" @click="onCopyShareConfig">
                {{ shareCopied ? '已复制' : '复制分享配置' }}
              </button>
            </div>
          </div>
          <table v-if="(pubView?.shares || []).length" class="pub-table">
            <thead><tr><th>标签</th><th>权限</th><th>令牌前缀</th><th>状态</th><th></th></tr></thead>
            <tbody>
              <tr v-for="share in pubView?.shares || []" :key="share.id">
                <td>{{ share.label || '（未命名）' }}</td>
                <td>{{ share.permission }}</td>
                <td><code>{{ share.token_prefix }}</code></td>
                <td>{{ share.revoked_at ? '已撤销' : '有效' }}</td>
                <td>
                  <button v-if="!share.revoked_at" class="btn btn-text revoke-share" type="button" @click="onRevokeShare(share.id)">撤销</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </Card>
    </div>

    <!-- ------------------------------------------------------ 配置备份 -->
    <div v-else-if="activeTab === 'backup'" class="stack">
      <Card
        title="仓库配置复制与粘贴"
        note="导出的配置可直接发给别人在 hub 里粘贴；粘贴先预览、确认后整体替换"
        class="config-transfer-card"
      >
        <div class="config-section">
          <div class="field-label">复制配置</div>
          <div class="config-row">
            <label class="app-inline-check">
              <input v-model="includeSecrets" type="checkbox" class="config-include-secrets" />
              <span>包含密钥（令牌明文，谨慎分享）</span>
            </label>
            <button
              class="btn btn-primary config-export-btn"
              type="button"
              :disabled="exporting"
              @click="onExportConfig"
            >
              <Icon name="list" :size="14" />{{ exporting ? '生成中…' : '复制配置' }}
            </button>
            <span v-if="exportNote" class="field-hint">{{ exportNote }}</span>
          </div>
          <textarea
            v-if="exportedText"
            v-model="exportedText"
            class="input mono config-export-text"
            rows="4"
            readonly
            spellcheck="false"
            aria-label="导出的配置文本"
          ></textarea>
        </div>

        <div class="config-section">
          <div class="field-label">粘贴替换配置</div>
          <textarea
            v-model="pasteText"
            class="input mono config-paste-text"
            rows="5"
            spellcheck="false"
            aria-label="粘贴仓库配置文本"
            placeholder='粘贴 {"format":"apphub-config-v1","sources":[...]}'
          ></textarea>
          <div class="config-row">
            <button
              class="btn config-preview-btn"
              type="button"
              :disabled="configPreviewing"
              @click="onPreviewConfig"
            >
              <Icon name="eye" :size="14" />{{ configPreviewing ? '预览中…' : '预览' }}
            </button>
            <button
              class="btn btn-primary config-import-btn"
              type="button"
              :disabled="configImporting"
              @click="onConfirmImport"
            >
              <Icon name="check" :size="14" />{{ configImporting ? '替换中…' : '确认替换' }}
            </button>
            <button
              class="btn config-restore-btn"
              type="button"
              :disabled="configRestoring"
              @click="onRestoreConfig"
            >
              <Icon name="refresh" :size="14" />{{ configRestoring ? '恢复中…' : '恢复上次配置' }}
            </button>
          </div>

          <div v-if="configPreview" class="config-preview" data-testid="config-preview">
            <div class="config-preview-group">
              <span class="field-label">新增（{{ configPreview.added?.length ?? 0 }}）</span>
              <ul v-if="configPreview.added?.length">
                <li v-for="(item, index) in configPreview.added" :key="`add-${index}`">{{ entryText(item) }}</li>
              </ul>
              <div v-else class="dim">无</div>
            </div>
            <div class="config-preview-group">
              <span class="field-label">修改（{{ configPreview.updated?.length ?? 0 }}）</span>
              <ul v-if="configPreview.updated?.length">
                <li v-for="(item, index) in configPreview.updated" :key="`upd-${index}`">{{ entryText(item) }}</li>
              </ul>
              <div v-else class="dim">无</div>
            </div>
            <div class="config-preview-group">
              <span class="field-label">移除（{{ configPreview.removed?.length ?? 0 }}）</span>
              <ul v-if="configPreview.removed?.length">
                <li v-for="(item, index) in configPreview.removed" :key="`rm-${index}`">{{ entryText(item) }}</li>
              </ul>
              <div v-else class="dim">无</div>
            </div>
            <div class="config-preview-group">
              <span class="field-label">令牌变化（{{ configPreview.token_changes?.length ?? 0 }}）</span>
              <ul v-if="configPreview.token_changes?.length">
                <li v-for="(item, index) in configPreview.token_changes" :key="`tok-${index}`">{{ entryText(item) }}</li>
              </ul>
              <div v-else class="dim">无</div>
            </div>
            <div class="config-preview-group">
              <span class="field-label">警告（{{ configPreview.warnings?.length ?? 0 }}）</span>
              <ul v-if="configPreview.warnings?.length" class="is-warn">
                <li v-for="(item, index) in configPreview.warnings" :key="`warn-${index}`">{{ entryText(item) }}</li>
              </ul>
              <div v-else class="dim">无</div>
            </div>
          </div>
        </div>
      </Card>
    </div>

    <!-- ------------------------------------------------------ 插件包处理 -->
    <div v-else-if="activeTab === 'packages'" class="stack">
      <Card
        title="插件包处理"
        note="控制应用包里的插件在下载 / 导入后是否自动部署与启用"
        class="plugin-prefs-card"
      >
        <p class="plugin-prefs-note">
          含 <code>apphub.yaml</code> <code>plugins</code> 或根 <code>manifest.json</code>
          <code>format: apphub-plugin</code> 的应用包才会触发；单次下载确认弹窗仍可覆盖。
        </p>
        <div v-if="pluginPrefError" class="finding bad">
          <Icon name="alert" :size="14" />读取插件包处理偏好失败：{{ pluginPrefError }}
        </div>
        <div v-if="pluginPrefLoading && !pluginPrefLoaded" class="dim">正在读取插件包处理偏好…</div>
        <div class="plugin-prefs-checks">
          <label class="app-inline-check">
            <input
              v-model="autoDeployPlugins"
              type="checkbox"
              class="plugin-pref-auto-deploy"
              aria-label="下载后自动部署插件"
            />
            <span>下载后自动部署插件（默认勾选）</span>
          </label>
          <label class="app-inline-check">
            <input
              v-model="autoEnablePlugins"
              type="checkbox"
              class="plugin-pref-auto-enable"
              aria-label="下载后自动启用插件"
            />
            <span>下载后自动启用插件（默认勾选）</span>
          </label>
        </div>
        <div class="repo-sources-actions">
          <button
            class="btn btn-primary plugin-pref-save"
            type="button"
            :disabled="pluginPrefSaving || pluginPrefLoading || Boolean(pluginPrefError)"
            @click="onSavePluginSettings"
          >
            <Icon name="check" :size="14" />{{ pluginPrefSaving ? '保存中…' : '保存偏好' }}
          </button>
          <button
            class="btn plugin-pref-refresh"
            type="button"
            :disabled="pluginPrefLoading || pluginPrefSaving"
            @click="loadPluginSettings"
          >
            <Icon name="refresh" :size="14" />{{ pluginPrefLoading ? '读取中…' : '刷新' }}
          </button>
        </div>
      </Card>
    </div>

    <!-- 钉钉授权：弹出官方授权页（dws 隔离 OAuth），轮询直到拿到授权 -->
    <div v-if="dtLoginOpen" class="modal-mask" @click.self="closeLoginModal">
      <div class="modal dt-login-modal" role="dialog" aria-modal="true" aria-label="钉钉授权">
        <div class="modal-head">
          <Icon name="users" :size="18" />
          <div>
            <h3>{{ dtLoginTarget ? '重新授权钉钉账号' : '添加钉钉授权' }}</h3>
            <div class="modal-note">
              在钉钉官方授权页完成授权；apphub 使用独立隔离目录保存，不改动系统 ~/.dws
            </div>
          </div>
          <button
            class="icon-btn"
            type="button"
            style="margin-left: auto"
            aria-label="关闭钉钉授权"
            @click="closeLoginModal"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div v-if="dtLoginError" class="finding bad dt-login-error">
          <Icon name="alert" :size="14" />{{ dtLoginError }}
        </div>

        <template v-if="dtLoginSession?.status === 'success'">
          <div class="finding ok dt-login-success">
            <Icon name="check" :size="14" />
            <span>
              授权成功：{{ dtLoginSession.account?.display_name || dtLoginSession.account?.user_name || '钉钉账号' }}
              <template v-if="dtLoginSession.account?.corp_name">（{{ dtLoginSession.account.corp_name }}）</template>
            </span>
          </div>
          <div class="modal-actions">
            <span class="spacer" />
            <button class="btn btn-primary dt-login-done" type="button" @click="closeLoginModal">完成</button>
          </div>
        </template>
        <template v-else>
          <p class="dt-login-step">1. 点击下方按钮打开钉钉授权页面，在钉钉中扫码或确认授权。</p>
          <div class="dt-login-link-row">
            <a
              v-if="dtLoginSession?.auth_url"
              class="btn btn-primary dt-login-open"
              :href="dtLoginSession.auth_url"
              target="_blank"
              rel="noopener"
            >
              <Icon name="hand" :size="14" />打开钉钉授权页面
            </a>
            <button
              v-if="dtLoginSession?.auth_url"
              class="btn dt-login-copy"
              type="button"
              @click="copyAuthUrl"
            >
              复制授权链接
            </button>
            <span v-if="dtLoginSession?.auth_url" class="dim dt-login-wait">等待授权中…</span>
            <span v-else class="dim dt-login-wait">
              {{ dtLoginBusy ? '正在启动钉钉授权…' : '正在等待钉钉返回授权链接…' }}
            </span>
          </div>
          <p v-if="dtCopyHint" class="field-hint dt-copy-hint">{{ dtCopyHint }}</p>
          <p class="dim dt-login-hint">
            授权页面是钉钉官方 OAuth 页面。若浏览器没有自动弹出，请点「打开钉钉授权页面」或复制链接到浏览器；
            授权成功后本窗口会自动刷新状态。
          </p>
          <div class="modal-actions">
            <button class="btn dt-login-cancel" type="button" @click="closeLoginModal">取消</button>
            <span class="spacer" />
            <button
              class="btn dt-login-refresh"
              type="button"
              :disabled="!dtLoginSession"
              @click="pollLoginOnce"
            >
              <Icon name="refresh" :size="14" />刷新授权状态
            </button>
          </div>
        </template>
      </div>
    </div>

    <!-- 基于授权选择钉盘空间/子目录加入仓库源 -->
    <div v-if="dtSpaceOpen" class="modal-mask" @click.self="closeSpacePicker">
      <div class="modal dt-space-modal" role="dialog" aria-modal="true" aria-label="选择钉盘空间或知识库加入仓库">
        <div class="modal-head">
          <Icon name="folder" :size="18" />
          <div>
            <h3>选择钉盘空间 / 知识库加入仓库</h3>
            <div class="modal-note">
              {{ dtSpaceAccount?.display_name || '钉钉账号' }} · {{ dtSpaceAccount?.corp_name || '' }}；
              勾选要加入仓库源的空间或知识库，也可进入子目录只添加某个目录
            </div>
          </div>
          <button
            class="icon-btn"
            type="button"
            style="margin-left: auto"
            aria-label="关闭空间选择"
            @click="closeSpacePicker"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div v-if="dtSpacesError" class="finding bad dt-spaces-error">
          <Icon name="alert" :size="14" />{{ dtSpacesError }}
        </div>
        <div v-if="dtSpacesLoading" class="dim dt-spaces-loading">
          正在读取该授权的钉盘空间 / 知识库并探测访问权限…
        </div>
        <div v-else-if="!dtSpaces.length" class="empty dt-spaces-empty">
          <div class="empty-title">该授权下没有可见的钉盘空间或知识库</div>
          请确认账号已在相应企业/钉盘空间或知识库中，或重新授权。
        </div>
        <div v-else class="dt-space-list">
          <div
            v-for="space in dtSpaces"
            :key="space.space_id"
            class="dt-space-item"
            :class="{ 'is-disabled': !space.readable }"
            :data-space-id="space.space_id"
          >
            <div class="dt-space-head">
              <label class="app-inline-check dt-space-check-label">
                <input
                  type="checkbox"
                  class="dt-space-check"
                  :checked="spaceCheckboxChecked(space)"
                  :disabled="spaceCheckboxDisabled(space)"
                  :aria-label="`选择钉盘空间 ${space.space_name}`"
                  @change="toggleSpaceSelection(space)"
                />
                <span class="dt-space-name">{{ space.space_name }}</span>
              </label>
              <StatusPill
                :tone="space.readable ? 'normal' : 'fault'"
                :text="space.readable ? dingTalkSpaceTypeLabel(space.space_type) : '无权访问'"
              />
              <span v-if="space.root_source_id" class="dt-space-tag">已在仓库源中</span>
              <span v-else-if="(space.source_count || 0) > 0" class="dt-space-tag">
                已添加 {{ space.source_count }} 个子目录
              </span>
              <button
                v-if="space.readable"
                class="btn btn-text dt-space-browse"
                type="button"
                @click="openSpaceBrowser(space)"
              >
                {{ dtBrowserSpaceId === space.space_id ? '收起子目录' : '选择子目录' }}
              </button>
            </div>
            <div v-if="!space.readable && space.error" class="dt-space-error dim">{{ space.error }}</div>
            <div v-if="dtSelectedFolders[space.space_id]" class="dt-space-picked">
              <Icon name="folder" :size="13" />
              已选子目录：<b>{{ dtSelectedFolders[space.space_id].folder_path }}</b>
              <button
                class="btn btn-text dt-space-use-root"
                type="button"
                @click="clearSelectedFolder(space.space_id)"
              >
                改用空间根目录
              </button>
            </div>
            <div v-if="dtBrowserSpaceId === space.space_id" class="dt-folder-browser">
              <div class="dt-folder-crumbs">
                <template v-for="(crumb, crumbIndex) in dtBrowserStack" :key="`${crumbIndex}-${crumb.folder_id}`">
                  <button
                    class="btn btn-text dt-folder-crumb"
                    type="button"
                    @click="browseTo(crumbIndex)"
                  >
                    {{ crumb.name }}
                  </button>
                  <span v-if="crumbIndex < dtBrowserStack.length - 1" class="dim">/</span>
                </template>
              </div>
              <div v-if="dtBrowserError" class="finding bad dt-browser-error">
                <Icon name="alert" :size="14" />{{ dtBrowserError }}
              </div>
              <template v-else>
                <p v-if="dtBrowserTruncated" class="field-hint dt-browser-truncated">
                  子目录较多，仅显示前一部分；可继续进入已显示的目录。
                </p>
                <div v-if="dtBrowserLoading" class="dim dt-browser-loading">正在读取子目录…</div>
                <div v-else-if="!dtBrowserFolders.length" class="dim dt-browser-empty">
                  当前目录没有子文件夹
                </div>
                <div v-else class="dt-folder-list">
                  <div
                    v-for="folder in dtBrowserFolders"
                    :key="folder.folder_id"
                    class="dt-folder-row"
                  >
                    <span class="dt-folder-name"><Icon name="folder" :size="13" />{{ folder.name }}</span>
                    <span class="dt-folder-actions">
                      <button
                        class="btn btn-text dt-folder-enter"
                        type="button"
                        @click="browseInto(folder)"
                      >
                        进入
                      </button>
                      <button
                        class="btn dt-folder-pick"
                        type="button"
                        @click="pickFolder(space, folder)"
                      >
                        选此目录
                      </button>
                    </span>
                  </div>
                </div>
              </template>
              <div class="dt-browser-foot">
                <span class="dim">当前目录：{{ dtBrowserCurrentPath }}</span>
                <button
                  class="btn dt-folder-pick-current"
                  type="button"
                  :disabled="dtBrowserLoading"
                  @click="pickCurrentFolder(space)"
                >
                  选择当前目录加入
                </button>
              </div>
            </div>
          </div>
        </div>

        <div class="dt-depth-row">
          <label class="field dt-depth-field">
            <span class="field-label">递归扫描深度</span>
            <select
              v-model.number="dtScanDepth"
              class="select dt-scan-depth"
              aria-label="钉盘仓库递归扫描深度"
            >
              <option :value="1">1 层（仅所选目录）</option>
              <option :value="2">2 层</option>
              <option :value="3">3 层（推荐）</option>
              <option :value="4">4 层</option>
              <option :value="5">5 层</option>
            </select>
          </label>
          <span class="field-hint">
            默认 3 层：能扫到「空间/子目录/应用包」这种常见结构；更深层可在资源源里按需调整。
          </span>
        </div>

        <div class="modal-actions dt-space-actions">
          <span class="dim dt-selected-count">已选 {{ dtSelectedCount }} 个空间</span>
          <span class="spacer" />
          <button class="btn dt-space-cancel" type="button" @click="closeSpacePicker">取消</button>
          <button
            class="btn btn-primary dt-space-add"
            type="button"
            :disabled="dtAddingSpaces || dtSelectedCount === 0"
            @click="confirmAddSpaces"
          >
            <Icon name="check" :size="14" />{{ dtAddingSpaces ? '添加中…' : '添加选中空间' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.apps-subtabs {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 12px;
  padding: 4px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
}

.apps-subtab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 6px 12px;
  border: 0;
  border-radius: var(--r-control);
  background: transparent;
  color: var(--muted);
  font-size: 12.5px;
  cursor: pointer;
}

.apps-subtab:hover {
  color: var(--text);
}

.apps-subtab.is-active {
  background: var(--surface, #fff);
  color: var(--accent);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}

/* ------------------------------------------------------ 资源仓库 / 资源服务 */
.repo-default-token {
  max-width: 520px;
}

.repo-sources {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 14px;
}

.repo-source-row {
  display: grid;
  grid-template-columns: 120px minmax(180px, 1fr) 100px 150px 150px auto auto auto;
  gap: 8px;
  align-items: end;
  padding: 10px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
}

.repo-source-row .input,
.repo-source-row .select {
  height: var(--control-h);
  font-size: 12.5px;
}

.repo-sources-empty {
  margin: 4px 0 0;
  font-size: 12px;
}

.repo-source-status {
  grid-column: 1 / -1;
  margin: 2px 0 0;
  font-size: 11.5px;
  color: var(--muted);
}

.repo-source-status.is-bad {
  color: var(--fault-ink);
}

.repo-save-feedback {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 12px;
  padding: 10px 12px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
  font-size: 12px;
  color: var(--muted);
}

.repo-refresh-summary.is-bad {
  color: var(--fault-ink);
}

.repo-sources-actions {
  display: flex;
  gap: 10px;
  align-items: center;
  flex-wrap: wrap;
  margin-top: 12px;
}

.app-inline-check {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--text);
  white-space: nowrap;
}

.pub-checks {
  display: flex;
  gap: 18px;
  flex-wrap: wrap;
  margin-top: 14px;
}

.pub-status {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 12px;
}

.pub-error {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  color: var(--fault-ink);
}

.publishing-create {
  padding-bottom: 14px;
  border-bottom: 1px solid var(--rule);
}

.publishing-items {
  margin-top: 14px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--rule);
}

.publishing-shares {
  margin-top: 14px;
}

.share-created {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 10px;
}

.share-config-text {
  height: auto;
  padding: 8px;
  line-height: 1.5;
  resize: vertical;
}

/* ------------------------------------------------------ 配置复制 / 粘贴 */
.config-section + .config-section {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--rule);
}

.config-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 8px;
}

.config-export-text,
.config-paste-text {
  margin-top: 8px;
  height: auto;
  min-height: 84px;
  padding: 8px;
  resize: vertical;
  line-height: 1.5;
}

.config-preview {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 10px;
  margin-top: 12px;
  padding: 10px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
}

.config-preview-group ul {
  margin: 4px 0 0;
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--muted);
}

.config-preview-group ul.is-warn {
  color: var(--warn-ink);
}

/* ------------------------------------------------------ 插件包处理 */
.plugin-prefs-note {
  margin: 0 0 12px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--muted);
}

.plugin-prefs-note code {
  padding: 1px 5px;
  border: 1px solid var(--rule);
  border-radius: 4px;
  background: var(--raised);
  font-size: 11.5px;
}

.plugin-prefs-checks {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

/* ------------------------------------------------------ 钉钉授权 / 钉盘仓库 */
.repo-dingtalk-hint {
  align-items: center;
  margin: 0 0 12px;
}

.repo-goto-dingtalk {
  margin-left: auto;
}

.repo-source-row-dingtalk {
  grid-template-columns: 140px minmax(240px, 1fr) 130px auto auto;
  align-items: end;
}

.repo-source-dingtalk-info {
  gap: 4px;
}

.repo-dingtalk-dir {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: var(--control-h);
  padding: 0 8px;
  border: 1px solid var(--rule);
  border-radius: var(--r-control);
  background: var(--surface, #fff);
  font-size: 12px;
  color: var(--text);
  overflow-wrap: anywhere;
}

.dt-dws-row {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
}

.dt-dws-status {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.dt-dws-resolved,
.dt-dws-error {
  font-size: 11.5px;
  overflow-wrap: anywhere;
}

.dt-dws-config {
  display: grid;
  grid-template-columns: minmax(240px, 1fr) auto auto;
  gap: 8px;
  align-items: end;
}

.dt-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 12px;
}

.dt-feedback {
  margin: 12px 0 0;
  align-items: center;
}

.dt-goto-sources {
  margin-left: auto;
}

.dt-loading,
.dt-empty {
  margin-top: 12px;
}

.dt-account-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 12px;
}

.dt-account-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 10px 12px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
}

.dt-account-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.dt-account-name {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
}

.dt-account-meta {
  font-size: 11.5px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.dt-account-error {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  font-size: 11.5px;
  color: var(--fault-ink);
}

.dt-account-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.dt-login-modal {
  width: min(600px, calc(100vw - 32px));
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.dt-space-modal {
  width: min(720px, calc(100vw - 32px));
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.dt-login-step {
  margin: 0;
  font-size: 12.5px;
  color: var(--text);
}

.dt-login-link-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.dt-login-wait {
  font-size: 12px;
}

.dt-login-hint {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.6;
}

.dt-space-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 48vh;
  overflow: auto;
  padding-right: 2px;
}

.dt-space-item {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
}

.dt-space-item.is-disabled {
  opacity: 0.72;
}

.dt-space-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.dt-space-check-label {
  min-width: 0;
}

.dt-space-name {
  font-weight: 500;
  color: var(--text);
  overflow-wrap: anywhere;
}

.dt-space-tag {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 10.5px;
  font-weight: 500;
}

.dt-space-browse {
  margin-left: auto;
}

.dt-space-error {
  font-size: 11px;
  line-height: 1.5;
}

.dt-space-picked {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11.5px;
  color: var(--accent);
}

.dt-folder-browser {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--rule);
}

.dt-folder-crumbs {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-wrap: wrap;
  font-size: 11.5px;
}

.dt-folder-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 200px;
  overflow: auto;
}

.dt-folder-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 8px;
  border: 1px solid var(--rule);
  border-radius: var(--r-control);
  background: var(--surface, #fff);
}

.dt-folder-name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 12px;
  color: var(--text);
  overflow-wrap: anywhere;
}

.dt-folder-actions {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.dt-browser-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 11.5px;
}

.dt-depth-row {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  flex-wrap: wrap;
  padding-top: 10px;
  border-top: 1px solid var(--rule);
}

.dt-depth-field {
  min-width: 170px;
}

.dt-space-actions {
  margin-top: 0;
  align-items: center;
}

@media (max-width: 1100px) {
  .repo-source-row {
    grid-template-columns: 1fr 1fr;
  }
  .repo-source-row-dingtalk {
    grid-template-columns: 1fr 1fr;
  }
  .dt-dws-config {
    grid-template-columns: 1fr;
  }
}
</style>
