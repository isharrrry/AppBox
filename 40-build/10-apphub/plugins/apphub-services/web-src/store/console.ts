import { computed, reactive } from 'vue'
import { apiStatus, describeError, request } from '@apphub/sdk'
import * as api from '../api/services'
import type { Health, LogPayload, PortRow, Service, ServiceEvent, TickResult } from '../api/services'

/**
 * 服务和进程插件的唯一状态源（reactive + 模块级函数，不引 pinia）。
 *
 * 为什么轮询定时器也在这里：条目列表、端口表、事件三者要同时刷新，
 * 放到各屏各管一份就会出现「服务页已经 running、端口页还显示旧占用」，
 * 而这两屏说的是同一件事。屏只负责渲染与把错误变成 toast。
 *
 * 与旧壳 `store/console.ts` 的差别：
 * - 删掉了仓库解锁状态与品牌广播（已分别归 apphub-apps / apphub-theme）；
 * - 界面轮询周期从 localStorage 单键迁移到插件设置 `ui_poll_s`
 *   （`GET/PUT /api/plugins/apphub-services/settings`），旧键 `as.apphub.poll`
 *   只在首次迁移时读一次，之后不再双写。
 */

/** 条目列表默认 2 秒一轮：起停的过渡态（starting → running）必须很快看得到。 */
export const CATALOG_INTERVAL_MS = 2000
/** 存活信息 5 秒一轮：界面上的「运行时长」本来就只到秒，再快没有信息增益。 */
export const HEALTH_INTERVAL_MS = 5000
/** 事件窗口：够看清刚才发生了什么，又不至于把内存里的环形缓冲整个搬上来。 */
export const EVENT_LIMIT = 200

/** 旧版界面轮询秒数的 localStorage 键：仅作首次迁移来源与兜底，不再写入。 */
export const POLL_STORAGE_KEY = 'as.apphub.poll'
export const POLL_MIN_S = 1
export const POLL_MAX_S = 30
const DEFAULT_POLL_S = 2
const PLUGIN_ID = 'apphub-services'

/** 插件设置 `ui_poll_s` 生效后的秒数；null = 还没读到设置（先用旧键/缺省兜底）。 */
let uiPollSeconds: number | null = null

function clampPollSeconds(value: unknown): number | null {
  const numeric = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(numeric)) return null
  const rounded = Math.round(numeric)
  if (rounded < POLL_MIN_S || rounded > POLL_MAX_S) return null
  return rounded
}

/** 读旧 localStorage 键（`as.apphub.poll`）：只在插件设置未生效/迁移时用。 */
function legacyPollSeconds(): number | null {
  if (typeof localStorage === 'undefined') return null
  try {
    const raw = localStorage.getItem(POLL_STORAGE_KEY)
    if (raw === null || raw === '') return null
    return clampPollSeconds(raw)
  } catch {
    return null
  }
}

/**
 * 当前的列表轮询间隔（毫秒）。
 *
 * 优先级：插件设置 `ui_poll_s`（已应用） > 旧 localStorage 键 > 缺省 2 秒。
 * 越界或垃圾值一律回落到缺省，避免列表每 0.1 秒刷一次把后端轮询打满。
 */
export function pollIntervalMs(): number {
  if (uiPollSeconds !== null) return uiPollSeconds * 1000
  return (legacyPollSeconds() ?? DEFAULT_POLL_S) * 1000
}

/**
 * 应用插件设置里的 `ui_poll_s`：夹紧到 1~30 秒并立即重建定时器。
 *
 * 由设置 Tab 保存后与 `startPolling()` 读取后调用；非法值回落到默认 2 秒。
 */
export function applyUiPollFromSettings(seconds: unknown): number {
  uiPollSeconds = clampPollSeconds(seconds) ?? DEFAULT_POLL_S
  if (polling && !state.paused) restartTimers()
  return uiPollSeconds
}

/** 改轮询间隔并立即套用（保留旧导出名，供设置组件/测试使用）。 */
export function setPollIntervalSeconds(seconds: number): number {
  const clamped = clampPollSeconds(seconds) ?? DEFAULT_POLL_S
  uiPollSeconds = clamped
  if (polling && !state.paused) restartTimers()
  return clamped
}

export interface ConsoleState {
  services: Service[]
  ports: PortRow[]
  events: ServiceEvent[]
  health: Health | null
  repoRoot: string
  tickIntervalS: number
  warnings: string[]
  /** 首次加载还没回来：与「加载完但是零条目」必须区分，前者不能显示空状态文案。 */
  loading: boolean
  /** 单次列表请求在途，防止 2 秒轮询叠罗汉。 */
  refreshing: boolean
  /** 页面不可见：轮询已暂停，界面要说明「数据可能不新」。 */
  paused: boolean
  ticking: boolean
  /** 有动作在途的条目 id：行内按钮与下拉按它禁用，避免双击起两个进程。 */
  pending: string[]
  lastError: string
  lastSyncAt: number
}

export const state = reactive<ConsoleState>({
  services: [],
  ports: [],
  events: [],
  health: null,
  repoRoot: '',
  tickIntervalS: 0,
  warnings: [],
  loading: true,
  refreshing: false,
  paused: false,
  ticking: false,
  pending: [],
  lastError: '',
  lastSyncAt: 0,
})

/** 后端可达性由 http 层判定，外壳据此显示横幅。 */
export const backendDown = computed(() => apiStatus.backendDown)

/**
 * 服务列表合并（不是整表替换）。
 *
 * 两个原因：一是行对象复用后 Vue 会就地打补丁，行内的下拉焦点、滚动位置不会因为
 * 一次轮询被重建；二是同 id 的行保留引用，`pending` 这类行内瞬态不会闪。
 * 服务端消失的条目必须剔除，否则删掉的条目会永远挂在界面上。
 */
export function mergeServices(prev: Service[], next: Service[]): Service[] {
  const known = new Map(prev.map((item) => [item.id, item]))
  return next.map((incoming) => {
    const existing = known.get(incoming.id)
    if (!existing) return incoming
    Object.assign(existing, incoming)
    return existing
  })
}

/**
 * 事件合并：按 (时刻, 条目, 类型, 内容) 去重后倒序。
 *
 * 事件流是只追加的，每轮拉回来的窗口与上一轮大面积重叠；
 * 直接替换会让整表闪一下，直接拼接会让同一条事件出现十几次。
 */
export function mergeEvents(prev: ServiceEvent[], next: ServiceEvent[], limit = EVENT_LIMIT): ServiceEvent[] {
  const key = (item: ServiceEvent) => `${item.at}|${item.service_id}|${item.kind}|${item.text}`
  const seen = new Set(prev.map(key))
  const merged = prev.slice()
  for (const item of next) {
    const id = key(item)
    if (seen.has(id)) continue
    seen.add(id)
    merged.push(item)
  }
  merged.sort((a, b) => b.at - a.at)
  return merged.slice(0, limit)
}

/** 把服务端返回的单个条目写回列表：动作接口的回包就是最新状态，不必等下一轮轮询。 */
export function applyService(next: Service): void {
  const existing = state.services.find((item) => item.id === next.id)
  if (existing) Object.assign(existing, next)
  else state.services.push(next)
}

function markPending(id: string, on: boolean): void {
  const at = state.pending.indexOf(id)
  if (on && at < 0) state.pending.push(id)
  if (!on && at >= 0) state.pending.splice(at, 1)
}

export function isPending(id: string): boolean {
  return state.pending.includes(id)
}

/** 条目 id → 中文名：事件表按 id 筛，但人读的是条目名。 */
export function labelOf(serviceId: string): string {
  if (!serviceId) return '（全局）'
  return state.services.find((item) => item.id === serviceId)?.label ?? serviceId
}

export async function refreshCatalog(): Promise<void> {
  if (state.refreshing) return
  state.refreshing = true
  try {
    const data = await api.listServices()
    state.services = mergeServices(state.services, data.services)
    state.ports = data.ports
    state.repoRoot = data.repo_root
    state.tickIntervalS = data.tick_interval_s
    state.warnings = data.warnings
    state.lastSyncAt = Date.now()
    state.lastError = ''
  } catch (error) {
    // 轮询失败不弹 toast：后端一断就是每 2 秒一条，横幅说明比刷屏有用。
    state.lastError = describeError(error)
  } finally {
    state.refreshing = false
    state.loading = false
  }
}

export async function refreshHealth(): Promise<void> {
  try {
    state.health = await api.getHealth()
  } catch (error) {
    state.health = null
    state.lastError = describeError(error)
  }
}

/**
 * 事件页自己的筛选条件。
 *
 * **只有事件页（和它触发的「立即检查」刷新）能写它。** 日志抽屉打开某条目时走
 * `fetchServiceEvents`（自带缓冲，不碰这里），否则事件页的筛选会被悄悄换成抽屉里的条目。
 */
let eventFilter = ''

export function currentEventFilter(): string {
  return eventFilter
}

/** 事件页的缓冲：换筛选时不能合并（旧筛选的行会留在表里），同筛选继续合并去重。 */
export async function refreshEvents(serviceId = '', limit = EVENT_LIMIT): Promise<void> {
  try {
    const data = await api.listEvents(serviceId, limit)
    state.events = eventFilter === serviceId ? mergeEvents(state.events, data.events, limit) : data.events
    eventFilter = serviceId
  } catch (error) {
    state.lastError = describeError(error)
  }
}

/**
 * 拉某个条目的事件给抽屉用：结果直接返回，不写 `state.events`、不改 `eventFilter`。
 * 失败原样抛，由抽屉自己处理（例如 6025「事件日志插件未启用」折成空事件）。
 */
export async function fetchServiceEvents(serviceId: string, limit = 50): Promise<ServiceEvent[]> {
  const data = await api.listEvents(serviceId, limit)
  return data.events
}

/* ------------------------------------------------------------ 轮询与可见性 */

let catalogTimer: ReturnType<typeof setInterval> | undefined
let healthTimer: ReturnType<typeof setInterval> | undefined
let polling = false
/**
 * 轮询引用计数：Services.vue 与 Ports.vue 共用同一份定时器；另外启用
 * 接管首页的插件后，服务页会在 `/` 与 `/services` 两个 host 下各持有一个缓存实例。
 * 用引用计数保证任意一个实例卸载（KeepAlive 剪缓存）不会把其它实例还在用的轮询停掉。
 */
let pollingRefs = 0
let pollSyncInFlight = false

function clearTimers(): void {
  if (catalogTimer !== undefined) {
    clearInterval(catalogTimer)
    catalogTimer = undefined
  }
  if (healthTimer !== undefined) {
    clearInterval(healthTimer)
    healthTimer = undefined
  }
}

function restartTimers(): void {
  clearTimers()
  catalogTimer = setInterval(() => void refreshCatalog(), pollIntervalMs())
  healthTimer = setInterval(() => void refreshHealth(), HEALTH_INTERVAL_MS)
}

function pageHidden(): boolean {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden'
}

function onVisibilityChange(): void {
  if (!polling) return
  state.paused = pageHidden()
  if (state.paused) {
    clearTimers()
    return
  }
  // 回到前台立刻拉一次：暂停期间的变化要马上可见，不能先干等一个周期。
  void refreshCatalog()
  void refreshHealth()
  restartTimers()
}

/**
 * 从插件设置同步界面轮询周期（`ui_poll_s`）。
 *
 * - 插件设置尚无写入（revision=0）时，把旧 localStorage 键 `as.apphub.poll` 一次性
 *   迁进插件设置（新键优先；失败静默，沿用旧键/默认值）；
 * - 设置端点不可用（后端未起/未登录）也静默，不打断页面。
 */
async function syncUiPollFromPluginSettings(): Promise<void> {
  try {
    const snapshot = await request<{ values?: Record<string, unknown>; revision?: number }>(
      `/api/plugins/${PLUGIN_ID}/settings`,
    )
    const values = snapshot?.values ?? {}
    const revision = Number(snapshot?.revision ?? 0)
    if (revision === 0) {
      const legacy = legacyPollSeconds()
      if (legacy !== null) {
        try {
          await request(`/api/plugins/${PLUGIN_ID}/settings`, {
            method: 'PUT',
            body: { patch: { ui_poll_s: legacy } },
          })
          applyUiPollFromSettings(legacy)
          return
        } catch {
          // 迁移失败退回常规值，不影响轮询
        }
      }
    }
    applyUiPollFromSettings(values.ui_poll_s ?? DEFAULT_POLL_S)
  } catch {
    // 设置端点不可用：沿用旧 localStorage 或默认值，静默
    applyUiPollFromSettings(legacyPollSeconds() ?? DEFAULT_POLL_S)
  }
}

export function startPolling(): void {
  pollingRefs += 1
  if (polling) return
  polling = true
  document.addEventListener('visibilitychange', onVisibilityChange)
  // 启动时只建定时器，首屏立即刷新由屏幕自己的 onMounted 按需触发（避免重复拉一次）。
  state.paused = pageHidden()
  if (!state.paused) restartTimers()
  if (!pollSyncInFlight) {
    pollSyncInFlight = true
    void syncUiPollFromPluginSettings().finally(() => {
      pollSyncInFlight = false
    })
  }
}

export function stopPolling(): void {
  pollingRefs = Math.max(0, pollingRefs - 1)
  if (pollingRefs > 0 || !polling) return
  polling = false
  document.removeEventListener('visibilitychange', onVisibilityChange)
  clearTimers()
}

/* ------------------------------------------------------------ 动作 */

async function withPending(id: string, run: () => Promise<Service>): Promise<Service> {
  markPending(id, true)
  try {
    const next = await run()
    applyService(next)
    return next
  } finally {
    markPending(id, false)
  }
}

export function startService(id: string, options: { mode?: string; force?: boolean } = {}): Promise<Service> {
  return withPending(id, () => api.startService(id, options))
}

export function stopService(id: string): Promise<Service> {
  return withPending(id, () => api.stopService(id))
}

export function restartService(id: string, options: { mode?: string } = {}): Promise<Service> {
  return withPending(id, () => api.restartService(id, options))
}

export function changeMode(id: string, mode: string): Promise<Service> {
  return withPending(id, () => api.setMode(id, mode))
}

export function toggleWatchdog(id: string, enabled: boolean): Promise<Service> {
  return withPending(id, () => api.setWatchdog(id, enabled))
}

/**
 * 手动跑一轮巡检。
 *
 * 手动与看门狗线程共用同一把锁：撞车时后端回 `busy:true`（本轮跳过），
 * 这不是错误，界面要说清楚是「上一轮还没跑完」。
 */
export async function runTick(): Promise<TickResult> {
  if (state.ticking) throw new Error('上一轮「立即检查」还没结束')
  state.ticking = true
  try {
    const result = await api.runTick()
    await refreshCatalog()
    await refreshEvents(eventFilter)
    return result
  } finally {
    state.ticking = false
  }
}

export function loadLog(id: string, lines = 200): Promise<LogPayload> {
  return api.getLog(id, lines)
}

/** 只为测试与「切换插件后重连」准备：清空到首屏状态。 */
export function resetConsoleState(): void {
  // 仅测试/重连场景：把共享轮询引用计数一并归零并停止定时器，避免残留计数让后续 start/stop 错位。
  pollingRefs = 0
  if (polling) {
    polling = false
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
    clearTimers()
  }
  state.services = []
  state.ports = []
  state.events = []
  state.health = null
  state.repoRoot = ''
  state.tickIntervalS = 0
  state.warnings = []
  state.loading = true
  state.refreshing = false
  state.paused = false
  state.ticking = false
  state.pending = []
  state.lastError = ''
  state.lastSyncAt = 0
  eventFilter = ''
  uiPollSeconds = null
  apiStatus.backendDown = false
}
