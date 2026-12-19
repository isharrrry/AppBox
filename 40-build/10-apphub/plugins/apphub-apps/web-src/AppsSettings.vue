<script setup lang="ts">
import { computed, inject, nextTick, onActivated, onMounted, reactive, ref, watch } from 'vue'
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

function emitSettingsChanged(): void {
  if (pluginCtx) pluginCtx.events.emit('apps:settings-changed')
  else emitPluginEvent('apps:settings-changed')
}

/* ------------------------------------------------------------ 二级子 Tab */

type SubTab = 'sources' | 'service' | 'publishing' | 'backup' | 'packages'

const activeTab = ref<SubTab>('sources')
const subTabs: Array<{ id: SubTab; label: string; icon: string }> = [
  { id: 'sources', label: '资源源', icon: 'download' },
  { id: 'service', label: '资源服务', icon: 'upload' },
  { id: 'publishing', label: '发布与分享', icon: 'list' },
  { id: 'backup', label: '配置备份', icon: 'layers' },
  { id: 'packages', label: '插件包处理', icon: 'chip' },
]

function selectTab(tab: SubTab): void {
  activeTab.value = tab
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
    last_error: source.last_error || '',
    entry_count: source.entry_count ?? undefined,
    last_ok_at: source.last_ok_at ?? null,
    stale: source.stale,
  }))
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
    for (const item of list) {
      const row = repoSources.value.find((candidate) => candidate.id === item.source_id)
      if (!row) continue
      row.last_error = item.ok ? '' : item.error || '连接失败'
      row.entry_count = Number(item.count) || 0
      if (item.ok) row.last_ok_at = Date.now() / 1000
    }
    const summary = failures.length
      ? `目录刷新：成功 ${succeeded.length} 个源（共 ${totalCount} 条），失败 ${failed.length} 个源（${failures.join('；')}）`
      : `目录刷新：成功 ${succeeded.length} 个源，共 ${totalCount} 条`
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
    if (!rows[index].url.trim()) {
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
      const item: {
        id?: string
        name: string
        url: string
        protocol: string
        token?: string
        write_token?: string
        enabled: boolean
        is_public?: boolean
      } = {
        name: row.name.trim() || defaultRepoSourceName(row, index),
        url: row.url.trim(),
        protocol: row.protocol,
        enabled: row.enabled,
        is_public: isPublic,
      }
      if (row.id) item.id = row.id
      // 公开源按匿名访问：令牌输入禁用，也不把用户可能残留的令牌提交上去。
      if (!isPublic) {
        if (row.token) item.token = row.token
        if (row.write_token) item.write_token = row.write_token
      }
      return item
    })
    const next = await updateRepositorySettings({
      sources: payload,
      ...(repoToken.value ? { token: repoToken.value } : {}),
    })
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
    const next = await importRepoConfig(text)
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
    const next = await restoreRepoConfig()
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

onMounted(() => {
  const wantAddRepo = consumeAddRepoIntent()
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
  if (!consumeAddRepoIntent()) return
  void loadRepo().then(() => quickAddRepoSource())
})
</script>

<template>
  <div class="page apps-settings-page">
    <PageHead
      title="应用和仓库"
      sub="资源源、资源服务、发布与分享、仓库配置备份，以及应用包内插件的自动部署偏好"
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
            <span class="field-hint">公开源只读、不参与推送；发布快照只在本机资源服务中可见。</span>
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

@media (max-width: 1100px) {
  .repo-source-row {
    grid-template-columns: 1fr 1fr;
  }
}
</style>
