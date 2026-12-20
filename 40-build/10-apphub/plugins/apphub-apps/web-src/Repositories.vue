<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Card,
  Icon,
  PageHead,
  StatusPill,
  describeError,
  formatClock,
  type Tone,
} from '@apphub/sdk'
import AppEntry from './ui/AppEntry.vue'
import PluginDeployStatus from './ui/PluginDeployStatus.vue'
import { catalogPathInfo, catalogPathText, repoInfo } from './lib/entry-info'
import { readAutoDeployPluginsPreference } from './lib/plugin-deploy'
import { listApps, openApp } from './api/apps'
import type { CatalogItem, CatalogResult, RepositorySettings } from './api/repositories'
import {
  addRepositoryItem,
  getRepositorySettings,
  listRepositories,
  refreshRepositories,
  removeRepositoryItem,
} from './api/repositories'
import type { TransferView } from './api/transfers'
import {
  cancelTransfer,
  cleanupTransfer,
  clearTransferHistory,
  listTransfers,
  pauseTransfer,
  resumeTransfer,
  startDownload,
} from './api/transfers'

/**
 * 仓库一屏：目录检索 + 下载/暂停/继续/取消 + 传输进度。
 *
 * 两条与后端契约相关的规矩：
 * 1. 仓库未解锁（设置里没有启用的资源源或没有仓库令牌）时，列表与传输接口会直接拒绝，
 *    所以先读 `/api/repositories/settings`，未解锁只显示引导，不白打请求；
 * 2. 目录与传输每 1.5 秒一起轮询，页面销毁/切走/标签页隐藏时清掉定时器。
 */

const POLL_MS = 1500
/** 按应用分页，同一 key 下的版本始终在同一页。 */
const PAGE_SIZE = 50
const settings = ref<RepositorySettings | null>(null)
const settingsLoading = ref(true)
const settingsError = ref('')
const unlocked = computed(() => settings.value?.unlocked === true)

const catalog = ref<CatalogResult | null>(null)
const tasks = ref<TransferView[]>([])
const loading = ref(false)
const listError = ref('')
const refreshing = ref(false)

const sourceFilter = ref('')
const categoryFilter = ref('')
const keyword = ref('')
const page = ref(1)
const pageSize = PAGE_SIZE
let catalogSeq = 0
/** 记住见过的分类：按分类筛选后回包只剩该分类，下拉不能因此丢掉别的选项。 */
const knownCategories = ref<string[]>([])
const showManualForm = ref(false)
const manualSaving = ref(false)
const manualForm = ref({
  source_id: '', app_key: '', name: '', version: '', download_url: '', category: '', description: '',
})
/** 最近一次手动刷新目录的结果，留在页面上方便核对成功/失败条数。 */
const lastRefreshSummary = ref('')
const lastRefreshFailed = ref(false)

const items = computed(() => catalog.value?.items ?? [])
const total = computed(() => catalog.value?.total ?? items.value.length)
const expandedKeys = ref(new Set<string>())
const versionOrder = new Intl.Collator('en', { numeric: true, sensitivity: 'base' })
const groups = computed(() => {
  const byKey = new Map<string, CatalogItem[]>()
  for (const item of items.value) {
    const versions = byKey.get(item.app_key)
    if (versions) versions.push(item)
    else byKey.set(item.app_key, [item])
  }
  return Array.from(byKey, ([key, versions]) => {
    versions.sort((a, b) => versionOrder.compare(b.version, a.version))
    const sourceCount = new Set(versions.map(item => item.source_id)).size
    const versionCount = new Set(versions.map(item => item.version)).size
    return {
      key, versions, first: versions[0], sourceCount, versionCount,
      installed: versions.filter(item => item.installed).length,
      pluginHint: versions.some(item => item.plugin_hint === true),
      expanded: expandedKeys.value.has(key),
    }
  })
})
function entryInfo(item: CatalogItem, versions?: CatalogItem[]) {
  const source = catalog.value?.sources.find(source => source.id === item.source_id)
  return repoInfo(item, itemStatus(item).text, source?.last_ok_at, versions)
}
function itemPathSpace(item: CatalogItem): string {
  return catalogPathInfo(item)?.space || ''
}
function itemPathFolder(item: CatalogItem): string {
  return catalogPathInfo(item)?.folder || ''
}
function itemPathFile(item: CatalogItem): string {
  return catalogPathInfo(item)?.file || ''
}
function itemPathYml(item: CatalogItem): string {
  return catalogPathInfo(item)?.yml || ''
}
function itemPathText(item: CatalogItem): string {
  return catalogPathText(item)
}
function itemDescription(item: CatalogItem): string {
  const text = String(item.description || '').trim()
  if (!text) return ''
  // 文件名规则条目的兜底描述就是相对路径；现在已有专门路径行，避免重复占位。
  if (text.startsWith('钉盘应用包：') && catalogPathInfo(item)) return ''
  return text
}
function toggleVersions(key: string): void {
  if (expandedKeys.value.has(key)) expandedKeys.value.delete(key)
  else expandedKeys.value.add(key)
}
const catalogSummary = computed(() => catalog.value?.version_total != null
  ? `${total.value} 个应用 · ${catalog.value.version_total} 条资源`
  : `共 ${total.value} 项`)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))
const sources = computed(() => {
  const fromCatalog = catalog.value?.sources ?? []
  if (fromCatalog.length) return fromCatalog.map((item) => ({ id: item.id, name: item.name || item.id }))
  return (settings.value?.sources ?? []).map((item) => ({ id: item.id || item.url, name: item.name || item.url }))
})
const categories = computed(() => knownCategories.value)

/* ------------------------------------------------------------ 读取与轮询 */

async function loadSettings(): Promise<void> {
  settingsLoading.value = true
  try {
    settings.value = await getRepositorySettings()
    settingsError.value = ''
  } catch (error) {
    settingsError.value = describeError(error)
  } finally {
    settingsLoading.value = false
  }
}

async function loadCatalog(): Promise<void> {
  if (!unlocked.value) {
    loading.value = false
    return
  }
  const seq = ++catalogSeq
  try {
    const res = await listRepositories({
      q: keyword.value.trim() || undefined,
      category: categoryFilter.value || undefined,
      source_id: sourceFilter.value || undefined,
      page: page.value,
      page_size: pageSize,
      grouped: true,
    })
    if (seq !== catalogSeq) return
    const pages = Math.max(1, Math.ceil((res.total ?? res.items?.length ?? 0) / pageSize))
    if (page.value > pages) {
      page.value = pages
      void loadCatalog()
      return
    }
    catalog.value = res
    if (res.categories) {
      knownCategories.value = res.categories
    } else if (res.items?.length) {
      const merged = new Set(knownCategories.value)
      for (const item of res.items) if (item.category) merged.add(item.category)
      knownCategories.value = [...merged]
    }
    listError.value = ''
    // 后端可能在前端不知情时把仓库重新锁上（例如另一个页面清空了令牌）。
    if (res.unlocked === false) {
      settings.value = settings.value ? { ...settings.value, unlocked: false } : null
      stopPolling()
    }
  } catch (error) {
    if (seq !== catalogSeq) return
    listError.value = describeError(error)
  } finally {
    if (seq === catalogSeq) loading.value = false
  }
}

function goToPage(next: number): void {
  const target = Math.min(totalPages.value, Math.max(1, next))
  if (target === page.value) return
  page.value = target
  loading.value = true
  void loadCatalog()
}

let transferSeq = 0
async function loadTransfers(): Promise<void> {
  if (!unlocked.value) return
  try {
    const seq = ++transferSeq
    const res = await listTransfers()
    if (seq !== transferSeq) return
    tasks.value = res.tasks ?? []
  } catch (error) {
    listError.value = describeError(error)
  }
}

async function refreshAll(): Promise<void> {
  if (!unlocked.value) return
  await Promise.allSettled([loadCatalog(), loadTransfers()])
}

let timer: ReturnType<typeof setInterval> | undefined
let pumping = false
let pausedByTab = false

function stopPolling(): void {
  if (timer !== undefined) {
    clearInterval(timer)
    timer = undefined
  }
}

function startPolling(): void {
  stopPolling()
  timer = setInterval(() => void pollTick(), POLL_MS)
}

async function pollTick(): Promise<void> {
  if (pumping || !unlocked.value) return
  pumping = true
  try {
    await refreshAll()
  } finally {
    pumping = false
  }
}

function onVisibilityChange(): void {
  if (document.hidden) {
    stopPolling()
    return
  }
  if (unlocked.value && !pausedByTab) {
    void refreshAll()
    startPolling()
  }
}

onMounted(async () => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  await loadSettings()
  if (unlocked.value) {
    loading.value = true
    await refreshAll()
    if (!document.hidden) startPolling()
  }
})

onActivated(() => {
  if (!pausedByTab) return // 首次挂载已由 onMounted 启动
  pausedByTab = false
  void loadSettings().then(() => {
    if (unlocked.value) {
      void refreshAll()
      if (!document.hidden) startPolling()
    }
  })
})

onDeactivated(() => {
  pausedByTab = true
  stopPolling()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  stopPolling()
})

/* ------------------------------------------------------------ 动作 */

const pending = ref<string[]>([])

function isPending(key: string): boolean {
  return pending.value.includes(key)
}

async function withPending<T>(key: string, run: () => Promise<T>): Promise<T> {
  pending.value = [...pending.value, key]
  try {
    return await run()
  } finally {
    pending.value = pending.value.filter((item) => item !== key)
  }
}

// 清理未完成的取消项留在任务区，方便重试删除中间文件。
const isHistory = (task: TransferView) => task.state === 'completed' || (task.state === 'canceled' && !task.error && !task.cleanup_pending)
const historyExpanded = ref(false)
const historyTasks = computed(() => tasks.value.filter(isHistory))
const activeTasks = computed(() => tasks.value.filter(task => !isHistory(task)))
const visibleTasks = computed(() => historyExpanded.value ? [...activeTasks.value, ...historyTasks.value] : activeTasks.value)
const historySummary = computed(() => {
  const done = historyTasks.value.filter(task => task.state === 'completed').length
  const canceled = historyTasks.value.length - done
  return [done && `已完成 ${done}`, canceled && `已取消 ${canceled}`].filter(Boolean).join(' · ')
})
async function clearHistory(records: TransferView[]): Promise<void> {
  if (isPending('clear-history') || !records.length) return
  const ids = records.map(task => task.id)
  await withPending('clear-history', async () => {
    try {
      await ElMessageBox.confirm(`清理这 ${ids.length} 条传输记录？下载文件和已安装应用都会保留。`, '清理传输记录', {
        confirmButtonText: '清理记录', cancelButtonText: '取消', type: 'warning',
      })
    } catch { return }
    try {
      const { removed } = await clearTransferHistory(ids)
      await refreshAll()
      if (!historyTasks.value.length) historyExpanded.value = false
      if (removed < ids.length) ElMessage.warning(`已清理 ${removed} 条，其余记录已变化或仍在处理中`)
      else ElMessage.success(`已清理 ${removed} 条传输记录`)
    } catch (error) {
      ElMessage.error(describeError(error))
    }
  })
}

function mergeTask(next: TransferView): void {
  const index = tasks.value.findIndex((item) => item.id === next.id)
  if (index >= 0) tasks.value.splice(index, 1, next)
  else tasks.value = [next, ...tasks.value]
}

function findTask(item: CatalogItem): TransferView | undefined {
  if (item.transfer_id) {
    const byId = tasks.value.find((task) => task.id === item.transfer_id)
    if (byId) return byId
  }
  const candidates = tasks.value.filter(
    (task) =>
      task.source_id === item.source_id && task.app_key === item.app_key && task.version === item.version,
  )
  if (!candidates.length) return undefined
  const alive = candidates
    .filter((task) => task.state !== 'canceled')
    .sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0))
  if (alive.length) return alive[0]
  return candidates.sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0))[0]
}

interface ItemStatusView {
  tone: Tone
  text: string
  task: TransferView | undefined
}

function itemStatus(item: CatalogItem): ItemStatusView {
  if (item.installed) return { tone: 'normal', text: '已安装，可打开', task: findTask(item) }
  const task = findTask(item)
  if (!task) return { tone: 'off', text: '未下载', task: undefined }
  switch (task.state) {
    case 'downloading':
      return { tone: 'tag', text: `下载中 ${Math.round(progressPercent(task))}%`, task }
    case 'queued':
      return { tone: 'warn', text: '排队中', task }
    case 'paused':
      return { tone: 'warn', text: '已暂停', task }
    case 'failed':
      return { tone: 'fault', text: '下载失败', task }
    case 'canceled':
      return { tone: 'off', text: '已取消', task }
    case 'completed':
      return { tone: 'normal', text: '已完成', task }
    default:
      return { tone: 'plain', text: task.state || '未知状态', task }
  }
}

function taskStateText(state: string): string {
  const map: Record<string, string> = {
    queued: '排队中',
    downloading: '下载中',
    paused: '已暂停',
    completed: '已完成',
    failed: '下载失败',
    canceled: '已取消',
  }
  return map[state] ?? state
}

function taskTone(state: string): Tone {
  if (state === 'completed') return 'normal'
  if (state === 'failed') return 'fault'
  if (state === 'paused' || state === 'queued') return 'warn'
  if (state === 'downloading') return 'tag'
  return 'off'
}

function progressPercent(task: TransferView): number {
  if (task.state === 'completed') return 100
  if (!task.total_bytes || task.total_bytes <= 0) return 0
  return Math.min(100, Math.max(0, (task.received_bytes / task.total_bytes) * 100))
}

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value < 0) return '—'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function formatSpeed(bps: number): string {
  if (!Number.isFinite(bps) || bps <= 0) return '0 B/s'
  return `${formatBytes(bps)}/s`
}

function itemKey(item: CatalogItem, action: string): string {
  return `${action}:${item.source_id}:${item.app_key}:${item.version}`
}

function itemTaskState(item: CatalogItem): string {
  return itemStatus(item).task?.state ?? ''
}

function canDownloadItem(item: CatalogItem): boolean {
  if (item.installed) return false
  const state = itemTaskState(item)
  // completed 只是「下载完、马上写入安装登记」的过渡态：等下一轮目录刷新变成 installed，
  // 这里不再给「下载」按钮，避免刚完成又点一次。
  return !state || ['failed', 'canceled'].includes(state)
}

function canPauseItem(item: CatalogItem): boolean {
  return ['downloading', 'queued'].includes(itemTaskState(item))
}

function canResumeItem(item: CatalogItem): boolean {
  return itemTaskState(item) === 'paused'
}

function canCancelItem(item: CatalogItem): boolean {
  return ['downloading', 'queued', 'paused'].includes(itemTaskState(item))
}

function canCleanupItem(item: CatalogItem): boolean {
  const task = findTask(item)
  return !!task && !isHistory(task) && ['failed', 'canceled'].includes(task.state)
}

function itemPending(item: CatalogItem, action: string): boolean {
  const task = itemStatus(item).task
  return task ? isPending(`${task.id}:${action}`) : false
}

function pauseItem(item: CatalogItem): void {
  const task = itemStatus(item).task
  if (task) void onPause(task)
}

function resumeItem(item: CatalogItem): void {
  const task = itemStatus(item).task
  if (task) void onResume(task)
}

function cancelItem(item: CatalogItem): void {
  const task = itemStatus(item).task
  if (task) void onCancel(task)
}

function cleanupItem(item: CatalogItem): void {
  const task = itemStatus(item).task
  if (task) void onCleanup(task)
}

/** 下载确认弹窗：确认前先读插件设置决定「部署并启用」的默认勾选值。 */
const downloadTarget = ref<CatalogItem | null>(null)
const downloadDeploy = ref(true)

async function onDownload(item: CatalogItem): Promise<void> {
  const key = itemKey(item, 'download')
  if (isPending(key)) return
  await withPending(key, async () => {
    // 读失败时 helper 回退 true，保证普通下载不被设置接口故障拦住。
    downloadDeploy.value = await readAutoDeployPluginsPreference()
    downloadTarget.value = item
  })
}

function cancelDownload(): void {
  const target = downloadTarget.value
  if (!target) return
  if (isPending(itemKey(target, 'download'))) return
  downloadTarget.value = null
}

async function confirmDownload(): Promise<void> {
  const item = downloadTarget.value
  if (!item) return
  const key = itemKey(item, 'download')
  await withPending(key, async () => {
    try {
      const task = await startDownload({
        source_id: item.source_id,
        app_key: item.app_key,
        version: item.version,
        name: item.name,
        init_file: item.init_file,
        item_type: item.item_type,
        digest: item.digest,
        deploy_plugins: downloadDeploy.value,
      })
      mergeTask(task)
      downloadTarget.value = null
      ElMessage.success(`已开始下载：${item.name || item.app_key}`)
      void loadTransfers()
    } catch (error) {
      ElMessage.error(describeError(error))
    }
  })
}

async function runTaskAction(
  task: TransferView,
  action: 'pause' | 'resume' | 'cancel' | 'cleanup',
  run: () => Promise<unknown>,
  message: string,
): Promise<void> {
  const key = `${task.id}:${action}`
  await withPending(key, async () => {
    try {
      const result = await run()
      if (result && typeof result === 'object' && 'id' in (result as Record<string, unknown>)) {
        mergeTask(result as TransferView)
      }
      ElMessage.success(message)
      await loadTransfers()
      await loadCatalog()
    } catch (error) {
      ElMessage.error(describeError(error))
    }
  })
}

const onPause = (task: TransferView) =>
  runTaskAction(task, 'pause', () => pauseTransfer(task.id), `已暂停：${task.name || task.app_key}`)

const onResume = (task: TransferView) =>
  runTaskAction(task, 'resume', () => resumeTransfer(task.id), `已继续：${task.name || task.app_key}`)

const onCancel = (task: TransferView) =>
  runTaskAction(task, 'cancel', () => cancelTransfer(task.id), `已取消并清理：${task.name || task.app_key}`)

const onCleanup = (task: TransferView) =>
  runTaskAction(task, 'cleanup', () => cleanupTransfer(task.id), `已清理失败任务：${task.name || task.app_key}`)

/**
 * 打开已安装应用。
 *
 * 目录条目给的是 install_id 与 app_key；打开端点要 app_id，所以先从应用列表按
 * install_id 反查真正的 app_id，避免同名跨源时误开。
 */
async function onOpen(item: CatalogItem): Promise<void> {
  const key = `open:${item.install_id || item.app_key}`
  await withPending(key, async () => {
    try {
      const appId = item.app_id || (await listApps()).apps.find(app => item.install_id && (
        app.active_install_id === item.install_id || app.installs.some(install => install.id === item.install_id)
      ))?.id
      if (!appId || !item.install_id) {
        ElMessage.warning('这个版本的安装记录已变化，请刷新后再试')
        await loadCatalog()
        return
      }
      const result = await openApp(appId, { install_id: item.install_id })
      ElMessage.success(result.path ? `已打开：${result.path}` : '已打开应用')
    } catch (error) {
      ElMessage.error(describeError(error))
    }
  })
}

async function onRefresh(): Promise<void> {
  if (!unlocked.value || refreshing.value) return
  refreshing.value = true
  try {
    const result = await refreshRepositories(sourceFilter.value || undefined)
    const list = result.refreshed ?? []
    const failed = list.filter((item) => !item.ok)
    const succeeded = list.filter((item) => item.ok)
    const totalCount = succeeded.reduce((sum, item) => sum + (Number(item.count) || 0), 0)
    const nameById = new Map(sources.value.map((source) => [source.id, source.name || source.id]))
    const failures = failed.map(
      (item) => `${nameById.get(item.source_id) || item.source_id}：${item.error || '连接失败'}`,
    )
    const summary = failures.length
      ? `已刷新 ${list.length} 个资源源：成功 ${succeeded.length} 个源（共 ${totalCount} 条），失败 ${failed.length} 个源（${failures.join('；')}）`
      : `已刷新 ${list.length} 个资源源：成功 ${succeeded.length} 个源，失败 0 个源，共 ${totalCount} 条`
    lastRefreshSummary.value = summary
    lastRefreshFailed.value = failed.length > 0
    if (failed.length) ElMessage.warning(summary)
    else ElMessage.success(summary)
    await loadCatalog()
    await loadTransfers()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    refreshing.value = false
  }
}

const manualSources = computed(() => (settings.value?.sources ?? []).filter(
  (source) => source.id && source.enabled && /^https?:\/\//i.test(source.url),
))

function openManualForm(): void {
  showManualForm.value = !showManualForm.value
  if (showManualForm.value && !manualForm.value.source_id) {
    const first = manualSources.value[0]
    if (first?.id) manualForm.value.source_id = first.id
  }
}

function sourceUrlOf(sourceId: string): string {
  const matched = (settings.value?.sources ?? []).find(
    (source) => (source.id || source.url) === sourceId,
  )
  return matched?.url?.trim() || ''
}

/**
 * 手动条目只登记「与所选资源源同源的 ZIP 直链」：
 * 远端源本身是什么协议/主机/端口，包地址就必须在同一来源下，防止把任意外链挂进目录。
 */
function manualUrlError(sourceId: string, rawUrl: string): string {
  let url: URL
  try {
    url = new URL(rawUrl)
  } catch {
    return '下载地址必须是完整的 HTTP(S) URL'
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    return '下载地址必须是 HTTP(S) URL'
  }
  if (!url.pathname.toLowerCase().endsWith('.zip')) {
    return '手动条目只支持 ZIP 包直链（地址路径需以 .zip 结尾）'
  }
  const sourceUrl = sourceUrlOf(sourceId)
  if (url.username || url.password) return '下载地址不能包含用户名或密码'
  try {
    if (new URL(sourceUrl).origin !== url.origin) return '请选择与仓库同源的 ZIP 直链'
  } catch {
    return '请选择有效的 HTTP(S) 仓库'
  }
  return ''
}

async function submitManualItem(): Promise<void> {
  const form = manualForm.value
  if (
    !form.source_id ||
    !form.app_key.trim() ||
    !form.version.trim() ||
    !form.download_url.trim()
  ) {
    ElMessage.warning('请选择来源，并填写标识、版本和完整下载地址')
    return
  }
  const urlError = manualUrlError(form.source_id, form.download_url.trim())
  if (urlError) {
    ElMessage.warning(urlError)
    return
  }
  const appKey = form.app_key.trim()
  const version = form.version.trim()
  const conflict = items.value.find(
    (item) =>
      !item.manual &&
      item.source_id === form.source_id &&
      item.app_key === appKey &&
      item.version === version,
  )
  if (conflict) {
    ElMessage.warning('该版本已由资源源提供，手动条目不能覆盖远端条目')
    return
  }
  manualSaving.value = true
  try {
    await addRepositoryItem({
      source_id: form.source_id,
      app_key: appKey,
      name: form.name.trim() || appKey,
      version,
      download_url: form.download_url.trim(),
      category: form.category.trim() || undefined,
      description: form.description.trim() || undefined,
    })
    ElMessage.success('已添加仓库条目（仅登记本机手动条目，不覆盖远端目录）')
    if (form.category.trim()) {
      const merged = new Set(knownCategories.value)
      merged.add(form.category.trim())
      knownCategories.value = [...merged]
    }
    manualForm.value = {
      source_id: form.source_id,
      app_key: '',
      name: '',
      version: '',
      download_url: '',
      category: '',
      description: '',
    }
    showManualForm.value = false
    sourceFilter.value = form.source_id
    categoryFilter.value = ''
    keyword.value = appKey
    page.value = 1
    await loadCatalog()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    manualSaving.value = false
  }
}

async function onRemoveManual(item: CatalogItem): Promise<void> {
  if (!item.manual) {
    ElMessage.warning('只能移除手动登记的条目')
    return
  }
  try {
    await ElMessageBox.confirm(
      `移除手动条目「${item.name || item.app_key} ${item.version}」？只删除本机登记记录，不影响远端目录和已安装应用。`,
      '移除手动条目',
      { type: 'warning', confirmButtonText: '移除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  await withPending(itemKey(item, 'remove'), async () => {
    try {
      await removeRepositoryItem({
        source_id: item.source_id,
        app_key: item.app_key,
        version: item.version,
      })
      ElMessage.success('已移除手动条目')
      await loadCatalog()
    } catch (error) {
      ElMessage.error(describeError(error))
    }
  })
}

function applyFilters(): void {
  page.value = 1
  loading.value = true
  void loadCatalog()
}
</script>

<template>
  <div class="page">
    <PageHead
      title="仓库"
      sub="从已配置的资源源检索、下载并安装应用；下载完成后可直接打开"
    >
      <template #actions>
        <a class="btn repo-dingtalk-entry" href="#/settings?tab=apphub-apps&sub=dingtalk">
          <Icon name="users" :size="14" />钉钉授权
        </a>
        <a class="btn btn-primary repo-add-repo" href="#/settings?tab=apphub-apps&addRepo=1">
          <Icon name="plus" :size="14" />添加仓库
        </a>
        <button
          class="btn repo-refresh-directory"
          type="button"
          :disabled="!unlocked || refreshing"
          @click="onRefresh"
        >
          <Icon name="refresh" :size="14" />{{ refreshing ? '刷新中…' : '刷新目录' }}
        </button>
      </template>
    </PageHead>

    <div v-if="settingsError" class="finding bad">
      <Icon name="alert" :size="14" />读取仓库配置失败：{{ settingsError }}
    </div>

    <div v-if="settingsLoading && !settings" class="empty">正在读取仓库配置…</div>

    <!-- 未解锁：只给引导，不渲染目录与传输区（后端也会拒绝那些接口）。 -->
    <div v-else-if="settings && !unlocked" class="empty repo-locked">
      <div class="empty-title">仓库未解锁</div>
      <p class="repo-locked-note">
        请在设置里至少配置一个启用的资源源（appbox / native），或在「钉钉授权」里添加钉盘空间作为仓库源。
        私有源需要读令牌，公开源勾选“公开源（免令牌）”后可直接使用。
      </p>
      <a class="btn btn-primary repo-locked-settings" href="#/settings?tab=apphub-apps&addRepo=1">
        <Icon name="gear" :size="14" />去设置并添加仓库
      </a>
    </div>

    <div v-else-if="unlocked" class="stack">
      <Card
        title="手动添加仓库条目"
        note="仅支持与所选资源源同源的 ZIP 直链；只在本机登记，不覆盖远端目录"
        class="repo-manual-card"
      >
        <div class="repo-manual-actions">
          <p class="dim">
            <template v-if="manualSources.length">填写应用标识、版本和 ZIP 直链。名称可留空，默认使用应用标识。</template>
            <template v-else>请先启用 HTTP(S) 仓库；钉盘源请在「钉钉授权」中选择空间后刷新目录。</template>
          </p>
          <button class="btn repo-manual-toggle" :disabled="!manualSources.length" type="button" @click="openManualForm">
            <Icon name="plus" :size="14" />{{ showManualForm ? '收起表单' : '添加直链条目' }}
          </button>
        </div>
        <div v-if="showManualForm" class="repo-manual-form">
          <label class="field"><span class="field-label">资源源</span><select v-model="manualForm.source_id" class="select" aria-label="手动条目资源源"><option value="">请选择</option><option v-for="source in manualSources" :key="source.id" :value="source.id">{{ source.name }}</option></select></label>
          <label class="field"><span class="field-label">应用标识</span><input v-model="manualForm.app_key" class="input" aria-label="手动条目应用标识" placeholder="例如 DemoApp" /></label>
          <label class="field"><span class="field-label">显示名称</span><input v-model="manualForm.name" class="input" aria-label="手动条目名称" placeholder="可留空，默认使用应用标识" /></label>
          <label class="field"><span class="field-label">版本</span><input v-model="manualForm.version" class="input" aria-label="手动条目版本" placeholder="例如 3.1.20" /></label>
          <label class="field repo-manual-url"><span class="field-label">直链下载地址</span><input v-model="manualForm.download_url" class="input mono" aria-label="手动条目下载地址" placeholder="https://example/app.zip" /></label>
          <label class="field"><span class="field-label">分类</span><input v-model="manualForm.category" class="input" aria-label="手动条目分类" placeholder="可选" /></label>
          <div class="repo-manual-submit"><button class="btn btn-primary repo-manual-save" type="button" :disabled="manualSaving" @click="submitManualItem">{{ manualSaving ? '保存中…' : '保存条目' }}</button></div>
          <p class="dim repo-manual-hint">
            仅支持 HTTP(S) 且与所选资源源同源（协议、主机、端口一致）的 .zip 直链；手动条目不会覆盖远端同名版本。
          </p>
        </div>
      </Card>

      <div class="repo-toolbar">
        <label class="field">
          <span class="field-label">资源源</span>
          <select
            v-model="sourceFilter"
            class="select"
            aria-label="按资源源筛选"
            @change="applyFilters"
          >
            <option value="">全部来源</option>
            <option v-for="source in sources" :key="source.id" :value="source.id">
              {{ source.name }}
            </option>
          </select>
        </label>
        <label class="field">
          <span class="field-label">分类</span>
          <select
            v-model="categoryFilter"
            class="select"
            aria-label="按分类筛选"
            @change="applyFilters"
          >
            <option value="">全部分类</option>
            <option v-for="category in categories" :key="category" :value="category">
              {{ category }}
            </option>
          </select>
        </label>
        <label class="field repo-keyword">
          <span class="field-label">关键词</span>
          <input
            v-model="keyword"
            class="input"
            type="search"
            aria-label="按关键词搜索仓库"
            placeholder="应用名称、标识或描述"
            @keyup.enter="applyFilters"
            @change="applyFilters"
          />
        </label>
        <button class="btn" type="button" :disabled="loading" @click="applyFilters">
          <Icon name="search" :size="14" />查询
        </button>
      </div>

      <div v-if="listError" class="finding bad">
        <Icon name="alert" :size="14" />最近一次读取失败：{{ listError }}
      </div>
      <div
        v-if="lastRefreshSummary"
        class="finding repo-refresh-banner"
        :class="{ bad: lastRefreshFailed }"
        data-testid="repo-refresh-summary"
      >
        <Icon :name="lastRefreshFailed ? 'alert' : 'info'" :size="14" />{{ lastRefreshSummary }}
      </div>

      <!-- 传输任务放在目录上面：清单几十上百行时，下载进度不用滚到页底才看得到。 -->
      <Card
        title="传输任务"
        :note="activeTasks.length ? `${activeTasks.length} 条待处理` : undefined"
        flush
        class="repo-tasks-card"
      >
        <template v-if="historyTasks.length" #head>
          <div class="repo-history-actions">
            <button type="button" class="btn btn-text repo-history-toggle" :aria-expanded="historyExpanded"
              @click="historyExpanded = !historyExpanded">
              {{ historyExpanded ? '▾' : '▸' }} {{ historySummary }}
            </button>
            <button type="button" class="btn repo-history-clear" :disabled="isPending('clear-history')"
              @click="clearHistory(historyTasks)">清理记录</button>
          </div>
        </template>
        <div v-if="!tasks.length" class="empty">
          还没有传输任务。在下面的目录里点「下载」后，进度会显示在这里。
        </div>
        <div v-else-if="visibleTasks.length" class="repo-tasks">
          <div
            v-for="task in visibleTasks"
            :key="task.id"
            class="repo-task"
            :data-task-id="task.id"
          >
            <div class="repo-task-head">
              <span class="repo-task-name">{{ task.name || task.app_key }}</span>
              <span class="mono dim">{{ task.version }}</span>
              <StatusPill :tone="taskTone(task.state)" :text="taskStateText(task.state)" />
              <span class="repo-task-actions">
                <button
                  v-if="['downloading', 'queued'].includes(task.state)"
                  class="btn repo-pause repo-task-pause"
                  type="button"
                  :disabled="isPending(`${task.id}:pause`)"
                  @click="onPause(task)"
                >
                  暂停
                </button>
                <button
                  v-if="task.state === 'paused'"
                  class="btn repo-resume repo-task-resume"
                  type="button"
                  :disabled="isPending(`${task.id}:resume`)"
                  @click="onResume(task)"
                >
                  继续
                </button>
                <button
                  v-if="['downloading', 'queued', 'paused'].includes(task.state)"
                  class="btn btn-text repo-cancel repo-task-cancel"
                  type="button"
                  :disabled="isPending(`${task.id}:cancel`)"
                  @click="onCancel(task)"
                >
                  取消
                </button>
                <button
                  v-if="isHistory(task)" class="btn btn-text repo-history-remove" type="button"
                  :disabled="isPending('clear-history')" @click="clearHistory([task])"
                >清理此条</button>
                <button
                  v-else-if="['failed', 'canceled'].includes(task.state)"
                  class="btn btn-text repo-cleanup repo-task-cleanup"
                  type="button"
                  :disabled="isPending(`${task.id}:cleanup`)"
                  @click="onCleanup(task)"
                >
                  清理中间文件
                </button>
              </span>
            </div>

            <div class="bar repo-progress" :class="{ fault: task.state === 'failed' }">
              <i :style="{ width: `${progressPercent(task)}%` }"></i>
            </div>

            <div class="repo-task-meta">
              <span>已收 <b>{{ formatBytes(task.received_bytes) }}</b> / 总量 <b>{{ task.total_bytes > 0 ? formatBytes(task.total_bytes) : '未知' }}</b></span>
              <span>速度 <b>{{ formatSpeed(task.speed_bps) }}</b></span>
              <span v-if="task.updated_at">更新于 {{ formatClock(task.updated_at) }}</span>
            </div>

            <div v-if="task.cleanup_pending && !task.error" class="repo-task-error">取消后仍有中间文件待清理</div>
            <div v-if="task.error" class="repo-task-error">
              <Icon name="alert" :size="13" />{{ task.error }}
            </div>
            <PluginDeployStatus
              v-if="task.plugin_deploy"
              :deploy="task.plugin_deploy"
              :install-id="task.install_id"
              class="repo-task-plugin"
              @changed="refreshAll"
            />
          </div>
        </div>
      </Card>

      <Card
        title="资源目录"
        :note="`${catalogSummary}${total > pageSize ? ` · 第 ${page} / ${totalPages} 页` : ''}`"
        flush
        class="repo-catalog-card"
      >
        <div v-if="loading && !catalog" class="empty">正在加载资源目录…</div>
        <div v-else-if="!items.length" class="empty">
          <div class="empty-title">目录里没有匹配的应用</div>
          换个关键词或分类，或者点右上角「刷新目录」让后端重新拉取资源源。
        </div>
        <table v-else class="table repo-table">
          <thead>
            <tr>
              <th>来源</th>
              <th>名称</th>
              <th>版本</th>
              <th>分类</th>
              <th>大小</th>
              <th>状态</th>
              <th class="actions">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="group in groups" :key="group.key">
            <tr v-if="group.versions.length > 1" class="repo-group" :data-group-key="group.key">
              <td>{{ group.sourceCount > 1 ? `${group.sourceCount} 个来源` : group.first.source_name || group.first.source_id }}</td>
              <td>
                <AppEntry :info="entryInfo(group.first, group.versions)">
                <div class="repo-entry-text">
                <button type="button" class="btn btn-text repo-toggle-versions" :aria-expanded="group.expanded"
                  @click="toggleVersions(group.key)">
                  {{ group.expanded ? '▾' : '▸' }} {{ group.first.name || group.key }}
                </button>
                <StatusPill
                  v-if="group.pluginHint"
                  class="repo-plugin-hint"
                  tone="tag"
                  text="含插件"
                />
                <div v-if="group.first.name && group.first.name !== group.key" class="repo-desc">{{ group.key }}</div>
                </div>
                </AppEntry>
              </td>
              <td>{{ group.versionCount }} 个版本</td>
              <td>{{ group.first.category || '—' }}</td>
              <td class="num">—</td>
              <td><StatusPill :tone="group.installed ? 'normal' : 'off'"
                :text="group.installed ? `已安装 ${group.installed} 项` : '未安装'" /></td>
              <td class="actions">
                <button type="button" class="btn repo-group-action" :aria-expanded="group.expanded"
                  @click="toggleVersions(group.key)">{{ group.expanded ? '收起' : '查看版本' }}</button>
              </td>
            </tr>
            <tr
              v-for="item in group.expanded || group.versions.length === 1 ? group.versions : []"
              :key="JSON.stringify([item.source_id, item.app_key, item.version])"
              :class="{ 'repo-child': group.versions.length > 1 }"
              :data-version="item.version"
              :data-app-key="item.app_key"
            >
              <td>{{ item.source_name || item.source_id }}</td>
              <td>
                <AppEntry :info="entryInfo(item)">
                <div class="repo-entry-text">
                <div class="repo-name">
                  {{ item.name || item.app_key }}
                  <StatusPill
                    v-if="item.plugin_hint === true"
                    class="repo-plugin-hint"
                    tone="tag"
                    text="含插件"
                  />
                  <span v-if="item.manual" class="repo-manual-tag">手动</span>
                </div>
                <div v-if="itemPathText(item)" class="repo-path" :title="itemPathText(item)">
                  <Icon name="folder" :size="12" />
                  <span class="repo-path-label">钉盘路径</span>
                  <span class="repo-path-sep">：</span>
                  <template v-if="itemPathSpace(item)">
                    <span class="repo-path-space">{{ itemPathSpace(item) }}</span>
                  </template>
                  <template v-if="itemPathFolder(item)">
                    <span v-if="itemPathSpace(item)" class="repo-path-sep"> / </span>
                    <span class="repo-path-folder">{{ itemPathFolder(item) }}</span>
                  </template>
                  <template v-if="itemPathFile(item)">
                    <span v-if="itemPathSpace(item) || itemPathFolder(item)" class="repo-path-sep"> / </span>
                    <span class="repo-path-file">{{ itemPathFile(item) }}</span>
                  </template>
                </div>
                <div v-if="itemPathYml(item)" class="repo-path-meta">
                  AppItem 描述：{{ itemPathYml(item) }}（优先于文件名规则）
                </div>
                <div v-if="itemDescription(item)" class="repo-desc">
                  {{ itemDescription(item) }}
                </div>
                </div>
                </AppEntry>
              </td>
              <td class="mono">{{ item.version || '—' }}</td>
              <td>{{ item.category || '—' }}</td>
              <td class="num">{{ item.size_text || '—' }}</td>
              <td>
                <StatusPill
                  :tone="itemStatus(item).tone"
                  :text="itemStatus(item).text"
                />
              </td>
              <td class="actions">
                <!-- 已安装：直接打开 -->
                <button
                  v-if="item.installed"
                  class="btn btn-primary repo-open"
                  type="button"
                  :disabled="isPending(`open:${item.install_id || item.app_key}`)"
                  @click="onOpen(item)"
                >
                  <Icon name="play" :size="14" />打开
                </button>
                <template v-else>
                  <button
                    v-if="canDownloadItem(item)"
                    class="btn btn-primary repo-download"
                    type="button"
                    :disabled="isPending(itemKey(item, 'download'))"
                    @click="onDownload(item)"
                  >
                    <Icon name="download" :size="14" />下载
                  </button>
                  <button
                    v-if="canPauseItem(item)"
                    class="btn repo-pause repo-row-pause"
                    type="button"
                    :disabled="itemPending(item, 'pause')"
                    @click="pauseItem(item)"
                  >
                    暂停
                  </button>
                  <button
                    v-if="canResumeItem(item)"
                    class="btn repo-resume repo-row-resume"
                    type="button"
                    :disabled="itemPending(item, 'resume')"
                    @click="resumeItem(item)"
                  >
                    继续
                  </button>
                  <button
                    v-if="canCancelItem(item)"
                    class="btn btn-text repo-cancel repo-row-cancel"
                    type="button"
                    :disabled="itemPending(item, 'cancel')"
                    @click="cancelItem(item)"
                  >
                    取消
                  </button>
                  <button
                    v-if="canCleanupItem(item)"
                    class="btn btn-text repo-cleanup repo-row-cleanup"
                    type="button"
                    :disabled="itemPending(item, 'cleanup')"
                    @click="cleanupItem(item)"
                  >
                    清理中间文件
                  </button>
                </template>
                <button
                  v-if="item.manual"
                  class="btn btn-text repo-remove-manual"
                  type="button"
                  :disabled="isPending(itemKey(item, 'remove'))"
                  @click="onRemoveManual(item)"
                >
                  移除手动
                </button>
              </td>
            </tr>
            </template>
          </tbody>
        </table>
        <div v-if="total > pageSize" class="repo-pager" data-testid="repo-pager">
          <span class="dim repo-page-info">第 {{ page }} / {{ totalPages }} 页（{{ catalogSummary }}）</span>
          <span class="repo-page-actions">
            <button
              class="btn repo-prev-page"
              type="button"
              :disabled="loading || page <= 1"
              @click="goToPage(page - 1)"
            >
              上一页
            </button>
            <button
              class="btn repo-next-page"
              type="button"
              :disabled="loading || page >= totalPages"
              @click="goToPage(page + 1)"
            >
              下一页
            </button>
          </span>
        </div>
      </Card>
    </div>

    <!-- 下载确认：D-02，明示包内插件并让用户决定是否部署并启用 -->
    <div v-if="downloadTarget" class="modal-mask" @click.self="cancelDownload">
      <div class="modal repo-download-modal" role="dialog" aria-modal="true" aria-label="下载确认">
        <div class="modal-head">
          <Icon name="download" :size="18" />
          <div>
            <h3>下载确认</h3>
            <div class="modal-note">
              {{ downloadTarget.name || downloadTarget.app_key }} · {{ downloadTarget.version }}
            </div>
          </div>
          <button
            class="icon-btn"
            type="button"
            style="margin-left: auto"
            aria-label="关闭下载确认"
            @click="cancelDownload"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div v-if="itemPathText(downloadTarget)" class="repo-download-path">
          <Icon name="folder" :size="13" />
          <span class="repo-download-path-label">钉盘路径</span>
          <span class="repo-download-path-value">{{ itemPathText(downloadTarget) }}</span>
        </div>
        <div
          v-if="itemPathYml(downloadTarget)"
          class="repo-download-path repo-download-path-secondary"
        >
          <Icon name="list" :size="13" />
          <span class="repo-download-path-label">AppItem 描述</span>
          <span class="repo-download-path-value">
            {{ itemPathYml(downloadTarget) }}（优先于文件名规则）
          </span>
        </div>

        <div v-if="downloadTarget.plugin_hint === true" class="finding repo-download-plugin-hint">
          <Icon name="chip" :size="14" />该安装包在仓库目录中标记为含 apphub 插件
        </div>

        <label class="repo-download-deploy">
          <input v-model="downloadDeploy" class="repo-download-deploy-check" type="checkbox" />
          <span>下载后部署并启用包内 apphub 插件</span>
        </label>
        <p class="dim repo-download-hint">
          仅当包内显式声明 apphub.yaml plugins 或根 manifest.json 带 format: apphub-plugin 时生效
        </p>

        <div class="repo-download-actions">
          <button
            class="btn repo-download-cancel"
            type="button"
            :disabled="isPending(itemKey(downloadTarget, 'download'))"
            @click="cancelDownload"
          >
            取消
          </button>
          <button
            class="btn btn-primary repo-download-confirm"
            type="button"
            :disabled="isPending(itemKey(downloadTarget, 'download'))"
            @click="confirmDownload"
          >
            {{ isPending(itemKey(downloadTarget, 'download')) ? '下载中…' : '确认下载' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.repo-manual-actions { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.repo-manual-actions p { margin: 0; }
.repo-manual-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-top: 16px; }
.repo-manual-url { grid-column: span 2; }
.repo-manual-submit { display: flex; align-items: end; }
.repo-manual-hint { grid-column: 1 / -1; margin: 0; font-size: 11.5px; line-height: 1.6; }
@media (max-width: 700px) { .repo-manual-url { grid-column: auto; } }
.repo-locked {
  max-width: 560px;
  margin: 48px auto;
}

.repo-locked-note {
  margin: 6px 0 14px;
  color: var(--muted);
  line-height: 1.7;
}

.repo-toolbar {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  flex-wrap: wrap;
}

.repo-toolbar .field {
  min-width: 160px;
}

.repo-toolbar .repo-keyword {
  flex: 1;
  min-width: 200px;
}

.repo-table td {
  vertical-align: middle;
}

.repo-name {
  font-weight: 500;
  color: var(--text);
}

.repo-name .repo-plugin-hint {
  margin-left: 2px;
}

.repo-plugin-hint {
  font-size: 10.5px;
}

.repo-manual-tag {
  margin-left: 6px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 10.5px;
  font-weight: 500;
}

.repo-pager {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px var(--card-pad);
  border-top: 1px solid var(--rule);
}

.repo-page-actions {
  display: inline-flex;
  gap: 6px;
}

.repo-refresh-banner {
  margin: 0;
}

.repo-desc {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--faint);
  max-width: 320px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.repo-path {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 2px 4px;
  margin-top: 4px;
  max-width: 560px;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--muted);
  white-space: normal;
  overflow-wrap: anywhere;
}

.repo-path > svg {
  flex: none;
  margin-top: 2px;
}

.repo-path-label,
.repo-path-sep {
  color: var(--faint);
}

.repo-path-space,
.repo-path-folder {
  color: var(--text);
}

.repo-path-file {
  color: var(--accent);
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
}

.repo-path-meta {
  margin-top: 2px;
  max-width: 560px;
  font-size: 11px;
  color: var(--faint);
  white-space: normal;
  overflow-wrap: anywhere;
}

.repo-table .actions .btn + .btn {
  margin-left: 6px;
}

.repo-history-actions { display: flex; margin-left: auto; align-items: center; gap: 10px; }
.repo-toggle-versions { font-size: inherit; font-weight: 600; padding-left: 0; }
.repo-child { background: var(--accent-soft); }
.repo-child .entry-trigger { padding-left: 18px; }
.repo-entry-text { min-width: 0; overflow-wrap: anywhere; }
.repo-tasks {
  display: flex;
  flex-direction: column;
}

.repo-task {
  padding: 12px var(--card-pad);
  border-top: 1px solid var(--rule);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.repo-task:first-child {
  border-top: 0;
}

.repo-task-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.repo-task-name {
  font-weight: 500;
  color: var(--text);
}

.repo-task-actions {
  margin-left: auto;
  display: inline-flex;
  gap: 6px;
  align-items: center;
}

.repo-progress {
  height: 6px;
}

.repo-task-meta {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
  font-size: 11.5px;
  color: var(--muted);
}

.repo-task-meta b {
  color: var(--text);
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.repo-task-error {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  font-size: 11.5px;
  color: var(--fault-ink);
}

.repo-task-plugin {
  padding-top: 2px;
}

.repo-download-modal {
  width: min(520px, calc(100vw - 32px));
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.repo-download-path {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid var(--rule);
  border-radius: var(--r-control);
  background: var(--raised);
  font-size: 12px;
  line-height: 1.55;
  white-space: normal;
  overflow-wrap: anywhere;
}

.repo-download-path > svg {
  flex: none;
  margin-top: 2px;
  color: var(--muted);
}

.repo-download-path-label {
  flex: none;
  color: var(--muted);
}

.repo-download-path-value {
  min-width: 0;
  color: var(--text);
}

.repo-download-path-secondary {
  background: transparent;
  border-style: dashed;
  color: var(--muted);
}

.repo-download-plugin-hint {
  margin: 0;
}

.repo-download-deploy {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: var(--text);
  cursor: pointer;
}

.repo-download-hint {
  margin: -4px 0 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--faint);
}

.repo-download-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding-top: 4px;
  border-top: 1px solid var(--rule);
}
</style>
