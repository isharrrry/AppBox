import { computed, defineComponent, h, reactive, type Component, type ComputedRef } from 'vue'
import type { RouteLocationNormalizedLoaded } from 'vue-router'
import { describeError, request } from '@/api/http'

// 主题三态控制器已迁入 apphub-theme 插件；壳只保留最小读写（供 ctx.theme 钩子与首帧键名兼容），
// 不再 import 旧 lib/theme.ts（计划 §4.8 第 5 条：壳移除对 theme.ts 控制器的 import）。
export type ThemeMode = 'auto' | 'light' | 'dark'
const SHELL_THEME_KEY = 'as.apphub.theme'

function normalizeShellTheme(value: unknown): ThemeMode {
  return value === 'light' || value === 'dark' ? value : 'auto'
}
import type { PluginBrand, PluginSearchProvider } from '@/plugin-sdk/ctx'
import type {
  PluginInfo,
  PluginRouteContribution,
  PluginsPayload,
  ShellHealth,
} from '@/plugin-sdk/types'
import { router } from '@/router'
import PluginView from '@/ui/PluginView.vue'

/**
 * 前端壳的运行时 store（FE-SHELL-CORE）。
 *
 * 设计口径（对齐插件化计划 §4.3/§4.8 与 FE-SHELL 固定导出名）：
 * - 状态全部放在模块级 `reactive`，UI 直接 import，不引 pinia；
 * - 导航、设置 Tab、槽位、搜索都从 `GET /api/plugins` 同一份快照派生，
 *   不再从 `router.getRoutes()` 或 `store/console.ts` 猜页面；
 * - 动态路由用 `router.addRoute` 的返回值（remover）成组增删：
 *   每次 `installPluginRoutes()` 先把上一次挂的插件路由全部移除，再按最新快照挂一遍，
 *   这样禁用/卸载/route_overrides 切换都不会留下「幽灵路由」；
 * - 后端连接状态只由 `api/http.ts` 的 `apiStatus` 管：这里失败只记 `loadError`，
 *   不额外制造「后端断开」横幅，避免两处各说各话。
 */

/** 5 秒心跳：与 /api/health 的 `plugins_revision` 配合，最迟 5s 发现插件变化。 */
export const SHELL_POLL_INTERVAL_MS = 5000

/** 非 GET 成功后防抖重拉 `/api/plugins` 的间隔（§4.3）。 */
export const PLUGINS_REFRESH_DEBOUNCE_MS = 300

/** 全局搜索最多展示的结果条数（与旧 Shell 的 SEARCH_LIMIT 保持一致）。 */
export const SEARCH_RESULT_LIMIT = 8

export interface ShellBrand {
  title: string
  subtitle: string
  logo: string
}

export interface ShellState {
  health: ShellHealth | null
  plugins: PluginInfo[]
  revision: number
  /** 至少成功拉取过一次 /api/plugins。 */
  ready: boolean
  /** 最近一次 /api/plugins 失败原因；成功后清空。只给 UI 做轻提示，不代替后端断连横幅。 */
  loadError: string
  profile: string
  safeMode: boolean
  rootClaimed: boolean
  /** 后端 /api/plugins 载荷里的壳诊断、提供方选择与路由主用（插件管理 Tab 可直接读）。 */
  diagnostics: Array<Record<string, unknown>>
  preferredProviders: Record<string, string>
  routeOverrides: Record<string, string>
  brand: ShellBrand
}

const DEFAULT_BRAND: ShellBrand = { title: '部署中枢', subtitle: 'apphub', logo: '' }

export const shellState = reactive<ShellState>({
  health: null,
  plugins: [],
  revision: 0,
  ready: false,
  loadError: '',
  profile: '',
  safeMode: false,
  rootClaimed: false,
  diagnostics: [],
  preferredProviders: {},
  routeOverrides: {},
  brand: { ...DEFAULT_BRAND },
})

/* ------------------------------------------------------------ 插件快照与 epoch */

/**
 * `pluginEpoch(pluginId)`：该插件的版本或运行态每变化一次就 +1。
 *
 * 用途：插件禁用/卸载/切版本或 route_overrides 变化后，父层把这枚数字拼进 `:key`，
 * 强制销毁 KeepAlive / 路由缓存里的旧实例，避免旧组件继续订阅旧后端上下文。
 */
const pluginEpochs = reactive<Record<string, number>>({})
/** 上一次观察到的 `<version>|<status>` 签名，不参与响应式（只在加载时做比较）。 */
const pluginSignatures = new Map<string, string>()

function bumpEpoch(pluginId: string): void {
  pluginEpochs[pluginId] = (pluginEpochs[pluginId] ?? 0) + 1
}

export function pluginEpoch(pluginId: string): number {
  return pluginEpochs[pluginId] ?? 0
}

/**
 * 插件路由宿主组件名：带插件 id、路由 path 与当前 epoch。
 * KeepAlive 的 include 匹配的就是这个名字；epoch 变化后名字随之变化，
 * 旧缓存会在下一轮 include 收缩时被剪掉并触发 PluginView 卸载 / ctx.dispose。
 */
export function routeHostName(pluginId: string, path: string): string {
  const safeName = `${pluginId}__${path}`.replace(/[^a-zA-Z0-9]/g, '_')
  return `PluginRouteHost_${safeName}_e${pluginEpoch(pluginId)}`
}

/**
 * 当前路由 matched 的宿主组件是否仍对应当前插件快照与 epoch。
 *
 * 外壳在 RouterView 里用它做门控：插件被禁用/卸载、route_overrides 撤走路由、
 * 或版本切换让 epoch 变化时，旧 route record 仍会短暂留在 currentRoute.matched 里；
 * 若此时继续渲染，就会给已被禁用的插件重新挂一个 PluginView（旧 ctx dispose 完又新建）。
 * 返回 false 时先不渲染旧组件，等 `installPluginRoutes()` 发起的 `router.replace()` 落地。
 */
export function isRouteMatchedCurrent(route: RouteLocationNormalizedLoaded): boolean {
  const meta = route.meta as Record<string | number | symbol, unknown> | undefined
  const pluginId = typeof meta?.pluginId === 'string' ? meta.pluginId : ''
  // 壳自身静态页（设置、欢迎页）不走插件宿主校验。
  if (!pluginId) return true
  const plugin = pluginsOf().find((item) => item.id === pluginId)
  if (!plugin || !isRenderablePlugin(plugin)) return false
  const last = route.matched[route.matched.length - 1]
  const component = last?.components?.default as unknown as Component | undefined
  if (!component) return false
  // matched 里的宿主必须是本轮 install 产出的对象：同一 epoch 下 entryUrl/webCssUrl 变了
  // 也会生成新宿主，旧 record 即使组件名相同也不能继续用。
  if (!activeHostComponents.has(component)) return false
  // 用 matched record 的声明路径（如 `/detail/:id`）而不是实际地址（`/detail/123`）：
  // 宿组件名与 manifest 贡献的 path 是按声明路径生成的，两者必须同口径。
  const declaredPath = typeof last?.path === 'string' ? last.path : route.path
  if ((component as { name?: string }).name !== routeHostName(pluginId, declaredPath)) return false
  return (plugin.contributes?.routes ?? []).some((item) => {
    if (!item || item.effective !== true) return false
    return String(item.mountPath || item.path || '') === declaredPath
  })
}

function syncPluginEpochs(plugins: PluginInfo[]): void {
  const incoming = new Set(plugins.map((plugin) => plugin.id))
  // 从快照里消失的插件（卸载/被扫描剔除）：清掉签名并递增一次 epoch，
  // 将来重新安装同版本时能拿到新 epoch，旧实例不会复用。
  for (const id of [...pluginSignatures.keys()]) {
    if (!incoming.has(id)) {
      pluginSignatures.delete(id)
      bumpEpoch(id)
    }
  }
  for (const plugin of plugins) {
    const signature = `${plugin.version ?? ''}|${plugin.status ?? ''}`
    const previous = pluginSignatures.get(plugin.id)
    if (previous === signature) continue
    pluginSignatures.set(plugin.id, signature)
    bumpEpoch(plugin.id)
  }
}

/** 运行态为 active/inactive 的插件才渲染其贡献（后端已过滤，这里再守一道）。 */
function isRenderablePlugin(plugin: PluginInfo): boolean {
  return plugin.status === 'active' || plugin.status === 'inactive'
}

function pluginsOf(): PluginInfo[] {
  return Array.isArray(shellState.plugins) ? shellState.plugins : []
}

/* ------------------------------------------------------------ 拉取与轮询 */

/** 用单调序号保证并发响应只认最后一次请求，避免旧回包盖掉新快照。 */
let refreshSeq = 0

export async function refreshPlugins(): Promise<void> {
  const seq = ++refreshSeq
  try {
    const data = await request<PluginsPayload>('/api/plugins')
    if (seq !== refreshSeq) return
    applyPluginsPayload(data)
  } catch (error) {
    if (seq !== refreshSeq) return
    // 保留旧快照与已挂路由：短暂断连不应该把界面瞬间清空。
    // 后端不可达由 apiStatus / 外壳横幅统一提示，这里只留一条可读原因。
    shellState.loadError = describeError(error)
  }
}

function applyPluginsPayload(data: PluginsPayload | null | undefined): void {
  const payload = data && typeof data === 'object' ? data : ({} as PluginsPayload)
  const plugins = Array.isArray(payload.plugins)
    ? payload.plugins.filter((item): item is PluginInfo => Boolean(item && typeof item.id === 'string'))
    : []

  syncPluginEpochs(plugins)

  shellState.plugins = plugins
  if (typeof payload.revision === 'number' && Number.isFinite(payload.revision)) {
    shellState.revision = payload.revision
  }
  shellState.rootClaimed = Boolean(payload.root_claimed)
  if (typeof payload.profile === 'string') shellState.profile = payload.profile
  shellState.safeMode = Boolean(payload.safe_mode)
  shellState.diagnostics = Array.isArray(payload.diagnostics) ? (payload.diagnostics as Array<Record<string, unknown>>) : []
  shellState.preferredProviders =
    payload.preferred_providers && typeof payload.preferred_providers === 'object'
      ? { ...payload.preferred_providers }
      : {}
  shellState.routeOverrides =
    payload.route_overrides && typeof payload.route_overrides === 'object'
      ? { ...payload.route_overrides }
      : {}
  shellState.ready = true
  shellState.loadError = ''

  installPluginRoutes()
}

/**
 * 拉一次 `/api/health`，写入 `shellState.health`。
 *
 * 心跳是「插件变化」的唯一跨页同步通道：发现 `plugins_revision` 与本地 `revision` 不同，
 * 立刻重拉 `/api/plugins`（新装、启停、provider/route 变更都靠这一下收敛）。
 */
export async function refreshHealth(): Promise<void> {
  try {
    const health = await request<ShellHealth>('/api/health')
    if (!health || typeof health !== 'object') return
    shellState.health = health
    if (typeof health.profile === 'string' && health.profile) shellState.profile = health.profile
    if (typeof health.safe_mode === 'boolean') shellState.safeMode = health.safe_mode
    if (typeof health.plugins_revision === 'number' && health.plugins_revision !== shellState.revision) {
      await refreshPlugins()
    }
  } catch {
    // 健康检查失败同样交给 apiStatus 管；这里不写 loadError，避免和 /api/plugins 的错误互相覆盖。
  }
}

let pollTimer: ReturnType<typeof setInterval> | null = null
let pollingActive = false
let visibilityBound = false

function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden'
}

function clearPollTimer(): void {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function armPollTimer(): void {
  if (pollTimer !== null) return
  pollTimer = setInterval(() => {
    // 不可见时理论上定时器已经停掉；这里再判一次，防止某些环境里 visibilitychange 没派发。
    if (isDocumentHidden()) return
    void refreshHealth()
  }, SHELL_POLL_INTERVAL_MS)
}

function onVisibilityChange(): void {
  if (!pollingActive) return
  if (isDocumentHidden()) {
    // 后台标签页不空转心跳：长期驻留的后台页省掉无意义的请求。
    clearPollTimer()
    return
  }
  // 回前台：先补拉一次（后台期间的变化立即同步），再恢复 5s 节拍。
  armPollTimer()
  void refreshHealth()
}

/** 开始 5s 心跳（幂等）。页面隐藏时自动暂停，回前台立即补拉。 */
export function startShellPolling(): void {
  if (pollingActive) {
    if (!isDocumentHidden()) armPollTimer()
    return
  }
  pollingActive = true
  if (typeof document !== 'undefined' && !visibilityBound) {
    document.addEventListener('visibilitychange', onVisibilityChange)
    visibilityBound = true
  }
  if (!isDocumentHidden()) {
    armPollTimer()
    void refreshHealth()
  }
}

export function stopShellPolling(): void {
  pollingActive = false
  clearPollTimer()
  if (visibilityBound && typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', onVisibilityChange)
    visibilityBound = false
  }
}

let notifyTimer: ReturnType<typeof setTimeout> | null = null

/** 写操作成功后的 300ms 防抖刷新：一屏内连续保存多次只重拉一次插件快照。 */
export function notifyPluginsChanged(): void {
  if (notifyTimer !== null) clearTimeout(notifyTimer)
  notifyTimer = setTimeout(() => {
    notifyTimer = null
    void refreshPlugins()
  }, PLUGINS_REFRESH_DEBOUNCE_MS)
}

/* ------------------------------------------------------------ 动态路由 */

/** 上一次 `installPluginRoutes()` 挂上的全部动态路由 remover（插件路由 + 欢迎页）。 */
const routeRemovers: Array<() => void> = []
/**
 * 路由宿主组件缓存（key = hostName + 入口/导出描述）。
 *
 * 每次 refreshPlugins 都会重装动态路由；若每次都 `defineComponent` 新建对象，Vue Router
 * 的 route record 会指向新组件对象，而 KeepAlive 里缓存的是旧对象 → 回到同一路由时
 * cache key（vnode.type）不匹配，轻则丢缓存、重则激活旧 vnode 时类型不一致报错。
 * 相同 hostName（含 pluginEpoch）与入口描述下复用同一组件对象，热更新/禁用时 epoch 变化
 * 自然生成新对象并剪掉旧缓存。
 */
const hostComponentCache = new Map<string, Component>()
/** 当前这轮 `installPluginRoutes()` 生成的宿主组件集合；用于校验路由 matched 是否仍是现行宿主。 */
const activeHostComponents = new Set<Component>()

function removeInstalledRoutes(): void {
  // 逆序移除，与安装顺序相反；单个 remover 失败不影响其余路由清理。
  for (const remove of routeRemovers.splice(0).reverse()) {
    try {
      remove()
    } catch {
      // 路由可能已被别的代码移除：忽略即可。
    }
  }
}

function normalizeMode(mode: unknown): 'component' | 'mount' {
  return mode === 'mount' ? 'mount' : 'component'
}

function defaultExportForMode(mode: 'component' | 'mount'): string {
  return mode === 'mount' ? 'mount' : 'default'
}

interface EffectiveRoute {
  plugin: PluginInfo
  route: PluginRouteContribution
  path: string
}

function collectEffectiveRoutes(): EffectiveRoute[] {
  const result: EffectiveRoute[] = []
  const seenPaths = new Set<string>()
  for (const plugin of pluginsOf()) {
    if (!isRenderablePlugin(plugin)) continue
    for (const route of plugin.contributes?.routes ?? []) {
      if (!route || route.effective !== true) continue
      const path = String(route.mountPath || route.path || '')
      // 只挂根路径开头的静态路由；脏数据跳过，避免一个错误 manifest 把整张路由表带崩。
      if (!path.startsWith('/')) continue
      if (seenPaths.has(path)) continue
      seenPaths.add(path)
      result.push({ plugin, route, path })
    }
  }
  return result
}

/**
 * 按当前 `shellState.plugins` 重算插件路由与根路由。
 *
 * 步骤：移除旧插件路由 → 挂所有 `effective === true` 的路由 →
 * 若没有任何插件真正占住 `/`（且后端 `root_claimed` 为 false），补挂通用架子欢迎页。
 */
export function installPluginRoutes(): void {
  removeInstalledRoutes()

  const effectiveRoutes = collectEffectiveRoutes()
  let claimedByRoute = false
  const nextHostCache = new Map<string, Component>()

  for (const { plugin, route, path } of effectiveRoutes) {
    if (path === '/') claimedByRoute = true
    const mode = normalizeMode(route.mode)
    const componentExport = route.componentExport || defaultExportForMode(mode)
    const entryUrl = route.entryUrl || plugin.entryUrl || ''
    const routeName = `plugin:${plugin.id}:${path}`

    // 宿主组件名带上 route path 与 epoch：KeepAlive 的 include 由有效插件 keepAlive 路由的宿主名派生，
    // epoch 变化（版本/启停/卸载）后名字变化，旧缓存自动被 KeepAlive 剪掉并触发 dispose。
    const epoch = pluginEpoch(plugin.id)
    const hostName = routeHostName(plugin.id, path)
    const hostCacheKey = `${hostName}|${entryUrl}|${mode}|${componentExport}|${plugin.version}|${plugin.webCssUrl ?? ''}`
    let host = hostComponentCache.get(hostCacheKey)
    if (!host) {
      host = defineComponent({
        name: hostName,
        // 宿主创建时就把 epoch/入口/版本固化成常量，不在 render 里读响应式 epoch：
        // 旧宿主被 KeepAlive 暂存等待剪缓存期间，即使 epoch 已递增也不会被触发重渲染；
        // 否则会在缓存里再挂一个新的 PluginView（等于给已禁用插件新建 ctx）。
        // 版本/状态变化由 `routeHostCurrent` 门控 + `router.replace` 切换到新宿主实例完成。
        render: () =>
          h(PluginView, {
            key: `${plugin.id}:${plugin.version}:${epoch}`,
            pluginId: plugin.id,
            entryUrl,
            mode,
            componentExport,
            pluginVersion: plugin.version,
            pluginEpoch: epoch,
            webCssUrl: plugin.webCssUrl ?? '',
          }),
      })
    }
    nextHostCache.set(hostCacheKey, host)

    try {
      const remover = router.addRoute({
        path,
        name: routeName,
        component: host,
        meta: {
          title: route.title || plugin.name || plugin.id,
          keywords: Array.isArray(route.keywords) ? route.keywords : [],
          pluginId: plugin.id,
          keepName: route.keepAlive ? hostName : '',
        },
      })
      routeRemovers.push(remover)
    } catch {
      // 单条非法路由不阻塞其他插件挂载。
    }
  }

  // 后端 root_claimed 与前端实际挂载结果任一为真，都视为「首页已被插件接走」：
  // 此时不挂欢迎页，免得首页先闪一下「尚未安装会认领首页的插件」。
  const rootTaken = claimedByRoute || shellState.rootClaimed
  if (!rootTaken) {
    try {
      // 动态 import 既拆掉首屏包，也断开 shell.ts ↔ PluginWelcome.vue 的静态循环依赖。
      const remover = router.addRoute({
        path: '/',
        name: 'shell:welcome',
        component: () => import('@/screens/PluginWelcome.vue'),
        meta: { title: '通用架子' },
      })
      routeRemovers.push(remover)
    } catch {
      // 同上：欢迎页挂不上时至少不让壳启动失败。
    }
  }
  hostComponentCache.clear()
  activeHostComponents.clear()
  for (const [key, value] of nextHostCache) {
    hostComponentCache.set(key, value)
    activeHostComponents.add(value)
  }

  refreshCurrentRouteIfStale()
}

/**
 * 动态路由重装后校准当前地址：
 * - 普通刷新（插件仍在、版本未变）时，router.resolve 得到的末级 record 与当前 matched
 *   指向同一宿主组件，说明旧 record 仍然可用，不触发多余导航；
 * - 当前插件被禁用/卸载/切版本/path 被别的插件接管时，旧 record 已失效或宿主已换，
 *   重新导航到当前 fullPath：若仍被别的插件认领就落到新插件页，否则由 catch-all
 *   重定向回首页（根路由尚未挂载时回设置），不会把人留在已禁用的插件页上。
 */
function refreshCurrentRouteIfStale(): void {
  const current = router.currentRoute.value
  if (!current.matched.length) return
  const last = current.matched[current.matched.length - 1]
  if (!last?.name) return
  const resolved = router.resolve(current.fullPath)
  const resolvedLast = resolved.matched[resolved.matched.length - 1]
  if (!resolvedLast) {
    void router.replace(current.fullPath).catch(() => undefined)
    return
  }
  const oldComponent = last.components?.default
  const newComponent = resolvedLast.components?.default
  const unchanged =
    resolved.path === current.path &&
    resolvedLast.name === last.name &&
    newComponent === oldComponent &&
    resolvedLast.meta?.pluginId === last.meta?.pluginId &&
    (resolvedLast.meta?.keepName ?? '') === (last.meta?.keepName ?? '') &&
    resolvedLast.meta?.title === last.meta?.title
  if (unchanged) return
  void router.replace(current.fullPath).catch(() => undefined)
}

/* ------------------------------------------------------------ 导航 / 设置 Tab / 槽位 */

export interface ShellNavItem {
  path: string
  label: string
  icon: string
  group: string
  order: number
  pluginId: string
}

export interface ShellSettingsTabItem {
  id: string
  title: string
  icon: string
  order: number
  pluginId: string
  isCore: boolean
  status: string
  entryUrl: string
  mode: string
  componentExport: string
  /** 原始声明里是否给了 componentExport（未给且给了 schema 时走壳 schema 表单）。 */
  hasComponent: boolean
  /** 插件版本与样式地址（设置 Tab 的 PluginView 直接消费，不再回头翻 shellState.plugins）。 */
  pluginVersion: string
  webCssUrl: string
  /** manifest.settingsTabs[0].schema（纯偏好自动表单）。 */
  schema: Record<string, unknown> | null
}

export interface ShellSlotEntry {
  pluginId: string
  version: string
  slot: string
  entryMode: 'component' | 'mount'
  componentExport: string
  entryUrl: string
  webCssUrl: string
  pluginEpoch: number
}

const SETTINGS_PATH = '/settings'

/**
 * 侧栏导航：所有 active/inactive 插件 `visible !== false` 的 nav 合并去重（path 唯一），
 * 按 `(order, path)` 排序，最后固定追加「设置」。
 */
export const navItems: ComputedRef<ShellNavItem[]> = computed(() => {
  const merged: ShellNavItem[] = []
  for (const plugin of pluginsOf()) {
    if (!isRenderablePlugin(plugin)) continue
    for (const item of plugin.contributes?.nav ?? []) {
      if (!item || typeof item.path !== 'string' || !item.path.startsWith('/')) continue
      if (item.visible === false) continue
      // `/settings` 是壳保留路径，插件不得占用（manifest 校验也会拦，这里再兜一道）。
      if (item.path === SETTINGS_PATH) continue
      const order = typeof item.order === 'number' && Number.isFinite(item.order) ? item.order : 100
      merged.push({
        path: item.path,
        label: item.label || item.path,
        icon: item.icon || 'layers',
        group: item.group || '',
        order,
        pluginId: item.pluginId || plugin.id,
      })
    }
  }
  merged.sort((a, b) => a.order - b.order || a.path.localeCompare(b.path))

  const seen = new Set<string>()
  const unique: ShellNavItem[] = []
  for (const item of merged) {
    if (seen.has(item.path)) continue
    seen.add(item.path)
    unique.push(item)
  }

  // 设置固定最后：order 用 MAX_SAFE_INTEGER 保证排序语义上永远是最后一项。
  unique.push({
    path: SETTINGS_PATH,
    label: '设置',
    icon: 'gear',
    group: '系统',
    order: Number.MAX_SAFE_INTEGER,
    pluginId: '',
  })
  return unique
})

const CORE_SETTINGS_TABS: ShellSettingsTabItem[] = [
  {
    id: 'general',
    title: '通用与访问',
    icon: 'gear',
    order: 0,
    pluginId: '',
    isCore: true,
    status: 'active',
    entryUrl: '',
    mode: 'component',
    componentExport: '',
    hasComponent: false,
    pluginVersion: '',
    webCssUrl: '',
    schema: null,
  },
  {
    id: 'plugin-manager',
    title: '插件管理',
    icon: 'chip',
    order: 10,
    pluginId: '',
    isCore: true,
    status: 'active',
    entryUrl: '',
    mode: 'component',
    componentExport: '',
    hasComponent: false,
    pluginVersion: '',
    webCssUrl: '',
    schema: null,
  },
]

/**
 * 设置 Tab：固定「通用与访问」「插件管理」+ 各 active/inactive 插件的 settingsTabs。
 * 排序 `(isCore ? 0 : 1, order, id)`；与核心 Tab 同 id 的插件项直接让位。
 */
export const settingsTabItems: ComputedRef<ShellSettingsTabItem[]> = computed(() => {
  const items: ShellSettingsTabItem[] = CORE_SETTINGS_TABS.map((tab) => ({ ...tab }))
  const seen = new Set(items.map((tab) => tab.id))

  for (const plugin of pluginsOf()) {
    if (!isRenderablePlugin(plugin)) continue
    for (const tab of plugin.contributes?.settingsTabs ?? []) {
      if (!tab) continue
      const id = String(tab.id || plugin.id || '')
      if (!id || seen.has(id)) continue
      seen.add(id)
      const mode = normalizeMode(tab.mode)
      const rawComponentExport = typeof tab.componentExport === 'string' ? tab.componentExport.trim() : ''
      items.push({
        id,
        title: tab.title || plugin.name || id,
        icon: tab.icon || 'gear',
        order: typeof tab.order === 'number' && Number.isFinite(tab.order) ? tab.order : 100,
        pluginId: plugin.id,
        isCore: false,
        status: plugin.status,
        entryUrl: tab.entryUrl || plugin.entryUrl || '',
        mode,
        componentExport: rawComponentExport || defaultExportForMode(mode),
        hasComponent: Boolean(rawComponentExport),
        pluginVersion: plugin.version || '',
        webCssUrl: plugin.webCssUrl || '',
        schema: (tab.schema && typeof tab.schema === 'object' ? (tab.schema as Record<string, unknown>) : null),
      })
    }
  }

  items.sort((a, b) => {
    const coreDelta = (a.isCore ? 0 : 1) - (b.isCore ? 0 : 1)
    if (coreDelta !== 0) return coreDelta
    if (a.order !== b.order) return a.order - b.order
    return a.id.localeCompare(b.id)
  })
  return items
})

/**
 * 槽位条目：按 `(priority, pluginId)` 排序后返回给 `PluginSlot.vue`。
 *
 * 槽位注入方式 `mode`（append/prepend/replace/block/hide）只属于槽位求值器：
 * 这里只过滤 `hide`，再把组件形态 `entryMode` 映射成 PluginView 的 `mode`。
 */
export function slotEntries(slot: string): ShellSlotEntry[] {
  const entries: Array<ShellSlotEntry & { priority: number }> = []
  for (const plugin of pluginsOf()) {
    if (!isRenderablePlugin(plugin)) continue
    for (const contribution of plugin.contributes?.slots ?? []) {
      if (!contribution || contribution.slot !== slot) continue
      if (contribution.mode === 'hide') continue
      const entryMode = normalizeMode(contribution.entryMode)
      entries.push({
        pluginId: plugin.id,
        version: plugin.version,
        slot: contribution.slot,
        entryMode,
        componentExport: contribution.componentExport || defaultExportForMode(entryMode),
        entryUrl: contribution.entryUrl || plugin.entryUrl || '',
        webCssUrl: plugin.webCssUrl ?? '',
        pluginEpoch: pluginEpoch(plugin.id),
        priority:
          typeof contribution.priority === 'number' && Number.isFinite(contribution.priority)
            ? contribution.priority
            : 100,
      })
    }
  }
  entries.sort((a, b) => a.priority - b.priority || a.pluginId.localeCompare(b.pluginId))
  return entries.map(({ priority: _priority, ...entry }) => entry)
}

/* ------------------------------------------------------------ 全局搜索 */

const searchProviders = reactive(new Map<string, PluginSearchProvider>())

/**
 * 插件注册搜索源；返回退订函数（`ctx.dispose()` 时由 ctx 自动调用）。
 * 同插件重复注册时后一次覆盖前一次；旧 provider 的退订不会误删新 provider。
 */
export function registerSearchProvider(pluginId: string, provider: PluginSearchProvider): () => void {
  if (!pluginId || typeof provider !== 'function') return () => undefined
  searchProviders.set(pluginId, provider)
  return () => {
    if (searchProviders.get(pluginId) === provider) searchProviders.delete(pluginId)
  }
}

export interface ShellSearchResult {
  key: string
  kind: string
  title: string
  hint: string
  path: string
  anchor: string
  score: number
}

function normalizeQueryText(value: unknown): string {
  return String(value ?? '').trim().toLowerCase()
}

function scorePageQuery(query: string, title: string, hint: string, path: string, keywords: string[]): number {
  const lowerTitle = title.toLowerCase()
  if (!lowerTitle) return 0
  if (lowerTitle === query) return 100
  if (lowerTitle.startsWith(query)) return 90
  const titleAt = lowerTitle.indexOf(query)
  if (titleAt >= 0) return 70 - Math.min(titleAt, 20)
  if (keywords.some((word) => word.toLowerCase().includes(query))) return 50
  if (hint.toLowerCase().includes(query)) return 40
  if (path.toLowerCase().includes(query)) return 30
  return 0
}

/**
 * 全局搜索：内置页面源（navItems + settingsTabItems）+ 插件注册的 provider。
 *
 * 返回按 score 降序截断 8 条；空查询返回 []。
 * 页面源的结果 kind 固定为 `'page'`，UI 按 kind 映射图标（页面默认 arrowRight）。
 */
export function runSearch(query: string): ShellSearchResult[] {
  const q = normalizeQueryText(query)
  if (!q) return []

  // 导航项对应路由的 keywords（如「进程」屏仍可用「端口」搜到）。
  const keywordsByPath = new Map<string, string[]>()
  for (const plugin of pluginsOf()) {
    if (!isRenderablePlugin(plugin)) continue
    for (const route of plugin.contributes?.routes ?? []) {
      // 只有实际挂载的路由才贡献搜索关键词：被替换/冲突未生效的路由
      // （如首页被其它插件占用后的原服务路由）不能把关键词错绑到当前占用该路径的页面上。
      if (!route || route.effective !== true) continue
      const path = String(route.mountPath || route.path || '')
      if (!path || !Array.isArray(route.keywords) || !route.keywords.length) continue
      keywordsByPath.set(path, route.keywords)
    }
  }

  const results: ShellSearchResult[] = []

  for (const item of navItems.value) {
    const hint = `页面 · ${item.path}`
    const score = scorePageQuery(q, item.label, hint, item.path, keywordsByPath.get(item.path) ?? [])
    if (score <= 0) continue
    results.push({
      key: `page:${item.path}`,
      kind: 'page',
      title: item.label,
      hint,
      path: item.path,
      anchor: '',
      score,
    })
  }

  for (const tab of settingsTabItems.value) {
    const path = `/settings?tab=${tab.id}`
    const hint = `页面 · ${path}`
    const score = scorePageQuery(q, tab.title, hint, path, [])
    if (score <= 0) continue
    results.push({
      key: `page:settings:${tab.id}`,
      kind: 'page',
      title: tab.title,
      hint,
      path,
      anchor: '',
      score,
    })
  }

  for (const [pluginId, provider] of searchProviders.entries()) {
    let hits: ReturnType<PluginSearchProvider> = []
    try {
      hits = provider(query) ?? []
    } catch {
      // 单个插件搜索源异常不能拖垮整个搜索框。
      continue
    }
    if (!Array.isArray(hits)) continue
    for (const hit of hits) {
      if (!hit || typeof hit !== 'object') continue
      const title = String(hit.title ?? '')
      const hint = String(hit.hint ?? '')
      const path = String(hit.path ?? '')
      const anchor = String(hit.anchor ?? '')
      const computedScore = scorePageQuery(q, title, hint, path, [])
      const providedScore =
        typeof hit.score === 'number' && Number.isFinite(hit.score) ? hit.score : undefined
      results.push({
        key: hit.key || `${pluginId}:${hit.kind || 'plugin'}:${path}:${title}`,
        kind: hit.kind || 'plugin',
        title,
        hint,
        path,
        anchor,
        // 插件自带 score 时尊重它；没给则按同一套匹配规则打分，完全不匹配也给 1 分保留下来。
        score: providedScore ?? (computedScore > 0 ? computedScore : 1),
      })
    }
  }

  // 同 key 去重（保留分数最高的那条），再按 score 降序 + key 稳定排序。
  const bestByKey = new Map<string, ShellSearchResult>()
  for (const item of results) {
    const existing = bestByKey.get(item.key)
    if (!existing || item.score > existing.score) bestByKey.set(item.key, item)
  }

  return [...bestByKey.values()]
    .sort((a, b) => b.score - a.score || a.kind.localeCompare(b.kind) || a.key.localeCompare(b.key))
    .slice(0, SEARCH_RESULT_LIMIT)
}

/* ------------------------------------------------------------ 品牌与主题 */

/** 插件 id → 品牌；Map 的插入顺序即「应用先后」，后应用的插件覆盖前面的字段。 */
const brandByPlugin = new Map<string, PluginBrand>()

function recomputeBrand(): void {
  const next: ShellBrand = { ...DEFAULT_BRAND }
  for (const brand of brandByPlugin.values()) {
    if (typeof brand.title === 'string' && brand.title) next.title = brand.title
    if (typeof brand.subtitle === 'string' && brand.subtitle) next.subtitle = brand.subtitle
    if (typeof brand.logo === 'string') next.logo = brand.logo
  }
  shellState.brand.title = next.title
  shellState.brand.subtitle = next.subtitle
  shellState.brand.logo = next.logo
}

/** 登记某插件的品牌并重算生效值：后应用的插件优先，缺省回落「部署中枢 / apphub / 空 logo」。 */
export function applyBrand(pluginId: string, brand: PluginBrand): void {
  if (!pluginId || !brand) return
  const previous = brandByPlugin.get(pluginId) ?? {}
  // 先删再插：同一插件再次 apply 时移动到 Map 末尾，成为「最后应用」的那个。
  brandByPlugin.delete(pluginId)
  brandByPlugin.set(pluginId, { ...previous, ...brand })
  recomputeBrand()
}

/** 移除某插件登记的品牌并回退到其余插件/默认值（插件卸载或停用时由 ctx.dispose 调）。 */
export function resetBrand(pluginId: string): void {
  if (!brandByPlugin.delete(pluginId)) return
  recomputeBrand()
}

/** 读主题档位：直接读 localStorage 的 as.apphub.theme 并归一到三态（脏值按 auto）。 */
export function getThemeMode(): ThemeMode {
  try {
    if (typeof localStorage === 'undefined') return 'auto'
    return normalizeShellTheme(localStorage.getItem(SHELL_THEME_KEY))
  } catch {
    return 'auto'
  }
}

/** 写主题档位：写 localStorage 并由插件（或此处兜底）落 <html data-theme>。 */
export function setThemeMode(mode: ThemeMode): void {
  const next = normalizeShellTheme(mode)
  try {
    localStorage.setItem(SHELL_THEME_KEY, next)
  } catch {
    // 隐私模式：只影响下次打开
  }
  if (typeof document !== 'undefined') {
    const prefersDark =
      typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? window.matchMedia('(prefers-color-scheme: dark)').matches
        : false
    document.documentElement.dataset.theme =
      next === 'dark' || (next === 'auto' && prefersDark) ? 'dark' : 'light'
  }
}

/* ------------------------------------------------------------ 测试/宿主辅助 */

/** 仅供壳自身与单元测试使用：清空内存状态、路由与注册表（不改变 lib/theme 的本地存储）。 */
export function __resetShellStoreForTests(): void {
  if (notifyTimer !== null) {
    clearTimeout(notifyTimer)
    notifyTimer = null
  }
  stopShellPolling()
  refreshSeq += 1 // 让在途回包全部失效
  shellState.health = null
  shellState.plugins = []
  shellState.revision = 0
  shellState.ready = false
  shellState.loadError = ''
  shellState.profile = ''
  shellState.safeMode = false
  shellState.rootClaimed = false
  shellState.diagnostics = []
  shellState.preferredProviders = {}
  shellState.routeOverrides = {}
  shellState.brand.title = DEFAULT_BRAND.title
  shellState.brand.subtitle = DEFAULT_BRAND.subtitle
  shellState.brand.logo = DEFAULT_BRAND.logo
  pluginSignatures.clear()
  for (const key of Object.keys(pluginEpochs)) delete pluginEpochs[key]
  brandByPlugin.clear()
  searchProviders.clear()
  removeInstalledRoutes()
  hostComponentCache.clear()
  activeHostComponents.clear()
}

export type { PluginInfo, PluginRouteContribution }
