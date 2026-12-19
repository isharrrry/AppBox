<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, reactive, ref, watchEffect } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  ApiError,
  Card,
  Icon,
  PLUGIN_CTX_KEY,
  PageHead,
  StatusPill,
  describeError,
  formatPorts,
  formatRelative,
  type PluginCtx,
  type PluginSearchHit,
} from '@apphub/sdk'
import AppDialog from './AppDialog.vue'
import LogDrawer from './LogDrawer.vue'
import type {
  GroupActionResult,
  ListenPort,
  Service,
  ServiceDef,
  ServiceLegend,
  ServiceMode,
} from './api/services'
import {
  CODE_PORT_IN_USE,
  LEGEND_MAX_BYTES,
  addLegend,
  createService,
  deleteLegend,
  deleteService,
  detectEntry,
  exportServices,
  focusService,
  groupAction,
  importServices,
  legendObjectUrl,
  listAdminServices,
  localIconUrl,
  pickLocalPath,
  serviceIconUrl,
  updateService,
  type DetectResult,
  type RestartRequired,
} from './api/services'
import { getApp } from './api/apps-mini'
import { removeDeployment } from './api/deployments-mini'
import { ICON_CHOICES, ICON_CUSTOM, iconLabel, isBuiltinIcon } from './lib/icon-labels'
import {
  NEW_MODE_KEY,
  blankDraft,
  canFocus,
  canOpenUrl,
  canRestart,
  canStart,
  canStop,
  canSwitchMode,
  changePayload,
  createPayload,
  draftFromDef,
  draftFromService,
  groupCanStart,
  groupCanStop,
  groupServices,
  isWatching,
  statusLabel,
  statusTone,
  watchView,
  type ServiceDraft,
} from './lib/status'
import {
  changeMode,
  isPending,
  labelOf,
  refreshCatalog,
  restartService,
  runTick,
  startService,
  state,
  stopService,
  toggleWatchdog,
  startPolling,
  stopPolling,
} from './store/console'

const groups = computed(() => groupServices(state.services))
const runningCount = computed(() => state.services.filter((item) => item.status === 'running').length)
/** 只数「真在值守」的：开关开着但被手动停止压住的条目不会自动拉起，算进去就虚报。 */
const watchedCount = computed(() => state.services.filter((item) => isWatching(item)).length)

/* ------------------------------------------------------------ 全局搜索源 */

/**
 * 向壳注册服务/分组搜索源（§6.1）：全局搜索框聚合各插件 provider，不再由壳硬编码
 * `/api/services`。锚点沿用旧壳约定——条目名（`.svc-name`）与分组卡标题。
 */
const pluginCtx = inject(PLUGIN_CTX_KEY, null) as PluginCtx | null
let unregisterSearch: (() => void) | null = null

function registerServiceSearch(): void {
  if (!pluginCtx || unregisterSearch) return
  unregisterSearch = pluginCtx.search.register((query: string): PluginSearchHit[] => {
    const q = String(query || '').trim().toLowerCase()
    if (!q) return []
    const hits: PluginSearchHit[] = []
    for (const service of state.services) {
      const haystack = [service.id, service.label, service.group, service.note].join('\n').toLowerCase()
      if (!haystack.includes(q)) continue
      hits.push({
        key: `service:${service.id}`,
        kind: 'service',
        title: service.label,
        hint: `${service.group || '未分组'} · ${statusLabel(service.status)}`,
        path: '/',
        anchor: service.label,
        score: 60,
      })
    }
    for (const group of groups.value) {
      if (!group.name.toLowerCase().includes(q)) continue
      hits.push({
        key: `group:${group.name}`,
        kind: 'group',
        title: group.name,
        hint: `${group.items.length} 个条目`,
        path: '/',
        anchor: group.name,
        score: 50,
      })
    }
    return hits
  })
}

/** 行内「多久之前」用同一个基准，否则同屏十几行会各算各的。 */
const nowSeconds = () => Math.floor(Date.now() / 1000)

/** 模板里要读三次（pill / 值守列文字 / title 提示），包一层省得每处都 import 纯函数。 */
const watchOf = (service: Service) => watchView(service)

const modeOf = (service: Service) => service.modes.find((item) => item.key === service.mode)

function modeTitle(service: Service): string {
  const mode = modeOf(service)
  if (!mode) return '当前启动方式'
  return `${mode.cmd}（工作目录 ${mode.cwd}）`
}

function portTitle(port: ListenPort): string {
  const base = `${port.port} 监听在 ${port.address || '0.0.0.0'} · PID ${port.pid} · ${port.process_name || '未知进程'}`
  return port.ours ? `${base}（本控制台拉起的）` : `${base}（端口被别的进程占）`
}

/* ------------------------------------------------------------ 动作 */

async function onStart(service: Service) {
  try {
    await startService(service.id)
    ElMessage.success(`${service.label}：已拉起（${service.mode_label}）`)
  } catch (error) {
    // 端口被别人占是启动时最常见的一次失败。后端已明确拒了 6006，
    // 这里给「确认是残留进程就强制起」一条路，而不是让人去改清单绕开。
    if (error instanceof ApiError && error.code === CODE_PORT_IN_USE) {
      try {
        await ElMessageBox.confirm(`${error.message}。确认是遗留进程、要强制启动吗？`, '端口被占用', {
          type: 'warning',
          confirmButtonText: '强制启动',
          cancelButtonText: '取消',
        })
      } catch {
        return
      }
      try {
        await startService(service.id, { force: true })
        ElMessage.success(`${service.label}：已强制拉起`)
      } catch (inner) {
        ElMessage.error(describeError(inner))
      }
      return
    }
    ElMessage.error(describeError(error))
  }
}

async function onStop(service: Service) {
  try {
    await stopService(service.id)
    ElMessage.success(`${service.label}：已停止`)
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

async function onRestart(service: Service) {
  try {
    await restartService(service.id)
    ElMessage.success(`${service.label}：已重启`)
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

async function onMode(service: Service, event: Event) {
  const select = event.target as HTMLSelectElement
  const next = select.value
  if (next === service.mode) return
  try {
    await changeMode(service.id, next)
    const label = service.modes.find((item) => item.key === next)?.label ?? next
    ElMessage.success(`${service.label}：下次启动用「${label}」`)
  } catch (error) {
    // 失败必须把下拉弹回去，否则界面显示的是「没生效的选择」。
    select.value = service.mode
    ElMessage.error(describeError(error))
  }
}

async function onWatch(service: Service, value: string | number | boolean) {
  const enabled = Boolean(value)
  try {
    await toggleWatchdog(service.id, enabled)
    ElMessage.success(`${service.label}：${enabled ? '已开启值守' : '已关闭值守'}`)
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

async function onTick() {
  try {
    const result = await runTick()
    if (result.busy) ElMessage.info('上一轮检查还没结束，本轮已跳过')
    else {
      const changed = result.changed.length
      const restart = result.watchdog.length
      ElMessage.success(`已检查：状态变化 ${changed} · 值守补拉 ${restart} · 失败 ${result.errors.length}`)
    }
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

/* ------------------------------------------------------------ 应用托管服务：解绑 */

/**
 * 服务条目由应用部署清单托管时的解绑入口。
 *
 * 契约里 `ServiceSpec` 只保证带 `managed_by_app`；包内服务 id 由全局 id
 * `app-<app_id>-<bundle_service_id>` 反推，安装 id 则从应用当前安装取（后端若直接给了
 * `managed_by_install_id` / `managed_bundle_service_id`，优先用后端字段）。
 */
const unbinding = reactive(new Set<string>())

function managedBundleServiceId(service: Service): string {
  if (service.managed_bundle_service_id) return service.managed_bundle_service_id
  const appId = service.managed_by_app || ''
  const prefix = `app-${appId}-`
  if (appId && service.id.startsWith(prefix)) return service.id.slice(prefix.length)
  return ''
}

async function onUnbindService(service: Service): Promise<void> {
  const appId = service.managed_by_app || ''
  const bundleId = managedBundleServiceId(service)
  if (!appId || !bundleId) {
    ElMessage.error('这条托管服务缺少应用或包内服务标识，无法解绑')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定解绑「${service.label}」？如果它正在运行，会先停止。`,
      '解绑应用服务',
      { type: 'warning', confirmButtonText: '解绑', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  unbinding.add(service.id)
  try {
    let installId = service.managed_install_id || service.managed_by_install_id || ''
    if (!installId) {
      const app = await getApp(appId)
      installId =
        app.active_install_id ||
        app.installs.find((install) => install.active)?.id ||
        app.installs[0]?.id ||
        ''
    }
    if (!installId) {
      ElMessage.error('找不到对应的应用安装记录，无法解绑')
      return
    }
    const res = await removeDeployment(appId, installId, bundleId, { stop: true })
    ElMessage.success(res.stopped ? `已解绑并停止「${service.label}」` : `已解绑「${service.label}」`)
    await refreshCatalog()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    unbinding.delete(service.id)
  }
}

/* ------------------------------------------------------------ 整组起停 */

/**
 * 整组动作在途的分组名。
 *
 * 不复用单条目的 `isPending`：那是「这一条点了，马上回」，几秒就完；
 * 整组是后端串行跑，最坏几十秒，两者生命周期完全不同，混在一个集合里会让行内的
 * 启动按钮跟着整组一起禁用。用 reactive 的 Set 是为了 `has`/`add`/`delete` 都是响应式的。
 */
const pendingGroups = reactive(new Set<string>())

const isGroupPending = (name: string) => pendingGroups.has(name)

/** 失败逐条列出的上限：两条提示还读得完，再多就变成一堵墙。 */
const GROUP_DETAIL_LIMIT = 5

const VERB_LABEL: Record<GroupActionResult['action'], string> = {
  start: '启动',
  stop: '停止',
  restart: '重启',
}

/**
 * 批量结果的三分类必须分开说。
 *
 * `skipped` 是「本来就满足」（整组停止时那些没跑的条目），不是失败——把它算进失败，
 * 一键停止就永远报一片红。`failed` 才逐条给出「条目名：后端原因」，
 * 只说一句「部分失败」等于让用户自己猜是哪一个。
 */
function notifyGroupResult(result: GroupActionResult): void {
  const head = `分组「${result.group}」`
  const counts = `成功 ${result.ok.length}、跳过 ${result.skipped.length}`
  if (!result.failed.length) {
    ElMessage.success(`${head}已全部${VERB_LABEL[result.action]}（${counts}）`)
    return
  }
  const detail = result.failed
    .slice(0, GROUP_DETAIL_LIMIT)
    .map((item) => `${labelOf(item.service_id)}：${item.message}`)
    .join('；')
  const more = result.failed.length > GROUP_DETAIL_LIMIT ? ` 等 ${result.failed.length} 条` : ''
  const text = `${head}${VERB_LABEL[result.action]}结束：${counts}、失败 ${result.failed.length} · ${detail}${more}`
  // 有成的或本来就满足的，用 warning 就够了；全组一条没成都算 error，别把「部分成功」说成灾难。
  if (result.ok.length || result.skipped.length) ElMessage.warning(text)
  else ElMessage.error(text)
}

async function onGroupAction(name: string, action: GroupActionResult['action']) {
  if (isGroupPending(name)) return
  pendingGroups.add(name)
  try {
    const result = await groupAction(name, action)
    await refreshCatalog()
    notifyGroupResult(result)
  } catch (error) {
    // 超时与「后端在执行中被拒」都要重新读一次：批量动作可能已经改了一半状态，
    // 界面停在点之前的样子比报错更误导。
    await refreshCatalog()
    ElMessage.error(describeError(error))
  } finally {
    pendingGroups.delete(name)
  }
}

/* ------------------------------------------------------------ 日志抽屉 */
const drawerOpen = ref(false)
const drawerId = ref('')

function openLog(service: Service) {
  drawerId.value = service.id
  drawerOpen.value = true
}

/* ------------------------------------------------------------ 条目定义（图标 / 图例） */

/**
 * 条目定义（`GET /api/admin/services`）是 `icon` 与 `legend` 的权威来源。
 *
 * 运行视图只保证起停要用到的字段，所以两个来源都要读：运行视图带了就用它（刷新最快），
 * 没带就用定义里的。读不到定义不是错误——图标退回 layers、图例带显示「暂无图例」，
 * 展示信息不该挡住起停。
 */
const defs = ref<Record<string, ServiceDef>>({})

async function loadDefs(): Promise<void> {
  try {
    const data = await listAdminServices()
    const next: Record<string, ServiceDef> = {}
    for (const item of data?.services ?? []) next[item.id] = item
    defs.value = next
  } catch {
    // 端点未实现 / 未授权 / 后端没起：保持上一次读到的定义，界面走回落值。
  }
}

onMounted(() => {
  // 插件自持轮询（壳不再全局轮询 /api/services）：首屏只拉一次，后续交给定时器。
  startPolling()
  if (state.loading) void refreshCatalog()
  void loadDefs()
  registerServiceSearch()
  window.addEventListener('paste', onWindowPaste)
})

/** 条目的原始图标声明：运行视图优先（最快刷新），其次条目定义，都空表示没配。 */
function rawIcon(service: Service): string {
  return service.icon || defs.value[service.id]?.icon || ''
}

/** `icon` 现在有两种写法：内置图标名（`icons.json` 的键），或一张图片的地址/本机路径。 */
const ICON_IMAGE_RE = /^(data:image\/|blob:|https?:\/\/|\/api\/[^\s]*|.*\.(ico|png|svg|jpe?g|webp)$)/i
/** 本机绝对路径（`C:\a.ico` / `\\nas\a.png` / `/home/u/a.png`）：浏览器打不开，得走后端。 */
const LOCAL_ICON_RE = /^([a-zA-Z]:[\\/]|\\\\|\/)/

/**
 * 显式配成本机路径的图标：先由后端读成字节再 fetch 回来（`<img :src="C:\a.ico">` 是坏图）。
 * 按「路径」缓存，同一张图被多个条目引用只取一次。
 */
const customIcons = reactive<Record<string, string>>({})
const customPending = new Set<string>()

async function ensureCustomIcon(value: string): Promise<void> {
  if (!value || value in customIcons) return
  // 已经是浏览器能直接用的地址（http / data / blob / /api/）就不用绕后端。
  if (ICON_PATH_RE.test(value)) return
  if (customPending.has(value)) return
  customPending.add(value)
  try {
    customIcons[value] = await localIconUrl(value)
  } catch {
    // 路径写错、文件被删、不是图片：都按「没有图标」处理，界面回落内置图标。
    customIcons[value] = ''
  } finally {
    customPending.delete(value)
  }
}

/**
 * 自动解析出来的程序图标（`/api/services/{id}/icon` → blob 地址）。
 *
 * 只对「没配图标」的条目启用：用户显式选的图标永远优先，自动解析只是缺省。
 */
const autoIcons = reactive<Record<string, string>>({})

async function ensureAutoIcon(service: Service): Promise<void> {
  const id = service.id
  if (rawIcon(service) || id in autoIcons) return
  autoIcons[id] = ''
  try {
    autoIcons[id] = await serviceIconUrl(id)
  } catch {
    // 解析不出图标不是错误（回 404），保持空串让界面回落内置图标。
    autoIcons[id] = ''
  }
}

function iconIsImage(service: Service): boolean {
  const value = iconOf(service)
  return value !== 'layers' && ICON_IMAGE_RE.test(value) && !brokenIcons[value]
}

/** 图片 404 / 不是图片时退回内置图标：一个坏地址不该让整行的头像是块碎图。 */
const brokenIcons = reactive<Record<string, boolean>>({})

function onIconError(service: Service): void {
  const value = iconOf(service)
  if (value) brokenIcons[value] = true
}

function iconOf(service: Service): string {
  const raw = rawIcon(service) || autoIcons[service.id] || ''
  if (!raw) return 'layers'
  // 图片已加载失败：必须退回内置图标。返回原始地址会让 `<Icon :name>` 拿 URL
  // 去 icons.json 查表，查不到就是一张空白 svg —— 这正是「图标列不显示」的成因。
  // 自动探测出来的地址同样要走这一步：它失败时 rawIcon 为空，但 autoIcons 里已经存了坏 URL。
  if (brokenIcons[raw]) return 'layers'
  // 本机路径：没取到 blob 之前先给内置图标，取到后自动换成真图（不必等下一次轮询）。
  if (LOCAL_ICON_RE.test(raw) && !ICON_PATH_RE.test(raw)) {
    if (!(raw in customIcons)) {
      void ensureCustomIcon(raw)
      return 'layers'
    }
    return customIcons[raw] || 'layers'
  }
  return raw
}

function legendOf(service: Service): ServiceLegend[] {
  return service.legend ?? defs.value[service.id]?.legend ?? []
}

/**
 * 图例图片的显示地址。
 *
 * 图例接口要过访问令牌，而 `<img :src>` 带不了请求头，设了令牌后一律 6013 坏图。
 * 所以先 `fetch` 成 blob、再用 object URL 给 img；地址按 `image` 缓存，卸载时统一释放。
 */
const legendBlobs = reactive<Record<string, string>>({})
const legendPending = new Set<string>()

async function ensureLegend(image: string): Promise<void> {
  const key = String(image || '')
  if (!key || key in legendBlobs || legendPending.has(key)) return
  legendPending.add(key)
  try {
    legendBlobs[key] = await legendObjectUrl(key)
  } catch {
    legendBlobs[key] = ''
  } finally {
    legendPending.delete(key)
  }
}

function legendSrc(image: string): string {
  const key = String(image || '')
  if (!key) return ''
  if (!(key in legendBlobs)) void ensureLegend(key)
  return legendBlobs[key] || ''
}

onBeforeUnmount(() => {
  for (const url of Object.values(legendBlobs)) {
    if (url) URL.revokeObjectURL(url)
  }
  for (const url of Object.values(autoIcons)) {
    if (url) URL.revokeObjectURL(url)
  }
  for (const url of Object.values(customIcons)) {
    if (url) URL.revokeObjectURL(url)
  }
  releaseDraftPreview()
  window.removeEventListener('paste', onWindowPaste)
  unregisterSearch?.()
  unregisterSearch = null
  stopPolling()
})

// 每轮刷新后给「没配图标」的条目补一次程序图标。`ensureAutoIcon` 自己会跳过已取过的，
// 所以这里可以放心跟着 `state.services` 反复跑。
watchEffect(() => {
  for (const service of state.services) void ensureAutoIcon(service)
})

/* ------------------------------------------------------------ 聚焦 / 打开 */

function currentUrl(service: Service): string {
  return modeOf(service)?.url ?? ''
}

/** 「打开」的出现条件也走纯函数（`canOpenUrl`）：有地址 + 正在跑，两个条件缺一不可。 */
function canOpen(service: Service): boolean {
  return canOpenUrl(service, currentUrl(service))
}

async function onFocus(service: Service): Promise<void> {
  const url = currentUrl(service)
  // 有地址的条目由前端自己开窗。
  //
  // 后端 `os.startfile` 走的是系统默认处理程序，浏览器往往把 URL 开成**已有窗口里的新标签**，
  // 用户点了按钮、只看到一句「已在浏览器打开」，却找不到新窗口。带 width/height 的
  // `window.open` 才会拿到独立窗口；返回值也要用——被弹窗拦截时得说实话。
  if (url) {
    const win = window.open(url, '_blank', 'width=1280,height=860')
    if (!win) {
      ElMessage.warning('浏览器拦截了新窗口，请允许本页面弹窗后重试')
      return
    }
    // 与 `noopener` 等效：不让被打开页拿到本页的 window 引用。
    win.opener = null
    ElMessage.success('已在新窗口打开')
    return
  }
  try {
    const result = await focusService(service.id)
    // 三种结果不能合成一句「已聚焦」：在浏览器打开、窗口切到前台、无处可聚焦
    // 是用户能立刻分辨的三件事，说混了会让人以为「至少有一件成了」。
    if (!result.ok) ElMessage.warning(result.message)
    else if (result.action === 'url') ElMessage.success('已在浏览器打开')
    else if (result.action === 'window') ElMessage.success('已切到前台')
    else ElMessage.warning(result.message)
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

/** 纯浏览器打开：不管窗口，所以与「聚焦」是两个入口而不是一个入口的两种模式。 */
function onOpen(service: Service): void {
  const url = currentUrl(service)
  if (!url) return
  window.open(url, '_blank', 'noopener')
}

/* ------------------------------------------------------------ 新增 / 编辑条目 */

/**
 * 可选图标由 `./lib/icon-labels` 提供：下拉只列「中文名（英文键）」。
 *
 * 为什么不再放开成自由输入（同时保留一条自定义通道）：写错一个键名不会报错，只会渲染成
 * 一片空白。所以内置那批走下拉（值一定是合法键），要图片的走「自定义图片」那条分支。
 */
const ICON_PATH_RE = /^(data:image\/|blob:|https?:\/\/|\/api\/)/i
/** 本机绝对路径：`C:\a.ico`、`\\server\share\a.png`、`/home/u/a.png`。 */
const LOCAL_ICON_PATH_RE = /^([a-zA-Z]:[\\/]|\\\\|\/)/

const entryOpen = ref(false)
const entryIsNew = ref(false)
const entrySaving = ref(false)
const draft = ref<ServiceDraft | null>(null)
/**
 * 下拉框停在「自定义图片…」上。
 *
 * 必须与 `draft.icon` 分开：用户刚切到自定义、还没填路径时 `icon` 是空串，
 * 只按值反推会让下拉立刻弹回「默认」，输入框跟着消失，等于点不到。
 */
const iconCustomPicked = ref(false)
/** 打开弹窗时的快照：PUT 只发 diff，靠它算出「改了什么」。 */
const baseline = ref<ServiceDraft | null>(null)

/**
 * 弹窗里「声明端口」的原始文本。
 *
 * 不能把 `ports: number[]` 直接绑到输入框：边打字边把 "5085, 5086" 解析回数组，
 * 中间那个逗号会被下一次渲染抹掉，第二个端口永远输不进去。保存时才解析。
 */
const modePorts = ref<Record<string, string>>({})

function resetModePorts(modes: ServiceMode[]): void {
  const next: Record<string, string> = {}
  for (const mode of modes) next[mode.key] = mode.ports.join(', ')
  modePorts.value = next
}

/* ------------------------------------------------------------ 自动识别 */

/**
 * 弹窗顶部的「自动识别」。
 *
 * 目的只有一个：新加一条条目要填七个字段，其中五个是「看一眼文件就知道」的。
 * 识别失败**不是错误**——后端把原因放进 `warnings`，界面原样显示，用户接着手填就是。
 */
const detectPath = ref('')
const detecting = ref(false)
const detectHints = ref<string[]>([])
const detectWarnings = ref<string[]>([])
/** 可执行文件的图标预览（data URI）；只是预览，不写进草稿的 `icon`。 */
const detectIconPreview = ref('')
const detectDragOver = ref(false)

function resetDetect(): void {
  detectPath.value = ''
  detectHints.value = []
  detectWarnings.value = []
  detectIconPreview.value = ''
  detectDragOver.value = false
}

/** 把识别结果填进草稿：只覆盖识别出来的字段，其余保留表单已有的缺省值。 */
function applyDetect(data: DetectResult): void {
  const found = data.draft
  if (!found) return
  const modes: ServiceMode[] = Object.entries(found.modes ?? {}).map(([key, mode]) => ({
    key: key || NEW_MODE_KEY,
    label: mode.label || key,
    cwd: mode.cwd || '',
    cmd: mode.cmd || '',
    ports: [...(mode.ports ?? [])],
    url: mode.url || '',
    env: {},
    ports_fixed: mode.ports_fixed ?? false,
  }))
  const next: ServiceDraft = {
    id: found.id || '',
    label: found.label || '',
    group: found.group || draft.value?.group || '导入的条目',
    note: found.note || '',
    icon: found.icon || '',
    default_mode: found.default_mode || modes[0]?.key || NEW_MODE_KEY,
    interval_s: draft.value?.interval_s ?? 5,
    startup_timeout_s: draft.value?.startup_timeout_s ?? 90,
    watchdog: draft.value?.watchdog ?? false,
    modes: modes.length ? modes : (draft.value?.modes ?? blankDraft('').modes),
  }
  draft.value = next
  resetModePorts(next.modes)
  detectIconPreview.value = data.icon_preview || ''
}

/** 真正发请求的那一步；`detecting` 由调用方管，避免嵌套调用互相把开关关掉。 */
async function runDetect(target: string): Promise<void> {
  if (!target) {
    ElMessage.info('先填一个路径，或点「选择文件…」')
    return
  }
  const data = await detectEntry(target, draft.value?.group || '导入的条目')
  detectHints.value = [...(data.hints ?? [])]
  detectWarnings.value = [...(data.warnings ?? [])]
  if (data.draft) {
    applyDetect(data)
    if (!data.warnings.length) ElMessage.success('已识别，下面的表单已填好')
  }
  if (!data.draft && data.warnings.length) ElMessage.warning(data.warnings[0])
}

async function onDetect(): Promise<void> {
  if (detecting.value) return
  detecting.value = true
  try {
    await runDetect(detectPath.value.trim())
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    detecting.value = false
  }
}

/**
 * 弹系统选择框。
 *
 * 浏览器**拿不到**拖入文件的完整路径（安全限制），所以「选一个 exe」这条需求只能
 * 由本机后端弹原生对话框。用户按取消是正常操作，不该弹错误提示。
 */
async function onPickPath(kind: 'file' | 'dir'): Promise<void> {
  if (detecting.value) return
  detecting.value = true
  try {
    const picked = await pickLocalPath(kind)
    if (picked.path) {
      detectPath.value = picked.path
      await runDetect(picked.path)
      return
    }
    if (picked.reason) ElMessage.warning(picked.reason)
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    detecting.value = false
  }
}

/**
 * 拖入文件。
 *
 * 普通浏览器只给文件名、不给路径，所以分两种：能拿到路径（Electron 之类）就直接识别；
 * 只有名字就把名字填进去并**说明为什么**——不假装拿到了路径，也不装作识别成功。
 */
function onDetectDrop(event: DragEvent): void {
  detectDragOver.value = false
  const file = event.dataTransfer?.files?.[0]
  if (!file) return
  const direct = (file as File & { path?: string }).path
  if (direct) {
    detectPath.value = direct
    void onDetect()
    return
  }
  detectPath.value = file.name
  detectHints.value = []
  detectWarnings.value = [
    `浏览器拿不到拖入文件的完整路径（安全限制），这里只填了文件名「${file.name}」。` +
      '点「选择文件…」精确选它，或把完整路径粘贴到上面的输入框。',
  ]
}

/* ------------------------------------------------------------ 图标选择 */

const draftIcon = computed(() => draft.value?.icon ?? '')

/** 值不是内置键就是「图片/路径」那一类：空串不算（那是「用默认」）。 */
function isImageIconValue(value: string): boolean {
  return Boolean(value) && !isBuiltinIcon(value)
}

const iconCustomMode = computed(() => iconCustomPicked.value || isImageIconValue(draftIcon.value))

/** 下拉框当前选中项：内置键就是它自己，图片值是「自定义图片…」，空串是「默认」。 */
const iconSelectValue = computed(() => {
  if (iconCustomMode.value) return ICON_CUSTOM
  return isBuiltinIcon(draftIcon.value) ? draftIcon.value : ''
})

function onIconPick(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  if (!draft.value) return
  if (value === ICON_CUSTOM) {
    // 只切换展示分支，不动值：用户可能就是想从「chip」改成一张图，此时清空反而丢信息。
    iconCustomPicked.value = true
    return
  }
  iconCustomPicked.value = false
  draft.value.icon = value
}

/**
 * 自定义图标的预览。
 *
 * 三种值三种做法：`data:`/`http(s)`/`/api/` 浏览器能直接显示；相对路径交给页面自己解析；
 * 本机绝对路径（`C:\icons\a.ico`）浏览器打不开，得让后端读成字节再 fetch 回来。
 * 每一轮先撤掉上一轮的 blob，并用自增序号挡掉「慢请求回来覆盖新结果」。
 */
const draftIconPreview = ref('')
const draftIconError = ref('')
let draftPreviewUrl = ''
let draftPreviewSeq = 0

function releaseDraftPreview(): void {
  if (draftPreviewUrl) {
    URL.revokeObjectURL(draftPreviewUrl)
    draftPreviewUrl = ''
  }
}

watchEffect(async () => {
  const value = draftIcon.value.trim()
  const seq = ++draftPreviewSeq
  releaseDraftPreview()
  draftIconPreview.value = ''
  draftIconError.value = ''
  if (!isImageIconValue(value)) return

  if (ICON_PATH_RE.test(value) || !LOCAL_ICON_PATH_RE.test(value)) {
    draftIconPreview.value = value
    return
  }
  try {
    const url = await localIconUrl(value)
    if (seq !== draftPreviewSeq) {
      // 期间用户又改了：这一份已经过期，直接丢掉，别让它盖住新值。
      URL.revokeObjectURL(url)
      return
    }
    draftPreviewUrl = url
    draftIconPreview.value = url
  } catch {
    if (seq === draftPreviewSeq) {
      draftIconError.value = '这个路径读不到图片：要存在的 .png / .ico / .svg 等文件，且不超过 2 MB'
    }
  }
})

function openCreate(group: string): void {
  const next = blankDraft(group)
  draft.value = next
  baseline.value = null
  entryIsNew.value = true
  iconCustomPicked.value = false
  resetModePorts(next.modes)
  resetDetect()
  entryOpen.value = true
}

function openEdit(service: Service): void {
  const def = defs.value[service.id]
  // 优先用条目定义（带 icon/legend、modes 是配置原样），运行视图只作兜底。
  // 两次独立取草稿：baseline 必须是快照，与用户正在改的那份脱钩。
  const next = def ? draftFromDef(def) : draftFromService(service)
  baseline.value = def ? draftFromDef(def) : draftFromService(service)
  draft.value = next
  entryIsNew.value = false
  // 已经是图片值的情况由 `iconCustomMode` 从值反推，这里只清掉上一次的「刚点了自定义」。
  iconCustomPicked.value = false
  resetModePorts(next.modes)
  entryOpen.value = true
}

/** 端口文本 → 数组：非法项直接丢掉，剩下的才是声明端口（后端还会再校验一次）。 */
function parsePorts(text: string): number[] {
  return text
    .split(/[,，\s]+/)
    .map((item) => Number(item))
    .filter((item) => Number.isInteger(item) && item >= 1 && item <= 65535)
}

async function onSaveEntry(): Promise<void> {
  const current = draft.value
  if (!current) return
  if (!current.id.trim()) {
    ElMessage.error('ID 不能为空')
    return
  }
  if (!current.label.trim()) {
    ElMessage.error('名称不能为空')
    return
  }
  const prepared: ServiceDraft = {
    ...current,
    id: current.id.trim(),
    label: current.label.trim(),
    modes: current.modes.map((mode) => ({
      ...mode,
      ports: parsePorts(modePorts.value[mode.key] ?? ''),
    })),
  }
  entrySaving.value = true
  try {
    let receipt: RestartRequired
    if (entryIsNew.value) {
      receipt = await createService(createPayload(prepared))
    } else {
      const patch = baseline.value ? changePayload(baseline.value, prepared) : createPayload(prepared)
      if (!Object.keys(patch).length) {
        ElMessage.info('没有要保存的改动')
        return
      }
      receipt = await updateService(prepared.id, patch)
    }
    ElMessage.success(appliedText(receipt, '已保存'))
    entryOpen.value = false
    await refreshCatalog()
    await loadDefs()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    entrySaving.value = false
  }
}

/**
 * 写操作的回执文案。
 *
 * 以前这里一律写「重启部署中枢后生效」：用户改完路径看到这句，就不敢去点启动，
 * 或者点了发现还是老路径，以为改了没用。现在后端当场重装清单，所以按回包分三种
 * 情况如实说，并把「改了但还得再动一步」的条目直接点名——不说清楚等于让人自己猜。
 */
function appliedText(receipt: RestartRequired, okText: string): string {
  if (receipt.restart_required) {
    return receipt.reload_error ? `${okText}，但${receipt.reload_error}` : `${okText}，重启部署中枢后生效`
  }
  const notes: string[] = []
  const stale = receipt.reloaded?.running_stale ?? []
  if (stale.length) {
    notes.push(
      `正在运行的 ${stale.map((item) => item.service_id).join('、')} 仍是旧定义拉起的，要重启该条目才换新配置`,
    )
  }
  const orphaned = receipt.reloaded?.orphaned ?? []
  if (orphaned.length) {
    notes.push(
      `已从清单删除但进程还在：${orphaned.map((item) => item.service_id).join('、')}` +
        `（没有替你结束；把该条目加回来再点停止，就能带走它）`,
    )
  }
  return notes.length ? `${okText}，已立即生效；${notes.join('；')}` : `${okText}，已立即生效`
}

async function onDeleteEntry(): Promise<void> {
  const current = draft.value
  if (!current) return
  try {
    await ElMessageBox.confirm(
      `将从界面配置里删除条目「${current.label || current.id}」：只删界面配置，不删代码；保存后立即生效。`,
      '删除条目',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    const receipt = await deleteService(current.id)
    ElMessage.success(appliedText(receipt, '已删除'))
    entryOpen.value = false
    await refreshCatalog()
    await loadDefs()
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

/* ------------------------------------------------------------ 图例 */

const legendViewOpen = ref(false)
const legendViewTitle = ref('')
const legendViewImage = ref('')

function openLegend(service: Service, index: number): void {
  const item = legendOf(service)[index]
  if (!item) return
  legendViewTitle.value = item.title
  legendViewImage.value = legendSrc(item.image)
  legendViewOpen.value = true
  // 缩略图通常已经加载过；没加载过时等它回来再补，避免放大窗里先是一个空框。
  void ensureLegend(item.image).then(() => {
    if (legendViewOpen.value) legendViewImage.value = legendSrc(item.image)
  })
}

const legendUploadOpen = ref(false)
const legendUploadId = ref('')
const legendUploadTitle = ref('')
const legendUploadData = ref('')
const legendUploadName = ref('')
const legendUploading = ref(false)

function openLegendUpload(service: Service): void {
  legendUploadId.value = service.id
  legendUploadTitle.value = ''
  legendUploadData.value = ''
  legendUploadName.value = ''
  legendUploadOpen.value = true
}

/**
 * 读文件。
 *
 * 两种用途都走 FileReader：`Blob.text()` 在当前 jsdom 里没有实现（浏览器里有），
 * 而图例要的 data URI 本来也只有 FileReader 能给——一条路走到底，少一个兼容分支。
 */
function readFile(file: File, how: 'text' | 'dataUrl'): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result ?? ''))
    reader.onerror = () => reject(reader.error ?? new Error('读取文件失败'))
    if (how === 'text') reader.readAsText(file)
    else reader.readAsDataURL(file)
  })
}

/** 选图、拖图、粘贴走同一条校验路径：三个入口的规则必须一样，否则总有一个能绕过 2 MB。 */
async function acceptLegendFile(file: File | undefined | null): Promise<void> {
  if (!file) return
  if (!file.type.startsWith('image/')) {
    ElMessage.error('只能上传图片（png / jpg / webp / svg）')
    return
  }
  if (file.size > LEGEND_MAX_BYTES) {
    // 前端先挡一道：读成 base64 再被后端拒，用户要白等好几秒才看到一句「太大」。
    ElMessage.error(`图片 ${(file.size / 1024 / 1024).toFixed(1)} MB，超过 2 MB 上限，请先压缩`)
    return
  }
  try {
    legendUploadData.value = await readFile(file, 'dataUrl')
    legendUploadName.value = file.name || '剪贴板图片'
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

async function onLegendFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  await acceptLegendFile(input.files?.[0])
  // 清空 value：选同一张图第二次也要能触发 change。
  input.value = ''
}

const legendDragOver = ref(false)
const legendFileInput = ref<HTMLInputElement | null>(null)

function pickLegendFile(): void {
  legendFileInput.value?.click()
}

function clearLegendFile(): void {
  legendUploadData.value = ''
  legendUploadName.value = ''
  if (legendFileInput.value) legendFileInput.value.value = ''
}

async function onLegendDrop(event: DragEvent): Promise<void> {
  legendDragOver.value = false
  await acceptLegendFile(event.dataTransfer?.files?.[0])
}

/** 粘贴：`clipboardData.files` 里挑第一张图，纯文本粘进来不拦截。 */
function onLegendPaste(event: ClipboardEvent): void {
  const files = Array.from(event.clipboardData?.files ?? [])
  const file = files.find((item) => item.type.startsWith('image/'))
  if (!file) return
  event.preventDefault()
  void acceptLegendFile(file)
}

/**
 * 全局粘贴只在上传弹窗打开时生效。
 *
 * 挂在 window 上而不是框上：用户按 Ctrl+V 前往往不会先去点那个框，
 * 而弹窗一关就必须摘掉——否则在别处粘图会被这里静默吃掉。
 */
function onWindowPaste(event: ClipboardEvent): void {
  if (!legendUploadOpen.value) return
  onLegendPaste(event)
}

/** 新图例写回本地：定义与运行视图各更新一份，不必等下一轮轮询。 */
function applyLegend(serviceId: string, legend: ServiceLegend[]): void {
  const def = defs.value[serviceId]
  if (def) defs.value = { ...defs.value, [serviceId]: { ...def, legend } }
  const service = state.services.find((item) => item.id === serviceId)
  if (service) service.legend = legend
}

async function onSubmitLegend(): Promise<void> {
  const title = legendUploadTitle.value.trim()
  if (!title) {
    ElMessage.error('图例标题不能为空')
    return
  }
  if (!legendUploadData.value) {
    ElMessage.error('请先选择图片')
    return
  }
  legendUploading.value = true
  try {
    const result = await addLegend(legendUploadId.value, title, legendUploadData.value)
    applyLegend(legendUploadId.value, result.legend ?? [])
    legendUploadOpen.value = false
    ElMessage.success(appliedText(result, '已添加图例'))
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    legendUploading.value = false
  }
}

async function onDeleteLegend(service: Service, index: number): Promise<void> {
  const item = legendOf(service)[index]
  if (!item) return
  try {
    await ElMessageBox.confirm(
      `删除图例「${item.title}」：**图片文件会一起删掉**，代码与基线清单不动；保存后立即生效。`,
      '删除图例',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    const result = await deleteLegend(service.id, index)
    applyLegend(service.id, result.legend ?? [])
    ElMessage.success(appliedText(result, '已删除图例'))
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

/* ------------------------------------------------------------ 导出 / 导入 */

function todayStamp(): string {
  const now = new Date()
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}`
}

async function onExport(group: string): Promise<void> {
  try {
    const payload = await exportServices(group)
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `apphub-${group}-${todayStamp()}.json`
    link.click()
    // 立刻回收：下载已经由浏览器接手，留着只会让 Blob 常驻内存。
    URL.revokeObjectURL(url)
    ElMessage.success(`已导出「${group}」：${link.download}`)
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}

const importInput = ref<HTMLInputElement | null>(null)
const importGroup = ref('')

/** 导入按钮只负责开文件选择框：解析与合并都在 change 里，选同一个文件也要能再触发一次。 */
function pickImport(group: string): void {
  importGroup.value = group
  importInput.value?.click()
}

async function onImportFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  // 先清 value：不清的话选中同一个文件不会再触发 change。
  input.value = ''
  if (!file) return
  let payload: unknown
  try {
    payload = JSON.parse(await readFile(file, 'text'))
  } catch {
    ElMessage.error('不是合法的 JSON 文件')
    return
  }
  try {
    const result = await importServices(payload, 'merge')
    const created = result.created?.length ?? 0
    const updated = result.updated?.length ?? 0
    const skipped = result.skipped?.length ?? 0
    ElMessage.success(
      appliedText(
        result,
        `已导入「${importGroup.value}」：新增 ${created}、更新 ${updated}、跳过 ${skipped}`,
      ),
    )
    await refreshCatalog()
    await loadDefs()
  } catch (error) {
    ElMessage.error(describeError(error))
  }
}
</script>

<template>
  <div class="page">
    <PageHead
      title="服务"
      :sub="`${state.services.length} 个条目 · ${runningCount} 个运行中 · ${watchedCount} 个值守中；清单与启动方式来自 config/services.yaml`"
    >
      <template #actions>
        <button class="btn" type="button" :disabled="state.refreshing" @click="refreshCatalog">
          <Icon name="refresh" :size="14" />刷新清单
        </button>
      </template>
    </PageHead>

    <div v-if="state.lastError" class="finding bad">
      <Icon name="alert" :size="14" />最近一次读取失败：{{ state.lastError }}
    </div>

    <div v-if="state.paused" class="finding">
      <Icon name="info" :size="14" />页面在后台，轮询已暂停；回到本页会自动刷新。
    </div>

    <div v-if="state.loading" class="empty">正在读取条目清单…</div>
    <div v-else-if="!state.services.length" class="empty">
      <div class="empty-title">清单里没有条目</div>
      检查 <span class="mono">config/services.yaml</span> 是否被读取到；也可能是后端还没连上。
    </div>

    <div v-else class="stack">
      <Card
        v-for="group in groups"
        :key="group.name"
        :title="group.name"
        :note="`${group.items.length} 个条目`"
        flush
      >
        <template #head>
          <!-- 整组动作放在卡片头：外层行有 @click=openLog，这里必须 stop，否则点按钮会顺手开日志抽屉。 -->
          <div class="svc-group-actions" @click.stop>
            <span v-if="isGroupPending(group.name)" class="svc-group-pending">执行中…</span>
            <button
              class="btn"
              type="button"
              :disabled="isGroupPending(group.name) || !groupCanStart(group.items)"
              :title="
                groupCanStart(group.items)
                  ? '按各条目当前的启动方式逐个拉起（后端串行，可能要等几十秒）'
                  : '组内条目都已在运行或正在起停'
              "
              @click="onGroupAction(group.name, 'start')"
            >
              <Icon name="play" :size="14" />全部启动
            </button>
            <button
              class="btn"
              type="button"
              :disabled="isGroupPending(group.name) || !groupCanStop(group.items)"
              :title="
                groupCanStop(group.items)
                  ? '逐个停止并等进程退出（后端串行，可能要等几十秒）'
                  : '组内没有正在运行或正在起停的条目'
              "
              @click="onGroupAction(group.name, 'stop')"
            >
              <Icon name="hand" :size="14" />全部停止
            </button>
            <button
              class="btn btn-text svc-add"
              type="button"
              :disabled="isGroupPending(group.name)"
              title="在本分组下新增一个条目（保存后立即生效）"
              @click="openCreate(group.name)"
            >
              <Icon name="plus" :size="14" />新增条目
            </button>
            <button
              class="btn btn-text svc-export"
              type="button"
              title="导出本分组的条目定义为 JSON"
              @click="onExport(group.name)"
            >
              <Icon name="download" :size="14" />导出
            </button>
            <button
              class="btn btn-text svc-import"
              type="button"
              title="从 JSON 导入条目定义（合并模式，保存后立即生效）"
              @click="pickImport(group.name)"
            >
              <Icon name="upload" :size="14" />导入
            </button>
          </div>
        </template>
        <div class="svc-list">
          <div
            v-for="service in group.items"
            :key="service.id"
            class="svc-row"
            :class="{ 'is-pending': isPending(service.id) }"
            @click="openLog(service)"
          >
            <div class="svc-icon-col" :title="iconOf(service)">
              <img
                v-if="iconIsImage(service)"
                class="svc-icon-img"
                :src="iconOf(service)"
                alt=""
                @error="onIconError(service)"
              />
              <Icon v-else class="svc-icon" :name="iconOf(service)" :size="24" />
            </div>

            <div class="svc-main">
              <div class="svc-title">
                <StatusPill :tone="statusTone(service.status)" :text="statusLabel(service.status)" />
                <span class="svc-name">{{ service.label }}</span>
                <span class="svc-id mono">{{ service.id }}</span>
                <StatusPill
                  v-if="service.managed_by_app"
                  class="svc-managed"
                  tone="tag"
                  text="来自应用"
                />
                <StatusPill
                  v-if="service.ready && (modeOf(service)?.ports.length ?? 0) > 0"
                  tone="plain"
                  text="端口已就绪"
                />
              </div>

              <div class="svc-note" :title="service.note">{{ service.note }}</div>

              <div class="svc-meta">
                <span>PID <b class="num">{{ service.pid ?? '—' }}</b></span>
                <span>已拉起 <b class="num">{{ service.starts }}</b> 次</span>
                <span :class="{ bad: service.failures > 0 }">连续失败 <b class="num">{{ service.failures }}</b></span>
                <span>就绪超时 {{ service.startup_timeout_s }}s</span>
                <span>声明端口 {{ formatPorts(modeOf(service)?.ports) }}</span>
                <!-- 接续来的进程要标出来：用户没点过启动，界面却在跑，不解释就是「见鬼了」。
                     放在次要信息行而不是标题行——标题行的 pill 一多就换行，把名字挤下去。 -->
                <span
                  v-if="service.adopted"
                  class="svc-adopted"
                  title="这个进程由上一次运行拉起，控制台重启时被认了回来（不是这次新起的）"
                >
                  重启后接续
                </span>
                <span v-if="service.last_watch_at" :title="service.last_watch_reason">
                  上次值守 {{ formatRelative(service.last_watch_at, nowSeconds()) }}
                </span>
              </div>

              <div v-if="service.listen.length" class="svc-ports">
                <span
                  v-for="port in service.listen"
                  :key="`${port.port}-${port.pid}`"
                  class="port-badge"
                  :class="{ 'is-alien': !port.ours }"
                  :title="portTitle(port)"
                >
                  {{ port.port }}<template v-if="!port.ours"> 被占</template>
                </span>
              </div>

              <div v-if="service.last_error" class="svc-error">{{ service.last_error }}</div>
            </div>

            <!-- 图例独立成列：它属于「运维看一眼」的参考，和身份/状态挤在一栏会把左侧压扁。
                 整块 stop，否则点缩略图会顺手把日志抽屉打开。 -->
            <div class="svc-legend-col" @click.stop>
              <figure
                v-for="(item, index) in legendOf(service)"
                :key="`${index}-${item.image}`"
                class="legend-item"
              >
                <button
                  class="legend-thumb"
                  type="button"
                  :title="`放大查看：${item.title}`"
                  @click="openLegend(service, index)"
                >
                  <img :src="legendSrc(item.image)" :alt="item.title" />
                </button>
                <button
                  class="legend-del"
                  type="button"
                  :title="`删除图例「${item.title}」（图片文件一起删）`"
                  @click="onDeleteLegend(service, index)"
                >
                  <Icon name="x" :size="10" />
                </button>
                <figcaption class="legend-title" :title="item.title">{{ item.title }}</figcaption>
              </figure>
              <button
                class="legend-add"
                type="button"
                :title="legendOf(service).length ? '再加一张图例' : '上传这个服务的常见情况截图'"
                @click="openLegendUpload(service)"
              >
                <Icon name="plus" :size="12" /><span>图例</span>
              </button>
            </div>

            <div class="svc-controls" @click.stop>
              <label class="svc-field">
                <span class="field-label">启动方式</span>
                <select
                  class="select svc-mode"
                  :value="service.mode"
                  :disabled="!canSwitchMode(service) || isPending(service.id)"
                  :title="canSwitchMode(service) ? modeTitle(service) : '运行中不能切换：先停止再切换'"
                  @change="onMode(service, $event)"
                >
                  <option v-for="mode in service.modes" :key="mode.key" :value="mode.key">
                    {{ mode.label }}
                  </option>
                </select>
                <span v-if="!canSwitchMode(service)" class="svc-mode-hint">运行中不能切换，先停止再切换</span>
              </label>

              <div class="svc-field">
                <span class="field-label">看门狗<em class="dim">每 {{ service.interval_s }}s</em></span>
                <div class="svc-watch" :title="watchOf(service).hint">
                  <el-switch
                    :model-value="service.watchdog"
                    :disabled="isPending(service.id)"
                    @change="onWatch(service, $event)"
                  />
                  <!-- 开关只表达「允许自动拉起」。开着但被手动停止压住时，后端 `watch_suppressed`
                       仍是 true 而 `watchdog` 也是 true，只看开关会读成「值守中」，必须另说一句。 -->
                  <span class="svc-watch-state" :class="`is-${watchOf(service).tone}`">
                    {{ watchOf(service).text }}
                  </span>
                </div>
              </div>
            </div>

            <div class="svc-actions" @click.stop>
              <button
                v-if="canStart(service)"
                class="btn btn-primary"
                type="button"
                :disabled="isPending(service.id)"
                @click="onStart(service)"
              >
                <Icon name="play" :size="14" />启动
              </button>
              <button
                v-if="canStop(service)"
                class="btn"
                type="button"
                :disabled="isPending(service.id)"
                @click="onStop(service)"
              >
                <Icon name="hand" :size="14" />停止
              </button>
              <button
                class="btn"
                type="button"
                :disabled="!canRestart(service) || isPending(service.id)"
                @click="onRestart(service)"
              >
                <Icon name="refresh" :size="14" />重启
              </button>
              <button class="btn btn-text" type="button" :disabled="state.ticking" @click="onTick">
                <Icon name="pulse" :size="14" />立即检查
              </button>
              <button
                class="btn svc-focus"
                type="button"
                :disabled="!canFocus(service) || isPending(service.id)"
                :title="
                  canFocus(service)
                    ? '把该条目带到眼前：有地址的开浏览器，没地址的把它自己的窗口切到前台'
                    : '起来之后才能聚焦'
                "
                @click="onFocus(service)"
              >
                <Icon name="eye" :size="14" />聚焦
              </button>
              <button class="btn btn-text" type="button" @click="openLog(service)">
                <Icon name="list" :size="14" />日志
              </button>
              <button
                v-if="canOpen(service)"
                class="btn btn-text svc-open"
                type="button"
                :title="`在浏览器打开 ${currentUrl(service)}`"
                @click="onOpen(service)"
              >
                <Icon name="arrowRight" :size="14" />打开
              </button>
              <button
                class="btn btn-text svc-edit"
                type="button"
                :disabled="isPending(service.id)"
                title="编辑条目定义（保存后立即生效）"
                @click="openEdit(service)"
              >
                <Icon name="gear" :size="14" />编辑
              </button>
              <button
                v-if="service.managed_by_app"
                class="btn btn-text svc-unbind"
                type="button"
                :disabled="unbinding.has(service.id)"
                title="解除应用部署绑定（运行中的服务会先停止）"
                @click="onUnbindService(service)"
              >
                <Icon name="x" :size="14" />{{ unbinding.has(service.id) ? '解绑中…' : '解绑' }}
              </button>
            </div>
          </div>
        </div>
      </Card>
    </div>

    <LogDrawer v-model="drawerOpen" :service-id="drawerId" />

    <!-- 导入用一个页面级的隐藏 input：每个分组各放一个只会多出几份同样的选择器。 -->
    <input
      ref="importInput"
      class="svc-import-input"
      type="file"
      accept="application/json"
      @change="onImportFile"
    />

    <AppDialog
      v-model="entryOpen"
      :title="entryIsNew ? '新增条目' : `编辑条目 · ${draft?.id ?? ''}`"
      width="720px"
      class="entry-dialog"
      destroy-on-close
    >
      <!-- 自动识别放在最上面：新增条目最常见的起点是「我有一个 exe / 一个工程目录」，
           让人先把它丢进来，比让人从头填七个字段快得多。只在新增时给，编辑时那条已经填好了。 -->
      <div v-if="entryIsNew" class="entry-detect">
        <div class="entry-detect-head">
          <Icon name="search" :size="14" />
          <span>自动识别</span>
          <span class="dim">拖入可执行文件 / 脚本 / 工程目录，或粘贴路径，自动填下面的表单</span>
        </div>
        <div
          class="entry-detect-drop"
          :class="{ 'is-over': detectDragOver }"
          @dragover.prevent="detectDragOver = true"
          @dragleave.prevent="detectDragOver = false"
          @drop.prevent="onDetectDrop"
        >
          <input
            v-model="detectPath"
            class="input entry-input mono entry-detect-path"
            type="text"
            spellcheck="false"
            placeholder="C:\Tools\myapp.exe  或  examples\demo-web"
            aria-label="要识别的文件或目录路径"
          />
          <button
            class="btn entry-detect-pick"
            type="button"
            :disabled="detecting"
            title="弹出系统的选择文件对话框（浏览器拿不到拖入文件的完整路径）"
            @click="onPickPath('file')"
          >
            选择文件…
          </button>
          <button
            class="btn entry-detect-pick"
            type="button"
            :disabled="detecting"
            title="选一个工程目录，按里面的 package.json / manage.py / *.csproj 等认怎么启动"
            @click="onPickPath('dir')"
          >
            选择目录…
          </button>
          <button
            class="btn btn-primary entry-detect-run"
            type="button"
            :disabled="detecting"
            @click="onDetect"
          >
            {{ detecting ? '识别中…' : '识别' }}
          </button>
        </div>
        <ul v-if="detectHints.length" class="entry-detect-list">
          <li v-for="(item, index) in detectHints" :key="`hint-${index}`">
            <Icon name="check" :size="12" />{{ item }}
          </li>
        </ul>
        <ul v-if="detectWarnings.length" class="entry-detect-list is-warn">
          <li v-for="(item, index) in detectWarnings" :key="`warn-${index}`">
            <Icon name="alert" :size="12" />{{ item }}
          </li>
        </ul>
        <div v-if="detectIconPreview" class="entry-detect-icon">
          <img :src="detectIconPreview" alt="识别到的程序图标" />
          <span class="dim">识别到的程序图标（只是预览，不会写进条目）</span>
        </div>
      </div>

      <div v-if="draft" class="entry-form">
        <label class="entry-field">
          <span class="field-label">ID</span>
          <input
            v-model="draft.id"
            class="input entry-input entry-id mono"
            type="text"
            :readonly="!entryIsNew"
            :title="entryIsNew ? '唯一标识，落盘后不可改' : '编辑时不能改 ID（要改就新建一条再删掉旧的）'"
          />
        </label>
        <label class="entry-field">
          <span class="field-label">名称</span>
          <input v-model="draft.label" class="input entry-input entry-label" type="text" />
        </label>
        <label class="entry-field">
          <span class="field-label">分组</span>
          <input v-model="draft.group" class="input entry-input" type="text" />
        </label>
        <label class="entry-field">
          <span class="field-label">备注</span>
          <input v-model="draft.note" class="input entry-input" type="text" />
        </label>
        <div class="entry-field entry-field-wide entry-icon-field">
          <span class="field-label">图标</span>
          <div class="entry-icon-row">
            <span class="entry-icon-preview" :title="draft.icon || '默认图标（层叠）'">
              <img
                v-if="draftIconPreview"
                class="entry-icon-img"
                :src="draftIconPreview"
                alt="图标预览"
              />
              <Icon v-else :name="isBuiltinIcon(draft.icon) ? draft.icon : 'layers'" :size="20" />
            </span>
            <select
              class="select entry-input entry-icon"
              :value="iconSelectValue"
              aria-label="图标"
              @change="onIconPick"
            >
              <option value="">默认（层叠）</option>
              <option v-for="name in ICON_CHOICES" :key="name" :value="name">
                {{ iconLabel(name) }}（{{ name }}）
              </option>
              <option :value="ICON_CUSTOM">自定义图片或路径…</option>
            </select>
          </div>
          <input
            v-if="iconCustomMode"
            v-model="draft.icon"
            class="input entry-input mono entry-icon-path"
            type="text"
            spellcheck="false"
            placeholder="图片地址，或本机路径：C:\icons\ms.ico"
          />
          <span v-if="draftIconError" class="entry-icon-error">{{ draftIconError }}</span>
          <span class="field-hint">
            下拉里是内置图标（左列中文名、括号里是存下来的键）；要放自己的图就选「自定义图片或路径」，
            填 http 地址、data URI 存档路径都行，本机路径支持 .png / .ico / .svg 等，单个不超过 2 MB
          </span>
        </div>
        <label class="entry-field">
          <span class="field-label">默认启动方式</span>
          <select v-model="draft.default_mode" class="select entry-input entry-default-mode">
            <option v-for="mode in draft.modes" :key="mode.key" :value="mode.key">
              {{ mode.label }}（{{ mode.key }}）
            </option>
          </select>
        </label>
        <label class="entry-field">
          <span class="field-label">看门狗间隔（秒）</span>
          <input v-model.number="draft.interval_s" class="input entry-input" type="number" min="1" max="600" />
        </label>
        <label class="entry-field">
          <span class="field-label">启动超时（秒）</span>
          <input
            v-model.number="draft.startup_timeout_s"
            class="input entry-input"
            type="number"
            min="10"
            max="900"
          />
        </label>
        <label class="entry-field entry-field-row">
          <span class="field-label">看门狗</span>
          <el-switch v-model="draft.watchdog" />
        </label>
      </div>

      <div v-if="draft" class="entry-modes">
        <div class="entry-modes-title">启动方式（key 不可改；本轮不支持新增/删除方式）</div>
        <div v-for="mode in draft.modes" :key="mode.key" class="entry-mode">
          <div class="entry-mode-head">
            <span class="mono">{{ mode.key }}</span>
            <span class="dim">{{ mode.label }}</span>
          </div>
          <label class="entry-field entry-field-wide">
            <span class="field-label">工作目录</span>
            <input v-model="mode.cwd" class="input entry-input mono entry-cwd" type="text" />
          </label>
          <!-- 命令整行、多行：一条带参数的命令换行写更容易核对，单行输入框只会把它截掉一半。 -->
          <label class="entry-field entry-field-wide">
            <span class="field-label">启动命令</span>
            <textarea
              v-model="mode.cmd"
              class="input entry-input mono entry-cmd"
              rows="3"
              spellcheck="false"
              placeholder="例如：dotnet run --project Demo.Server"
            ></textarea>
          </label>
          <label class="entry-field">
            <span class="field-label">声明端口（逗号分隔）</span>
            <input v-model="modePorts[mode.key]" class="input entry-input mono entry-ports" type="text" />
          </label>
          <label class="entry-field">
            <span class="field-label">访问地址</span>
            <input v-model="mode.url" class="input entry-input mono entry-url" type="text" />
          </label>
        </div>
      </div>

      <template #footer>
        <div class="entry-foot">
          <button
            v-if="!entryIsNew"
            class="btn btn-danger entry-delete"
            type="button"
            @click="onDeleteEntry"
          >
            删除条目
          </button>
          <span class="entry-foot-gap"></span>
          <button class="btn" type="button" @click="entryOpen = false">取消</button>
          <button class="btn btn-primary entry-save" type="button" :disabled="entrySaving" @click="onSaveEntry">
            保存
          </button>
        </div>
      </template>
    </AppDialog>

    <AppDialog v-model="legendViewOpen" :title="legendViewTitle || '图例'" width="80%" class="legend-dialog">
      <img v-if="legendViewImage" class="legend-full" :src="legendViewImage" :alt="legendViewTitle" />
    </AppDialog>

    <AppDialog v-model="legendUploadOpen" title="上传图例" width="560px" class="legend-upload-dialog">
      <div class="entry-form">
        <label class="entry-field entry-field-wide">
          <span class="field-label">标题（必填）</span>
          <input
            v-model="legendUploadTitle"
            class="input entry-input legend-title-input"
            type="text"
            placeholder="例如：服务界面总览"
          />
        </label>
        <div class="entry-field entry-field-wide">
          <span class="field-label">图片（≤ 2 MB）</span>
          <!-- 三个入口合成一个可点、可拖、可粘的区域：只给一个裸 file input，
               用户既看不出能拖，也不知道 Ctrl+V 其实可以。 -->
          <input
            ref="legendFileInput"
            class="legend-file-native"
            type="file"
            accept="image/*"
            @change="onLegendFile"
          />
          <div
            class="legend-drop"
            :class="{ 'is-over': legendDragOver, 'has-image': !!legendUploadData }"
            role="button"
            tabindex="0"
            :aria-label="legendUploadData ? '已选择图片，点击可换一张' : '点击选择图片，或拖入、粘贴'"
            @click="pickLegendFile"
            @keydown.enter.prevent="pickLegendFile"
            @keydown.space.prevent="pickLegendFile"
            @dragover.prevent="legendDragOver = true"
            @dragleave.prevent="legendDragOver = false"
            @drop.prevent="onLegendDrop"
          >
            <img
              v-if="legendUploadData"
              class="legend-drop-preview"
              :src="legendUploadData"
              :alt="legendUploadName || '待上传的图例'"
            />
            <template v-else>
              <Icon name="upload" :size="20" />
              <span class="legend-drop-title">点这里选图，或把图片拖进来，或按 Ctrl+V 粘贴</span>
              <span class="legend-drop-hint">支持 png / jpg / webp / svg，单张不超过 2 MB</span>
            </template>
            <button
              v-if="legendUploadData"
              class="btn legend-drop-clear"
              type="button"
              @click.stop="clearLegendFile"
            >
              换一张
            </button>
          </div>
          <p class="field-hint legend-upload-name">
            {{ legendUploadData ? `已选择：${legendUploadName}` : '还没有选择图片' }}
          </p>
        </div>
      </div>
      <template #footer>
        <div class="entry-foot">
          <span class="entry-foot-gap"></span>
          <button class="btn" type="button" @click="legendUploadOpen = false">取消</button>
          <button
            class="btn btn-primary legend-submit"
            type="button"
            :disabled="legendUploading || !legendUploadData"
            @click="onSubmitLegend"
          >
            <Icon name="upload" :size="14" />{{ legendUploading ? '上传中…' : '上传图例' }}
          </button>
        </div>
      </template>
    </AppDialog>
  </div>
</template>
