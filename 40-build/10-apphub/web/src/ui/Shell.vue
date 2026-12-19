<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch, watchEffect } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import Icon from './Icon.vue'
import PluginSlot from './PluginSlot.vue'
import StatusPill from './StatusPill.vue'
import { apiStatus, describeError, getToken, request, setToken, UnauthorizedError } from '@/api/http'
import { formatUptime } from '@/lib/format'
import {
  isRouteMatchedCurrent,
  navItems,
  pluginEpoch,
  refreshHealth,
  refreshPlugins,
  routeHostName,
  runSearch,
  shellState,
  startShellPolling,
  stopShellPolling,
  type ShellSearchResult,
} from '@/store/shell'
import {
  moveTab,
  readShellCollapsed,
  readShellLayout,
  writeShellCollapsed,
  writeShellLayout,
  type ShellLayout,
} from '@shared/shell-workspace'

/**
 * 动态外壳：所有导航、顶栏槽位、搜索源、品牌都来自 `store/shell` 与插件快照。
 *
 * 保留旧外壳全部布局与交互（登录遮罩、顶部/左侧双布局、窄屏搜索收起、滚动记忆、标签条、
 * 品牌文档标题与 favicon 备份恢复）；业务屏、看门狗药丸、主题按钮、立即巡检按钮
 * 分别由插件通过路由与 `shell.topbar.*` 槽位提供，壳不再静态 import 任何业务屏或旧 store。
 */

const route = useRoute()
const router = useRouter()

const nav = computed(() => navItems.value)
const currentTitle = computed(() => {
  const title = route.meta?.title
  if (typeof title === 'string' && title) return title
  return nav.value.find((item) => item.path === route.path)?.label ?? ''
})

/* ------------------------------------------------------------ 双布局与页面标签 */
const LAYOUT_KEY = 'as.shell.layout.hub'
const navByPath = computed(() => new Map(nav.value.map((item) => [item.path, item])))

const layout = ref<ShellLayout>(readShellLayout(LAYOUT_KEY))
const isTop = computed(() => layout.value === 'top')

function setLayout(next: ShellLayout) {
  layout.value = next
  writeShellLayout(LAYOUT_KEY, next)
  document.body.classList.remove('nav-open')
}

// hub 没有“文档标签”语义：导航项就是一级入口，顶栏直接把全部页面铺开，
// 不靠「＋」展开，也不提供关闭——关掉一个页面没有业务含义。
const openTabs = computed(() => nav.value.map((item) => item.path))
const activeTab = computed(() => route.path)
const emptyWorkspace = computed(() => false)

function activateTab(path: string) {
  document.body.classList.remove('nav-open')
  if (route.path !== path) void router.push(path)
}

/**
 * 动态路由宿主组件的缓存/重建由 KeepAlive include + 外层 key 共同驱动：
 * - `keepAlive: true` 的插件路由由 KeepAlive 按宿主组件名缓存（切屏保留服务筛选/滚动等现场）；
 * - `keepNames` 由当前 active/inactive 插件的有效 `keepAlive` 路由派生（不要求有 nav 项）：
 *   插件禁用/卸载后其路由消失，
 *   名字不在 include 里 → KeepAlive 立即剪掉缓存并触发 PluginView 卸载 / ctx.dispose；
 * - 宿主组件名带 `pluginEpoch`，版本切换/热重载后名字变化，同样会剪掉旧实例，不留幽灵订阅；
 * - 刻意不把 query 拼进 key：`/settings?tab=...` 切换 Tab 时不能把设置页整体重挂，
 *   否则各 Tab 内未保存的草稿会被清掉（设置 Tab 自己用 v-show 保活）。
 */
const routePluginId = computed(() => {
  const id = route.meta?.pluginId
  return typeof id === 'string' ? id : ''
})
const routeViewKey = computed(() => {
  const epoch = routePluginId.value ? pluginEpoch(routePluginId.value) : 0
  return `${route.path}::${routePluginId.value}:${epoch}`
})
// 当前路由 matched 的宿主组件是否仍是最新插件快照对应的那个：
// 禁用/卸载/切版本后旧 record 会短暂留在 currentRoute.matched 里，这里先停止渲染旧组件，
// 等 `installPluginRoutes()` 发起的回退/刷新导航落地，避免给已禁用插件重新挂 PluginView。
const routeHostCurrent = computed(() => isRouteMatchedCurrent(route))
const keepNames = computed<string[]>(() => {
  const names = new Set<string>()
  // 直接从当前有效插件路由派生（而不是只看 nav）：非导航但声明了 keepAlive 的路由也要缓存。
  for (const plugin of shellState.plugins) {
    if (plugin.status !== 'active' && plugin.status !== 'inactive') continue
    for (const item of plugin.contributes?.routes ?? []) {
      if (!item || item.effective !== true || !item.keepAlive) continue
      const path = String(item.mountPath || item.path || '')
      if (!path.startsWith('/')) continue
      names.add(routeHostName(plugin.id, path))
    }
  }
  // 当前路由若所属插件刚被禁用/卸载（路由与 nav 已移除，但异步回退导航还没完成），
  // 先把当前页的宿主名留在 include 里，避免 KeepAlive 在「激活中组件」上直接剪缓存；
  // 回退导航落地后 route.meta 变了，这里自动收缩并剪掉旧页缓存（触发 dispose）。
  const currentKeep = route.meta?.keepName
  if (typeof currentKeep === 'string' && currentKeep) names.add(currentKeep)
  return [...names]
})
// 传字符串而不是每次新建的数组：KeepAlive 的 include/exclude watcher 用浅比较，
// 每次路由切换都换数组引用会无谓触发 pruneCache（并在激活同一缓存组件时打乱其 vnode 状态）。
//
// 空值必须换成永不匹配的哨兵：Vue 的 KeepAlive 把 `include === ''` 当成「没有过滤条件」，
// 会缓存所有页面；且 include 从非空变空串时 watcher 里的 `include && pruneCache(...)` 不会执行，
// 旧缓存会残留。传哨兵后：无 keepAlive 路由时一个都不缓存；从有到无时 include 仍非空，
// 触发 pruneCache 把旧缓存全部剪掉。
const KEEPALIVE_NONE = '__apphub_keepalive_none__'
const keepInclude = computed(() => {
  const names = keepNames.value
  return names.length ? names.join(',') : KEEPALIVE_NONE
})

/* ------------------------------------------------------------ 滚动位置 */
const paneRef = ref<HTMLElement | null>(null)
const scrollMemory = new Map<string, number>()

function saveScroll(path: string) {
  if (!paneRef.value || !path) return
  scrollMemory.set(path, paneRef.value.scrollTop)
}

function restoreScroll(path: string) {
  void nextTick(() => {
    if (paneRef.value) paneRef.value.scrollTop = scrollMemory.get(path) ?? 0
  })
}

const removeBeforeEach = router.beforeEach((_to, from) => {
  saveScroll(from.path)
  return true
})

// 深链接与前进后退仍走 vue-router；滚动位置按路由保存。
watch(
  () => route.path,
  (path) => {
    if (!path) return
    restoreScroll(path)
  },
  { immediate: true },
)

function onTabKey(event: KeyboardEvent, path: string, vertical: boolean) {
  const back = vertical ? 'ArrowUp' : 'ArrowLeft'
  const forward = vertical ? 'ArrowDown' : 'ArrowRight'
  if (event.key !== back && event.key !== forward && event.key !== 'Enter' && event.key !== ' ') return
  event.preventDefault()
  if (event.key === 'Enter' || event.key === ' ') {
    activateTab(path)
    return
  }
  const next = moveTab(openTabs.value, path, event.key === forward ? 1 : -1)
  activateTab(next)
  void nextTick(() => {
    const node = Array.from(document.querySelectorAll<HTMLElement>('[data-asl-tab]'))
      .find((element) => element.dataset.aslTab === next && element.offsetParent !== null)
    node?.focus()
  })
}

/* ------------------------------------------------------------ 品牌与登录 */

// 品牌由 theme 插件通过 ctx.brand.apply 写入 shellState.brand；没有 theme 插件时用缺省值。
const brandTitle = computed(() => shellState.brand.title || '部署中枢')
const brandSubtitle = computed(() => shellState.brand.subtitle || 'apphub')

// 浏览器标签页标题不会跟着页头文案走，必须由外壳写到 document.title。
watchEffect(() => {
  if (typeof document === 'undefined') return
  const page = currentTitle.value
  document.title = page ? `${page} · ${brandTitle.value}` : brandTitle.value
})

/**
 * 页签图标由品牌决定；空串沿用 index.html 里的内置图标。
 *
 * 内置的 href 与 type 记在 link 元素自身：会话内清空自定义图标时要能还原，
 * 否则只把 logo 存成空串，页签上仍是那张自定义图，要刷新整页才回来。
 */
function applyLogo(logo: string): void {
  if (typeof document === 'undefined') return
  let link = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
  if (!link) {
    link = document.createElement('link')
    link.rel = 'icon'
    document.head.appendChild(link)
  }
  // 必须先记账再判断：从没上传过图标时 logo 就是空串，若等自定义时才记，
  // 这一次就会因为「没记到内置值」把 index.html 里那条 href 删掉，页签图标直接消失。
  if (!link.hasAttribute('data-builtin-href')) {
    link.dataset.builtinHref = link.getAttribute('href') ?? ''
    link.dataset.builtinType = link.getAttribute('type') ?? ''
  }
  if (!logo) {
    const builtin = link.dataset.builtinHref ?? ''
    if (builtin) {
      link.setAttribute('href', builtin)
      const builtinType = link.dataset.builtinType ?? ''
      if (builtinType) link.setAttribute('type', builtinType)
      else link.removeAttribute('type')
    } else {
      // 页面里本来就没有内置图标：清掉 href 比停在上一张自定义图上更诚实。
      link.removeAttribute('href')
    }
    return
  }
  // 自定义图可以是 PNG/JPEG，而内置那条声明的是 svg；去掉声明比写死更安全。
  link.removeAttribute('type')
  link.setAttribute('href', logo)
}

// 品牌由 theme 插件写入 shellState.brand；插件加载/保存/卸载都会改这三个字段，自动同步标题与图标。
watch(
  () => [shellState.brand.title, shellState.brand.subtitle, shellState.brand.logo] as const,
  () => {
    applyLogo(shellState.brand.logo)
  },
  { immediate: true },
)

const needLogin = ref(false)
const loginToken = ref('')
const loginBusy = ref(false)

// 任意请求撞上 6013 时 http 层会置 unauthorized：外壳据此拉起登录遮罩，而不是停在满屏旧数据上。
watch(
  () => apiStatus.unauthorized,
  (unauthorized) => {
    if (unauthorized && !needLogin.value) needLogin.value = true
  },
)

/**
 * 地址栏里带 `?token=` 时自动登录一次，用完立刻从地址里抹掉。
 *
 * localStorage 按 origin 隔离，同一台机器换个地址访问就得重新输一次令牌；
 * 带一次 token 能在新 origin 上把登录态种下来，之后照常记住。
 */
function takeTokenFromUrl(): string {
  if (typeof location === 'undefined') return ''
  let url: URL
  try {
    url = new URL(location.href)
  } catch {
    return ''
  }
  const raw = (url.searchParams.get('token') ?? '').trim()
  if (!raw) return ''
  url.searchParams.delete('token')
  // 令牌不该留在浏览历史、截图和随手分享的链接里；replace 不新增历史条目。
  try {
    history.replaceState(null, '', url.toString())
  } catch {
    // 某些嵌入环境不允许改地址，抹不掉也不影响这次登录。
  }
  return raw
}

async function bootAuth(): Promise<void> {
  const fromUrl = takeTokenFromUrl()
  if (fromUrl) setToken(fromUrl)
  try {
    const status = await request<{ required: boolean }>('/api/auth/status')
    if (!status.required) {
      needLogin.value = false
      apiStatus.unauthorized = false
      await refreshPlugins()
      void refreshHealth()
      return
    }
    const saved = getToken()
    if (!saved) {
      needLogin.value = true
      apiStatus.unauthorized = true
      return
    }
    await doLogin(saved)
  } catch {
    // 交给离线横幅。
  }
}

async function doLogin(token: string): Promise<void> {
  loginBusy.value = true
  try {
    await request('/api/auth/login', { method: 'POST', body: { token } })
    setToken(token)
    needLogin.value = false
    apiStatus.unauthorized = false
    loginToken.value = ''
    await refreshPlugins()
    void refreshHealth()
  } catch (error) {
    // 只有后端明确说「这个令牌不对」（6013）才清本机存的令牌。
    // 网络抖动/控制台重启碰上的超时不能清：令牌从来没变过。
    const rejected = error instanceof UnauthorizedError
    if (rejected) {
      setToken('')
      needLogin.value = true
      apiStatus.unauthorized = true
      ElMessage.error(error instanceof Error ? error.message : '登录失败')
    } else {
      ElMessage.error(`${describeError(error)}；令牌已保留，后端恢复后自动继续`)
    }
  } finally {
    loginBusy.value = false
  }
}

function onLoginSubmit(): void {
  const token = loginToken.value.trim()
  if (!token) {
    ElMessage.warning('请先填写访问令牌')
    return
  }
  void doLogin(token)
}

// 后端重连补读：节流 30 秒，避免前后端版本不匹配时离线横幅来回闪。
let lastRecoverAt = 0
watch(
  () => apiStatus.backendDown,
  (down, was) => {
    if (!was || down || needLogin.value) return
    const now = Date.now()
    if (now - lastRecoverAt < 30_000) return
    lastRecoverAt = now
    void refreshPlugins()
    void refreshHealth()
  },
)

/* ------------------------------------------------------------ 顶栏事实 */
const consoleUrl = computed(() => (typeof location === 'undefined' ? '' : location.origin))
const uptimeText = computed(() => (shellState.health ? formatUptime(shellState.health.uptime_s) : '—'))
const runningPlugins = computed(() => shellState.plugins.filter((item) => item.status === 'active').length)

const fallbackStatusText = computed(() =>
  apiStatus.backendDown ? '后端未连接' : `壳正常 · ${runningPlugins.value} 插件运行中`,
)
const fallbackStatusTone = computed(() => (apiStatus.backendDown ? 'fault' : 'plain'))
const fallbackStatusHint = computed(() => {
  if (apiStatus.backendDown) return '读不到 /api/health 与 /api/plugins：后端没起，或端口不是 5100'
  return `壳已连接后端；当前有 ${runningPlugins.value} 个插件处于运行态`
})

/** 时长 chip 的提示里放地址、后端时间与 profile：地址不占顶栏文字。 */
const uptimeHint = computed(() => {
  const parts = [consoleUrl.value]
  if (shellState.health) parts.push(`后端时间 ${shellState.health.server_time}`)
  if (shellState.profile) parts.push(`Profile ${shellState.profile}`)
  if (shellState.safeMode) parts.push('安全模式')
  return parts.filter(Boolean).join(' · ')
})

const tickNote = computed(() => {
  if (!shellState.ready) return '等待插件快照…'
  return `插件快照 r${shellState.revision} · 每 5 秒心跳`
})

/* ------------------------------------------------------------ 顶栏：全局搜索 */
/**
 * 全局搜索：壳内置页面（navItems + settingsTabs）与插件注册的 provider 聚合，
 * 由 `runSearch(query)` 统一打分/截断；空查询返回 []，不会调用任何 provider。
 */
type SearchHit = ShellSearchResult

const KIND_LABEL: Record<string, string> = { service: '条目', group: '分组', page: '页面' }
const KIND_ICON: Record<string, string> = { service: 'layers', group: 'folder', page: 'arrowRight' }

function kindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind ?? '结果'
}

function kindIcon(kind: string): string {
  return KIND_ICON[kind] ?? 'arrowRight'
}

const query = ref('')
const activeIndex = ref(0)
const searchInput = ref<HTMLInputElement | null>(null)
/** 按 Esc 或点到别处后收起下拉，但不清空输入。 */
const dismissed = ref(false)

const hits = computed<SearchHit[]>(() => (dismissed.value ? [] : runSearch(query.value)))
const showPopup = computed(() => !dismissed.value && query.value.trim().length > 0)

watch(query, () => {
  dismissed.value = false
  activeIndex.value = 0
})

function onSearchKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    dismissed.value = true
    searchOpen.value = false
    searchInput.value?.blur()
    return
  }
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()
    const total = hits.value.length
    if (!total) return
    const step = event.key === 'ArrowDown' ? 1 : -1
    activeIndex.value = (activeIndex.value + step + total) % total
    return
  }
  if (event.key === 'Enter') {
    event.preventDefault()
    const hit = hits.value[activeIndex.value]
    if (hit) void chooseHit(hit)
  }
}

function onSearchBlur() {
  dismissed.value = true
}

function onSearchFocus() {
  dismissed.value = false
}

async function chooseHit(hit: SearchHit) {
  query.value = ''
  dismissed.value = true
  searchOpen.value = false
  searchInput.value?.blur()
  if (hit.path && route.fullPath !== hit.path) await router.push(hit.path)
  if (hit.anchor) await locateOnScreen(hit.anchor, hit.kind)
}

let locateTimer: ReturnType<typeof setTimeout> | undefined
let locateRetryTimer: ReturnType<typeof setTimeout> | undefined
let located: HTMLElement | null = null
/** 外壳根节点：定位时只在「这一份界面」里找，不去翻整个 document。 */
const shellEl = ref<HTMLElement | null>(null)

/**
 * 把命中的那一行滚进视野并短暂高亮。
 *
 * 服务插件 provider 返回 kind `service`/`group` + anchor（服务名/组名），
 * 沿用旧服务屏的 `.svc-row/.svc-name` 与 `.card/.card-title` 定位；找不到就静默放弃。
 *
 * 插件页是动态 import 的：跨页命中后组件可能还没渲染出目标行，所以短间隔重试约 1 秒，
 * 既兼容同步渲染的旧屏，也覆盖 PluginView 异步加载的插件屏。
 */
async function locateOnScreen(anchor: string, kind: string) {
  window.clearTimeout(locateRetryTimer)
  let attempts = 0

  const seek = async (): Promise<void> => {
    await nextTick()
    const groupKind = kind === 'group'
    const rowSelector = groupKind ? '.card' : '.svc-row'
    const nameSelector = groupKind ? '.card-title' : '.svc-name'
    const root: ParentNode = shellEl.value ?? document
    const target = Array.from(root.querySelectorAll<HTMLElement>(rowSelector)).find(
      (element) => element.querySelector(nameSelector)?.textContent?.trim() === anchor,
    )
    if (!target) {
      if (attempts >= 12) return
      attempts += 1
      locateRetryTimer = setTimeout(() => void seek(), 80)
      return
    }

    located?.classList.remove('is-search-hit')
    located = target
    target.classList.add('is-search-hit')
    // jsdom 没有实现 scrollIntoView：没有就只高亮，不抛错。
    try {
      target.scrollIntoView({ block: 'center' })
    } catch {
      // 高亮已经加上，滚不动只影响「在视野内」这一步。
    }
    window.clearTimeout(locateTimer)
    locateTimer = setTimeout(() => {
      target.classList.remove('is-search-hit')
      if (located === target) located = null
    }, 1800)
  }

  await nextTick()
  await seek()
}

/* ------------------------------------------------------------ 顶栏：窄屏 */
/**
 * 窄屏（< 1100px）下搜索框收成一个图标：视口一窄，300px 的搜索框会先把面包屑挤成省略号。
 * 用 matchMedia 而不是纯 CSS 媒体查询，是因为「收起后点开」需要状态。
 */
const NARROW_QUERY = '(max-width: 1100px)'
const narrow = ref(false)
/** 窄屏下是否已展开搜索。宽屏恒为展开态，这个值不参与渲染判断。 */
const searchOpen = ref(false)

let narrowQuery: MediaQueryList | null = null
let narrowHandler: (() => void) | null = null

function watchNarrow(): void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  narrowQuery = window.matchMedia(NARROW_QUERY)
  narrow.value = narrowQuery.matches
  const handler = () => {
    if (!narrowQuery) return
    narrow.value = narrowQuery.matches
    if (!narrow.value) searchOpen.value = false
  }
  narrowHandler = handler
  if (typeof narrowQuery.addEventListener === 'function') narrowQuery.addEventListener('change', handler)
  else (narrowQuery as MediaQueryList & { addListener?: (fn: () => void) => void }).addListener?.(handler)
}

function unwatchNarrow(): void {
  if (!narrowQuery || !narrowHandler) return
  if (typeof narrowQuery.removeEventListener === 'function') narrowQuery.removeEventListener('change', narrowHandler)
  else (narrowQuery as MediaQueryList & { removeListener?: (fn: () => void) => void }).removeListener?.(narrowHandler)
  narrowQuery = null
  narrowHandler = null
}

watchNarrow()

function focusSearch(): void {
  dismissed.value = false
  void nextTick(() => searchInput.value?.focus())
}

function onSearchBoxClick(): void {
  if (narrow.value && !searchOpen.value) {
    searchOpen.value = true
    focusSearch()
  }
}

/** Ctrl/⌘ + K 或 `/` 聚焦搜索；Alt+1..9 跳标签。 */
function onGlobalKeydown(event: KeyboardEvent): void {
  const target = event.target instanceof Element ? event.target : null
  const inField = Boolean(target?.closest('input, textarea, select, [contenteditable="true"]'))
  if (event.key === 'Escape') {
    document.body.classList.remove('nav-open')
    return
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    if (narrow.value) searchOpen.value = true
    focusSearch()
    return
  }
  if (event.key === '/' && !inField) {
    event.preventDefault()
    if (narrow.value) searchOpen.value = true
    focusSearch()
    return
  }
  if (event.altKey && /^[1-9]$/.test(event.key)) {
    const tab = openTabs.value[Number(event.key) - 1]
    if (tab) {
      event.preventDefault()
      activateTab(tab)
    }
  }
}

/* ------------------------------------------------------------ 侧栏收纳 */
const COLLAPSE_KEY = 'as.apphub.sidebar.collapsed'

function readCollapsed(): boolean {
  return readShellCollapsed(COLLAPSE_KEY, false)
}

const collapsed = ref(readCollapsed())

function toggleSidebar() {
  if (typeof window !== 'undefined' && window.matchMedia('(max-width: 820px)').matches) {
    document.body.classList.toggle('nav-open')
    return
  }
  collapsed.value = !collapsed.value
  writeShellCollapsed(COLLAPSE_KEY, collapsed.value)
}

/* ------------------------------------------------------------ 生命周期 */
onMounted(() => {
  startShellPolling()
  void bootAuth()
  document.addEventListener('keydown', onGlobalKeydown)
})

onBeforeUnmount(() => {
  stopShellPolling()
  document.removeEventListener('keydown', onGlobalKeydown)
  removeBeforeEach()
  unwatchNarrow()
  window.clearTimeout(locateTimer)
  window.clearTimeout(locateRetryTimer)
  located?.classList.remove('is-search-hit')
})
</script>

<template>
  <div ref="shellEl" class="shell asl-shell" :class="{ 'is-sidebar-collapsed': collapsed, 'is-top': isTop }">
    <!-- 登录遮罩：盖住整个壳。后端设了令牌而未通过时，除登录外一切接口都回 6013，
         所以这里不显示任何服务数据——显示的是几秒前的旧值，比空着更容易误导。 -->
    <div v-if="needLogin" class="login-mask" role="dialog" aria-modal="true" aria-label="需要访问令牌">
      <form class="login-card" @submit.prevent="onLoginSubmit">
        <div class="login-brand">
          <Icon name="lock" :size="22" />
          <div>
            <div class="login-title">{{ brandTitle }}</div>
            <div class="login-sub">这台控制台设了访问令牌，验证后才能查看与操作</div>
          </div>
        </div>
        <label class="login-field">
          <span class="field-label">访问令牌</span>
          <input
            v-model="loginToken"
            class="input"
            type="password"
            autocomplete="current-password"
            placeholder="输入部署时设置的令牌"
            :disabled="loginBusy"
          />
        </label>
        <button class="btn btn-primary login-submit" type="submit" :disabled="loginBusy">
          {{ loginBusy ? '验证中…' : '进入' }}
        </button>
        <p class="login-hint">
          令牌由部署者在设置屏设置，落在后端机器的
          <code>config/console-settings.json</code>；忘记时可改该文件或用
          <code>APPHUB_TOKEN</code> 环境变量覆盖后重启（兼容旧名 <code>DEPLOYHUB_TOKEN</code>）。
        </p>
      </form>
    </div>

    <aside class="sidebar" :class="{ 'is-collapsed': collapsed }">
      <div class="brand">
        <svg class="brand-mark" viewBox="0 0 32 32" fill="none" stroke="currentColor"
          stroke-width="1.6" stroke-linecap="round" aria-hidden="true">
          <rect x="4" y="7" width="24" height="18" rx="2.2" />
          <path d="M4 12h24M9 16.5h4M9 20.5h9" />
          <circle cx="24.5" cy="16.5" r="1.4" /><circle cx="24.5" cy="20.5" r="1.4" />
        </svg>
        <div class="brand-text">
          <div class="brand-name">{{ brandTitle }}</div>
          <div class="brand-scope">{{ brandSubtitle }}</div>
        </div>
      </div>

      <nav aria-label="主导航">
        <div class="nav-group">
          <div class="nav-group-label">运行与运维</div>
          <RouterLink
            v-for="item in nav"
            :key="item.path"
            class="nav-item"
            :to="item.path"
            :data-tip="item.label"
          >
            <Icon :name="item.icon || 'layers'" :size="16" />
            <span>{{ item.label }}</span>
          </RouterLink>
        </div>
      </nav>

      <div class="sidebar-foot">
        <div class="theme-row" role="group" aria-label="布局">
          <button class="theme-btn" type="button" data-tip="左侧布局" :aria-pressed="layout === 'left'" @click="setLayout('left')">
            <Icon name="panelLeft" :size="14" /><span class="theme-label">左侧</span>
          </button>
          <button class="theme-btn" type="button" data-tip="顶部布局" :aria-pressed="layout === 'top'" @click="setLayout('top')">
            <Icon name="panelTop" :size="14" /><span class="theme-label">顶部</span>
          </button>
        </div>

        <!-- 控制台地址：最常见的问题是「开错端口」；地址不抢顶栏，留在侧栏页脚。 -->
        <div class="repo-line console-line" :title="consoleUrl">
          <Icon name="pulse" :size="13" />
          <span class="repo-name">{{ consoleUrl }}</span>
        </div>

        <div class="tick-note">{{ tickNote }}</div>
      </div>
    </aside>

    <header class="topbar">
      <template v-if="isTop">
        <div class="brand asl-brand-mini">
          <svg class="brand-mark" viewBox="0 0 32 32" fill="none" stroke="currentColor"
            stroke-width="1.6" stroke-linecap="round" aria-hidden="true">
            <rect x="4" y="7" width="24" height="18" rx="2.2" />
            <path d="M4 12h24M9 16.5h4M9 20.5h9" />
            <circle cx="24.5" cy="16.5" r="1.4" /><circle cx="24.5" cy="20.5" r="1.4" />
          </svg>
          <div class="brand-text">
            <div class="brand-name">{{ brandTitle }}</div>
          </div>
        </div>
        <div class="crumb asl-top-crumb">
          <b>{{ currentTitle }}</b>
        </div>
      </template>
      <template v-else>
        <button
          class="menu-btn"
          type="button"
          :aria-label="collapsed ? '展开侧栏' : '收起侧栏'"
          @click="toggleSidebar"
        >
          <Icon name="panelLeft" :size="16" />
        </button>
        <div class="crumb">
          <span>{{ brandTitle }}</span>
          <span class="sep">/</span>
          <b>{{ currentTitle }}</b>
        </div>
      </template>

      <!-- 全局搜索：聚合页面与插件 provider（见 store/shell.ts 的 runSearch）。 -->
      <div class="topbar-search" :class="{ 'is-narrow': narrow }">
        <div
          class="search"
          :class="{ 'is-collapsed': narrow && !searchOpen }"
          role="search"
          :title="narrow && !searchOpen ? '搜索条目、分组或页面（Ctrl/⌘ + K）' : undefined"
          @click="onSearchBoxClick"
        >
          <Icon name="search" :size="14" />
          <input
            ref="searchInput"
            v-model="query"
            type="text"
            autocomplete="off"
            :placeholder="narrow && !searchOpen ? '搜索' : '搜索条目、分组或页面'"
            aria-label="搜索条目、分组或页面"
            :aria-expanded="showPopup"
            @keydown="onSearchKeydown"
            @focus="onSearchFocus"
            @blur="onSearchBlur"
          />
          <span v-if="!narrow" class="kbd" title="Ctrl/⌘ + K 聚焦搜索">Ctrl K</span>
        </div>

        <!-- mousedown.prevent：按下结果时不让输入框先失焦，否则 blur 会先把下拉收掉、点击落空。 -->
        <div v-if="showPopup" class="search-pop" role="listbox" aria-label="搜索结果" @mousedown.prevent>
          <button
            v-for="(hit, index) in hits"
            :key="hit.key"
            class="search-hit"
            :class="{ 'is-active': index === activeIndex }"
            type="button"
            role="option"
            :aria-selected="index === activeIndex"
            @click="chooseHit(hit)"
          >
            <Icon :name="kindIcon(hit.kind)" :size="13" />
            <span class="search-hit-text">
              <span class="search-hit-title">{{ hit.title }}</span>
              <span class="search-hit-hint">{{ hit.hint }}</span>
            </span>
            <span class="search-hit-kind">{{ kindLabel(hit.kind) }}</span>
          </button>
          <div v-if="!hits.length" class="search-empty">
            没有匹配的条目、分组或页面；换个关键词，或去「进程」「事件」屏按内容筛。
          </div>
        </div>
      </div>

      <!-- 状态区：药丸由 shell.topbar.status 槽位提供（无条目时回落壳中性药丸），运行时长跟在旁边。 -->
      <div class="topbar-status">
        <PluginSlot slot="shell.topbar.status">
          <template #empty>
            <span class="slot-status" :title="fallbackStatusHint">
              <StatusPill :tone="fallbackStatusTone" :text="fallbackStatusText" />
            </span>
          </template>
        </PluginSlot>
        <span class="env-chip" :title="uptimeHint">已运行 {{ uptimeText }}</span>
      </div>

      <div v-if="isTop" class="asl-seg" role="group" aria-label="布局">
        <button type="button" :aria-pressed="layout === 'left'" data-tip="左侧布局" @click="setLayout('left')">
          <Icon name="panelLeft" :size="14" />
        </button>
        <button type="button" :aria-pressed="layout === 'top'" data-tip="顶部布局" @click="setLayout('top')">
          <Icon name="panelTop" :size="14" />
        </button>
      </div>

      <!-- 顶栏动作区：服务插件的「立即巡检」、主题插件的主题按钮由槽位渲染；无条目时不显示空按钮。 -->
      <PluginSlot slot="shell.topbar.actions" />
    </header>

    <main class="sheet asl-sheet">
      <div v-if="isTop" class="asl-tabbar">
        <div class="asl-tab-scroll" role="tablist">
          <div
            v-for="path in openTabs"
            :key="path"
            class="asl-tab"
            role="tab"
            :tabindex="activeTab === path ? 0 : -1"
            :aria-selected="activeTab === path"
            :data-asl-tab="path"
            @click="activateTab(path)"
            @keydown="onTabKey($event, path, false)"
          >
            <Icon :name="navByPath.get(path)?.icon || 'layers'" :size="14" />
            <span class="asl-tab-title">{{ navByPath.get(path)?.label || path }}</span>
          </div>
        </div>
      </div>

      <!-- 后端一断，心跳与快照请求都会失败；用一条横幅说明，不逐次弹 toast。 -->
      <div v-if="apiStatus.backendDown" class="backend-banner" role="status" style="flex: none">
        后端未连接：请先在 <b>apphub</b> 目录启动 <code>python -m apphub.host.main</code>（127.0.0.1:5100）；恢复后本页自动接上。
      </div>

      <div ref="paneRef" class="asl-panes">
        <div class="asl-pane" v-show="!emptyWorkspace">
          <RouterView v-slot="{ Component }">
            <KeepAlive :include="keepInclude">
              <component :is="Component" v-if="Component && routeHostCurrent" :key="routeViewKey" />
            </KeepAlive>
          </RouterView>
        </div>
        <div v-if="emptyWorkspace" class="asl-empty">
          <div class="empty">
            <div class="empty-title">没有打开的页面</div>
            <div>从搜索或左侧导航里选一页。</div>
            <div class="asl-empty-links">
              <RouterLink v-for="item in nav" :key="item.path" class="btn" :to="item.path">{{ item.label }}</RouterLink>
            </div>
          </div>
        </div>
      </div>
    </main>
  </div>
</template>

<style scoped>
/* 顶部模式保留一枚紧凑面包屑：宽屏能看出当前屏，窄屏让位给搜索与状态。 */
.asl-top-crumb { flex: 0 1 auto; max-width: 160px; }
@media (max-width: 820px) {
  .asl-top-crumb { display: none; }
}
</style>
