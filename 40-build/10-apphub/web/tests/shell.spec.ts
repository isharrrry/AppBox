import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, nextTick, onBeforeUnmount, onMounted } from 'vue'
import { ElConfigProvider, ElDrawer, ElMessage, ElSwitch } from 'element-plus'
import App from '@/App.vue'
import { router } from '@/router'
import { apiStatus } from '@/api/http'
import {
  __resetShellStoreForTests,
  applyBrand,
  refreshPlugins,
  registerSearchProvider,
  resetBrand,
  stopShellPolling,
} from '@/store/shell'
import type { PluginContributions, PluginInfo, PluginsPayload } from '@/plugin-sdk/types'

/**
 * 动态外壳测试：
 * - 标签条/导航顺序来自后端 nav（设置固定最后、仓库由 visible 决定、无关闭/加号）；
 * - 顶栏状态区：槽位 WatchPill 契约 + 壳中性兜底药丸 + 运行时长 chip；
 * - 顶栏动作区：ThemeButton/TickButton 通过槽位渲染，空槽位不出现空按钮；
 * - 全局搜索：page/provider 聚合、service/group 锚点定位、Ctrl+K、窄屏收起；
 * - 品牌/文档标题/favicon 备份恢复、backendDown 横幅与登录令牌语义。
 */

function envelopeResponse(data: unknown, code = 0, message = 'ok'): Response {
  return {
    status: 200,
    json: async () => ({ code, message, data, trace_id: 't' }),
  } as unknown as Response
}

function makePlugin(
  id: string,
  contributes: Partial<PluginContributions> = {},
  extra: Partial<PluginInfo> = {},
): PluginInfo {
  return {
    id,
    name: id,
    version: '1.0.0',
    apiVersion: '1',
    status: 'active',
    enabled: true,
    activation: 'startup',
    origin: 'seed',
    pinned: false,
    consent_digest: null,
    consent: null,
    error: null,
    diagnostics: [],
    permissions: [],
    permission_labels: {},
    webBaseUrl: `/plugin-assets/${id}@1.0.0/`,
    entryUrl: `/plugin-assets/${id}@1.0.0/index.mjs`,
    webCssUrl: '',
    contributes: {
      nav: [],
      routes: [],
      settingsTabs: [],
      slots: [],
      capabilities: [],
      ...contributes,
    },
    ...extra,
  }
}

function makePayload(plugins: PluginInfo[], extra: Partial<PluginsPayload> = {}): PluginsPayload {
  return {
    revision: 5,
    root_claimed: true,
    profile: 'ops',
    safe_mode: false,
    route_overrides: {},
    preferred_providers: {},
    diagnostics: [],
    plugins,
    ...extra,
  }
}

const SERVICE_ENTRY = '/plugin-assets/services@1.0.0/index.mjs'

const NAV_ROUTES = [
  { path: '/', label: '服务', icon: 'layers', order: 10, title: '服务', keywords: ['示例', '条目'] },
  { path: '/apps', label: '应用', icon: 'chip', order: 20, title: '应用', keywords: ['安装'] },
  { path: '/repositories', label: '仓库', icon: 'download', order: 25, title: '仓库', keywords: ['资源源'] },
  { path: '/ports', label: '进程', icon: 'pulse', order: 30, title: '进程', keywords: ['端口'] },
  { path: '/events', label: '事件', icon: 'clock', order: 40, title: '事件', keywords: ['日志'] },
  { path: '/resource', label: '资源', icon: 'cpu', order: 50, title: '资源', keywords: ['上报'] },
  { path: '/notes', label: '笔记', icon: 'list', order: 60, title: '笔记', keywords: ['记事'] },
]

function servicesPlugin(options: { slots?: boolean; repoVisible?: boolean } = {}): PluginInfo {
  const { slots = true, repoVisible = false } = options
  return makePlugin(
    'apphub-services',
    {
      nav: NAV_ROUTES.map((item) => ({
        pluginId: 'apphub-services',
        path: item.path,
        label: item.label,
        icon: item.icon,
        group: '',
        order: item.order,
        visible: item.path === '/repositories' ? repoVisible : true,
      })),
      routes: NAV_ROUTES.map((item) => ({
        pluginId: 'apphub-services',
        path: item.path,
        mountPath: item.path,
        title: item.title,
        keywords: item.keywords,
        mode: 'component' as const,
        componentExport: 'default',
        effective: true,
        entryUrl: SERVICE_ENTRY,
      })),
      slots: slots
        ? [
            {
              pluginId: 'apphub-services',
              slot: 'shell.topbar.status',
              mode: 'append',
              priority: 10,
              entryMode: 'component',
              componentExport: 'WatchPill',
              entryUrl: '/plugin-assets/services@1.0.0/status.mjs',
            },
            {
              pluginId: 'apphub-services',
              slot: 'shell.topbar.actions',
              mode: 'append',
              priority: 20,
              entryMode: 'component',
              componentExport: 'TickButton',
              entryUrl: '/plugin-assets/services@1.0.0/actions.mjs',
            },
          ]
        : [],
    },
    { name: '服务和进程', version: '1.0.0' },
  )
}

function themePlugin(options: { slots?: boolean } = {}): PluginInfo {
  const { slots = true } = options
  return makePlugin(
    'apphub-theme',
    {
      slots: slots
        ? [
            {
              pluginId: 'apphub-theme',
              slot: 'shell.topbar.actions',
              mode: 'append',
              priority: 10,
              entryMode: 'component',
              componentExport: 'ThemeButton',
              entryUrl: '/plugin-assets/theme@1.0.0/actions.mjs',
            },
          ]
        : [],
    },
    { name: '皮肤样式', version: '1.0.0' },
  )
}

/* ------------------------------------------------------------ 插件桩组件 */

const PageStub = defineComponent({
  name: 'PageStub',
  setup() {
    return () =>
      h('div', { class: 'stub-page' }, [
        h('div', { class: 'svc-row' }, [h('span', { class: 'svc-name' }, '示例服务')]),
        h('div', { class: 'card' }, [h('div', { class: 'card-title' }, '示例分组')]),
        h('div', { class: 'stub-page-note' }, '插件页面'),
      ])
  },
})

const WatchPillStub = defineComponent({
  name: 'WatchPillStub',
  setup() {
    return () =>
      h('span', { class: 'slot-status', title: '看门狗线程在跑（来自插件槽）' }, [
        h('span', { class: 'pill pill-normal' }, [h('span', { class: 'dot' }), '看门狗在跑']),
      ])
  },
})

const ThemeButtonStub = defineComponent({
  name: 'ThemeButtonStub',
  setup() {
    return () => h('button', { class: 'theme-btn topbar-theme', type: 'button' }, '跟随系统')
  },
})

const TickButtonStub = defineComponent({
  name: 'TickButtonStub',
  setup() {
    return () => h('button', { class: 'btn btn-primary tick-btn', type: 'button' }, '立即检查')
  },
})

/** 计数页面：用来观察 KeepAlive 是否真的保留/销毁实例。 */
function makeCountingPage(label: string) {
  const counts = { mounts: 0, unmounts: 0 }
  const page = defineComponent({
    name: 'CountingPage',
    setup() {
      onMounted(() => {
        counts.mounts += 1
      })
      onBeforeUnmount(() => {
        counts.unmounts += 1
      })
      return () => h('div', { class: 'page counting-page' }, label)
    },
  })
  return { page, counts }
}

function installLoader(): ReturnType<typeof vi.fn> {
  const loader = vi.fn(async (url: string) => {
    if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
    if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
    if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
    return { default: PageStub }
  })
  vi.stubGlobal('__APPHUB_PLUGIN_LOADER__', loader)
  return loader
}

/* ------------------------------------------------------------ fetch 与 matchMedia */

let payload: PluginsPayload
let consoleSettings: Record<string, unknown>
let authRequired = false
let loginFailure: 'network' | 'rejected' | null = null

function baseConsoleSettings(): Record<string, unknown> {
  return {
    token_set: false,
    token_hint: '',
    bind_host: '127.0.0.1',
    bind_port: 5100,
    tick_interval_s: null,
    app_title: '部署中枢',
    app_subtitle: 'apphub',
    logo: '',
    log_keep_days: 7,
    port_labels: [],
    port_labels_default: true,
    process_labels: [],
    process_labels_default: true,
    loopback_only: true,
  }
}

function installFetchMock(): ReturnType<typeof vi.fn> {
  const mock = vi.fn(async (input: unknown, init: RequestInit = {}) => {
    const url = String(input)
    const method = String(init.method ?? 'GET').toUpperCase()

    if (url.startsWith('/api/auth/status')) return envelopeResponse({ required: authRequired })
    if (url.startsWith('/api/auth/login')) {
      if (loginFailure === 'network') throw new TypeError('Failed to fetch')
      if (loginFailure === 'rejected') return envelopeResponse(null, 6013, '访问令牌不正确')
      return envelopeResponse({ required: authRequired, ok: true })
    }
    if (url.startsWith('/api/console/settings')) return envelopeResponse(consoleSettings)
    if (url.startsWith('/api/plugins/available')) return envelopeResponse([])
    if (url.startsWith('/api/plugins')) return envelopeResponse(payload)
    if (url.startsWith('/api/health')) {
      return envelopeResponse({
        status: 'ok',
        uptime_s: 3725,
        watchdog: { running: true, interval_s: 3 },
        server_time: '2026-11-27T15:00:00',
        plugins_revision: payload.revision,
        profile: payload.profile,
        safe_mode: payload.safe_mode,
      })
    }
    if (method === 'GET' && url.startsWith('/api/services')) return envelopeResponse({ services: [] })
    return envelopeResponse({})
  })
  vi.stubGlobal('fetch', mock)
  return mock
}

function stubMatchMedia(matches: Record<string, boolean>): void {
  vi.stubGlobal('matchMedia', (query: string) => ({
    media: query,
    matches: matches[query] ?? false,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    addListener: () => undefined,
    removeListener: () => undefined,
  }))
}

async function settle(): Promise<void> {
  await flushPromises()
  await flushPromises()
  await flushPromises()
  await nextTick()
}

async function mountApp(): Promise<VueWrapper> {
  const wrapper = mount(App, {
    attachTo: document.body,
    global: { plugins: [router, ElConfigProvider, ElSwitch, ElDrawer] },
  })
  await settle()
  return wrapper
}

async function search(wrapper: VueWrapper, keyword: string) {
  const input = wrapper.find('.topbar .search input')
  await input.setValue(keyword)
  await flushPromises()
  return input
}

beforeEach(async () => {
  __resetShellStoreForTests()
  stopShellPolling()
  apiStatus.backendDown = false
  apiStatus.unauthorized = false
  window.localStorage.clear()
  document.body.className = ''
  document.head.querySelectorAll('link[rel="icon"]').forEach((node) => node.remove())
  document.head.querySelectorAll('link[data-plugin-css]').forEach((node) => node.remove())
  authRequired = false
  loginFailure = null
  consoleSettings = baseConsoleSettings()
  payload = makePayload([themePlugin(), servicesPlugin()])
  installFetchMock()
  installLoader()
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  stubMatchMedia({})

  await refreshPlugins()
  await router.replace('/')
  await router.isReady()
})

afterEach(() => {
  stopShellPolling()
  __resetShellStoreForTests()
  vi.unstubAllGlobals()
  document.body.className = ''
  document.head.querySelectorAll('link[rel="icon"]').forEach((node) => node.remove())
  document.head.querySelectorAll('link[data-plugin-css]').forEach((node) => node.remove())
})

describe('动态外壳：标签条与导航', () => {
  it('标签条按 nav 顺序铺开，设置固定最后，无关闭/加号', async () => {
    const wrapper = await mountApp()

    const labels = wrapper.findAll('.asl-tab').map((item) => item.find('.asl-tab-title').text())
    expect(labels).toEqual(['服务', '应用', '进程', '事件', '资源', '笔记', '设置'])
    expect(wrapper.findAll('.asl-tab-x')).toHaveLength(0)
    expect(wrapper.findAll('.asl-tab-add')).toHaveLength(0)
    expect(wrapper.text()).not.toContain('全局 · 无项目')
    wrapper.unmount()
  })

  it('仓库项由后端 visible 决定：隐藏时不进标签条，开放后按 order 插入且设置仍在最后', async () => {
    const wrapper = await mountApp()
    expect(wrapper.findAll('.asl-tab-title').map((item) => item.text())).not.toContain('仓库')

    payload = makePayload([themePlugin(), servicesPlugin({ repoVisible: true })], {
      revision: payload.revision + 1,
    })
    await refreshPlugins()
    await settle()

    const labels = wrapper.findAll('.asl-tab-title').map((item) => item.text())
    expect(labels).toEqual(['服务', '应用', '仓库', '进程', '事件', '资源', '笔记', '设置'])
    wrapper.unmount()
  })
})

describe('KeepAlive：keepAlive 路由缓存与禁用清理', () => {
  it('keepAlive 路由切屏保留实例；插件禁用后路由与缓存一起清掉并触发卸载', async () => {
    let mounts = 0
    let unmounts = 0
    const CountingPage = defineComponent({
      name: 'CountingPage',
      setup() {
        onMounted(() => {
          mounts += 1
        })
        onBeforeUnmount(() => {
          unmounts += 1
        })
        return () => h('div', { class: 'page counting-page' }, 'keepalive')
      },
    })
    vi.stubGlobal(
      '__APPHUB_PLUGIN_LOADER__',
      vi.fn(async (url: string) => {
        // 只让 keepalpha 的页面加载计数组件；顶栏槽位仍走桩组件，避免把槽位挂载算进页面计数
        if (url.includes('keepalpha')) return { default: CountingPage }
        if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
        if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
        if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
        return { default: PageStub }
      }),
    )
    const kaPlugin = makePlugin('keepalpha', {
      nav: [
        { pluginId: 'keepalpha', path: '/ka-a', label: 'KA', icon: 'layers', group: '', order: 1, visible: true },
        { pluginId: 'keepalpha', path: '/ka-b', label: 'KB', icon: 'layers', group: '', order: 2, visible: true },
      ],
      routes: [
        {
          pluginId: 'keepalpha',
          path: '/ka-a',
          mountPath: '/ka-a',
          title: 'KA',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          keepAlive: true,
          effective: true,
          entryUrl: '/plugin-assets/keepalpha@1.0.0/index.mjs',
        },
        {
          pluginId: 'keepalpha',
          path: '/ka-b',
          mountPath: '/ka-b',
          title: 'KB',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          keepAlive: true,
          effective: true,
          entryUrl: '/plugin-assets/keepalpha@1.0.0/index.mjs',
        },
      ],
    })
    payload = makePayload([themePlugin(), servicesPlugin(), kaPlugin])
    await refreshPlugins()
    await router.replace('/ka-a')
    const wrapper = await mountApp()
    expect(mounts).toBe(1)

    await router.push('/ka-b')
    await settle()
    expect(mounts).toBe(2)
    // 回到 /ka-a 应命中 KeepAlive 缓存，不重新挂载
    await router.push('/ka-a')
    await settle()
    expect(mounts).toBe(2)
    expect(wrapper.find('.counting-page').exists()).toBe(true)

    // 离开插件页（服务首页），再禁用插件：两页缓存都被剪掉并卸载
    await router.push('/')
    await settle()
    expect(mounts).toBe(2)

    // 禁用插件：路由移除 + keepNames 收缩 → 两页缓存都被剪掉并卸载
    payload = makePayload([themePlugin(), servicesPlugin()])
    await refreshPlugins()
    await settle()
    expect(unmounts).toBe(2)
    wrapper.unmount()
  })

  it('没有任何 keepAlive 路由时不缓存普通插件页（哨兵 include）', async () => {
    const plain = makeCountingPage('plain')
    vi.stubGlobal(
      '__APPHUB_PLUGIN_LOADER__',
      vi.fn(async (url: string) => {
        if (url.includes('plainpage')) return { default: plain.page }
        if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
        if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
        if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
        return { default: PageStub }
      }),
    )
    const plainPlugin = makePlugin(
      'plainpage',
      {
        nav: [{ pluginId: 'plainpage', path: '/plain', label: '普通页', icon: 'layers', group: '', order: 1, visible: true }],
        routes: [
          {
            pluginId: 'plainpage',
            path: '/plain',
            mountPath: '/plain',
            title: '普通页',
            keywords: [],
            mode: 'component',
            componentExport: 'default',
            effective: true,
            entryUrl: '/plugin-assets/plainpage@1.0.0/index.mjs',
          },
        ],
      },
    )
    payload = makePayload([themePlugin(), servicesPlugin(), plainPlugin])
    await refreshPlugins()
    await router.replace('/plain')
    const wrapper = await mountApp()
    expect(plain.counts.mounts).toBe(1)

    await router.push('/')
    await settle()
    // 非 keepAlive 页离开时应正常卸载，而不是被 KeepAlive 全量缓存。
    expect(plain.counts.unmounts).toBe(1)

    await router.push('/plain')
    await settle()
    expect(plain.counts.mounts).toBe(2)
    wrapper.unmount()
  })

  it('没有 nav 项的 keepAlive 路由也进入 keepNames 并由 KeepAlive 缓存', async () => {
    const ka = makeCountingPage('ka')
    vi.stubGlobal(
      '__APPHUB_PLUGIN_LOADER__',
      vi.fn(async (url: string) => {
        if (url.includes('keepalpha')) return { default: ka.page }
        if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
        if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
        if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
        return { default: PageStub }
      }),
    )
    const kaPlugin = makePlugin('keepalpha', {
      nav: [],
      routes: [
        {
          pluginId: 'keepalpha',
          path: '/ka-hidden',
          mountPath: '/ka-hidden',
          title: '无导航缓存页',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          keepAlive: true,
          effective: true,
          entryUrl: '/plugin-assets/keepalpha@1.0.0/index.mjs',
        },
      ],
    })
    payload = makePayload([themePlugin(), servicesPlugin(), kaPlugin])
    await refreshPlugins()
    await router.replace('/ka-hidden')
    const wrapper = await mountApp()
    expect(ka.counts.mounts).toBe(1)

    await router.push('/')
    await settle()
    expect(ka.counts.unmounts).toBe(0)
    await router.push('/ka-hidden')
    await settle()
    expect(ka.counts.mounts).toBe(1)
    wrapper.unmount()
  })

  it('当前正在看的 plugin 页被禁用：自动回退首页、卸载旧页且不再给已禁用插件挂新实例', async () => {
    const ka = makeCountingPage('ka')
    vi.stubGlobal(
      '__APPHUB_PLUGIN_LOADER__',
      vi.fn(async (url: string) => {
        if (url.includes('keepalpha')) return { default: ka.page }
        if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
        if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
        if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
        return { default: PageStub }
      }),
    )
    const kaPlugin = makePlugin('keepalpha', {
      nav: [{ pluginId: 'keepalpha', path: '/ka-a', label: 'KA', icon: 'layers', group: '', order: 1, visible: true }],
      routes: [
        {
          pluginId: 'keepalpha',
          path: '/ka-a',
          mountPath: '/ka-a',
          title: 'KA',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          keepAlive: true,
          effective: true,
          entryUrl: '/plugin-assets/keepalpha@1.0.0/index.mjs',
        },
      ],
    })
    payload = makePayload([themePlugin(), servicesPlugin(), kaPlugin])
    await refreshPlugins()
    await router.replace('/ka-a')
    const wrapper = await mountApp()
    expect(router.currentRoute.value.path).toBe('/ka-a')
    expect(ka.counts.mounts).toBe(1)

    // 用户仍停留在 /ka-a 时从插件管理禁用该插件
    payload = makePayload([themePlugin(), servicesPlugin()], { revision: payload.revision + 1 })
    await refreshPlugins()
    await settle()
    await settle()

    expect(router.currentRoute.value.path).toBe('/')
    // 禁用后不能再给该插件重新挂 PluginView。
    expect(ka.counts.mounts).toBe(1)
    expect(ka.counts.unmounts).toBe(1)
    expect(wrapper.find('.counting-page').exists()).toBe(false)
    expect(wrapper.find('.svc-row').exists()).toBe(true)
    wrapper.unmount()
  })

  it('include 从非空收缩到空（所有 keepAlive 插件被禁用）时旧缓存被剪掉并卸载', async () => {
    const ka = makeCountingPage('ka')
    const plain = makeCountingPage('plain')
    vi.stubGlobal(
      '__APPHUB_PLUGIN_LOADER__',
      vi.fn(async (url: string) => {
        if (url.includes('keepalpha')) return { default: ka.page }
        if (url.includes('plainpage')) return { default: plain.page }
        if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
        if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
        if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
        return { default: PageStub }
      }),
    )
    const kaPlugin = makePlugin('keepalpha', {
      nav: [
        { pluginId: 'keepalpha', path: '/ka-a', label: 'KA', icon: 'layers', group: '', order: 1, visible: true },
        { pluginId: 'keepalpha', path: '/ka-b', label: 'KB', icon: 'layers', group: '', order: 2, visible: true },
      ],
      routes: [
        {
          pluginId: 'keepalpha',
          path: '/ka-a',
          mountPath: '/ka-a',
          title: 'KA',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          keepAlive: true,
          effective: true,
          entryUrl: '/plugin-assets/keepalpha@1.0.0/index.mjs',
        },
        {
          pluginId: 'keepalpha',
          path: '/ka-b',
          mountPath: '/ka-b',
          title: 'KB',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          keepAlive: true,
          effective: true,
          entryUrl: '/plugin-assets/keepalpha@1.0.0/index.mjs',
        },
      ],
    })
    const plainPlugin = makePlugin('plainpage', {
      nav: [{ pluginId: 'plainpage', path: '/plain', label: '普通页', icon: 'layers', group: '', order: 3, visible: true }],
      routes: [
        {
          pluginId: 'plainpage',
          path: '/plain',
          mountPath: '/plain',
          title: '普通页',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          effective: true,
          entryUrl: '/plugin-assets/plainpage@1.0.0/index.mjs',
        },
      ],
    })
    payload = makePayload([themePlugin(), servicesPlugin(), kaPlugin, plainPlugin])
    await refreshPlugins()
    await router.replace('/ka-a')
    const wrapper = await mountApp()
    await router.push('/ka-b')
    await settle()
    expect(ka.counts.mounts).toBe(2)
    // 离开 keepAlive 插件页到普通页：两个插件页留在缓存里（不卸载）
    await router.push('/plain')
    await settle()
    expect(ka.counts.unmounts).toBe(0)

    // 禁用 keepalpha：include 从 [ka-a,ka-b] 缩成哨兵，两个缓存页都应被剪掉卸载
    payload = makePayload([themePlugin(), servicesPlugin(), plainPlugin], {
      revision: payload.revision + 1,
    })
    await refreshPlugins()
    await settle()
    expect(router.currentRoute.value.path).toBe('/plain')
    expect(ka.counts.unmounts).toBe(2)
    expect(plain.counts.mounts).toBe(1)
    expect(plain.counts.unmounts).toBe(0)
    wrapper.unmount()
  })

  it('当前 keepAlive 页插件升级版本：重新导航到新宿主，只挂新版本一次并卸载旧页', async () => {
    const v1 = makeCountingPage('v1')
    const v2 = makeCountingPage('v2')
    const loadedUrls: string[] = []
    vi.stubGlobal(
      '__APPHUB_PLUGIN_LOADER__',
      vi.fn(async (url: string) => {
        if (url.includes('keepalpha')) {
          loadedUrls.push(url)
          return { default: url.includes('@2.0.0') ? v2.page : v1.page }
        }
        if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
        if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
        if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
        return { default: PageStub }
      }),
    )
    const makeKa = (version: string) =>
      makePlugin(
        'keepalpha',
        {
          nav: [{ pluginId: 'keepalpha', path: '/ka-a', label: 'KA', icon: 'layers', group: '', order: 1, visible: true }],
          routes: [
            {
              pluginId: 'keepalpha',
              path: '/ka-a',
              mountPath: '/ka-a',
              title: 'KA',
              keywords: [],
              mode: 'component',
              componentExport: 'default',
              keepAlive: true,
              effective: true,
              entryUrl: `/plugin-assets/keepalpha@${version}/index.mjs`,
            },
          ],
        },
        {
          version,
          webBaseUrl: `/plugin-assets/keepalpha@${version}/`,
          entryUrl: `/plugin-assets/keepalpha@${version}/index.mjs`,
        },
      )
    payload = makePayload([themePlugin(), servicesPlugin(), makeKa('1.0.0')])
    await refreshPlugins()
    await router.replace('/ka-a')
    const wrapper = await mountApp()
    expect(v1.counts.mounts).toBe(1)
    expect(wrapper.find('.counting-page').text()).toBe('v1')

    payload = makePayload([themePlugin(), servicesPlugin(), makeKa('2.0.0')], {
      revision: payload.revision + 1,
    })
    await refreshPlugins()
    await settle()
    await settle()

    expect(router.currentRoute.value.path).toBe('/ka-a')
    expect(loadedUrls).toContain('/plugin-assets/keepalpha@2.0.0/index.mjs')
    // 旧版本宿主不能被重新挂载。
    expect(v1.counts.mounts).toBe(1)
    expect(v1.counts.unmounts).toBe(1)
    expect(v2.counts.mounts).toBe(1)
    expect(v2.counts.unmounts).toBe(0)
    expect(wrapper.find('.counting-page').text()).toBe('v2')
    wrapper.unmount()
  })

  it('带路径参数的插件路由正常渲染；当前页被禁用时能自动回退首页', async () => {
    const dyn = makeCountingPage('dyn')
    vi.stubGlobal(
      '__APPHUB_PLUGIN_LOADER__',
      vi.fn(async (url: string) => {
        if (url.includes('dynpage')) return { default: dyn.page }
        if (url.endsWith('/status.mjs')) return { WatchPill: WatchPillStub }
        if (url.includes('/theme')) return { ThemeButton: ThemeButtonStub }
        if (url.endsWith('/actions.mjs')) return { TickButton: TickButtonStub }
        return { default: PageStub }
      }),
    )
    const dynPlugin = makePlugin('dynpage', {
      nav: [],
      routes: [
        {
          pluginId: 'dynpage',
          path: '/detail/:id',
          mountPath: '/detail/:id',
          title: '详情',
          keywords: [],
          mode: 'component',
          componentExport: 'default',
          effective: true,
          entryUrl: '/plugin-assets/dynpage@1.0.0/index.mjs',
        },
      ],
    })
    payload = makePayload([themePlugin(), servicesPlugin(), dynPlugin])
    await refreshPlugins()
    await router.replace('/detail/42')
    const wrapper = await mountApp()
    expect(router.currentRoute.value.path).toBe('/detail/42')
    expect(dyn.counts.mounts).toBe(1)
    expect(wrapper.find('.counting-page').text()).toBe('dyn')

    payload = makePayload([themePlugin(), servicesPlugin()], { revision: payload.revision + 1 })
    await refreshPlugins()
    await settle()
    await settle()
    expect(router.currentRoute.value.path).toBe('/')
    expect(dyn.counts.mounts).toBe(1)
    expect(dyn.counts.unmounts).toBe(1)
    expect(wrapper.find('.counting-page').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('动态外壳：顶栏状态区与动作槽', () => {
  it('无槽位条目时显示壳中性兜底药丸与运行时长，不出现空动作按钮', async () => {
    payload = makePayload([servicesPlugin({ slots: false })])
    await refreshPlugins()
    await router.replace('/')
    const wrapper = await mountApp()

    const status = wrapper.find('.topbar-status')
    expect(status.find('.pill').text()).toContain('壳正常 · 1 插件运行中')
    expect(status.find('.env-chip').text()).toContain('已运行')
    expect(wrapper.find('.topbar').text()).not.toContain(window.location.origin)
    expect(wrapper.find('.console-line').text()).toContain(window.location.origin)
    expect(wrapper.find('.topbar-theme').exists()).toBe(false)
    expect(wrapper.find('.tick-btn').exists()).toBe(false)
    wrapper.unmount()
  })

  it('槽位条目按契约渲染 WatchPill / ThemeButton / TickButton，顶栏不重复显示地址', async () => {
    const wrapper = await mountApp()

    const status = wrapper.find('.topbar-status')
    expect(status.find('.slot-status').exists()).toBe(true)
    expect(status.find('.slot-status').attributes('title')).toContain('看门狗线程在跑')
    expect(status.find('.pill').classes()).toContain('pill-normal')
    expect(status.find('.env-chip').text()).toContain('已运行')
    expect(wrapper.find('.topbar .theme-btn.topbar-theme').exists()).toBe(true)
    expect(wrapper.find('.topbar .tick-btn').exists()).toBe(true)
    expect(wrapper.find('.topbar').text()).not.toContain(window.location.origin)
    wrapper.unmount()
  })
})

describe('动态外壳：全局搜索', () => {
  it('页面搜索命中 nav 与 keywords，回车跳到对应路由', async () => {
    const wrapper = await mountApp()
    const input = await search(wrapper, '端口')

    const hit = wrapper.findAll('.search-hit').find((item) => item.text().includes('进程'))
    expect(hit).toBeTruthy()
    expect(hit!.find('.search-hit-kind').text()).toBe('页面')

    await input.trigger('keydown', { key: 'Enter' })
    await settle()

    expect(router.currentRoute.value.path).toBe('/ports')
    expect(wrapper.findAll('.search-hit')).toHaveLength(0)
    wrapper.unmount()
  })

  it('插件 provider 返回 service hit：回车跳转并用 .svc-row/.svc-name 定位高亮', async () => {
    const provider = vi.fn((query: string) =>
      query.includes('示例服务')
        ? [
            {
              key: 'service:demo-web',
              kind: 'service',
              title: '示例服务',
              hint: '示例分组 · demo-web · 运行中',
              path: '/',
              anchor: '示例服务',
              score: 200,
            },
          ]
        : [],
    )
    registerSearchProvider('test-services', provider)
    const wrapper = await mountApp()

    const input = await search(wrapper, '示例服务')
    const hits = wrapper.findAll('.search-hit')
    expect(hits).toHaveLength(1)
    expect(hits[0].text()).toContain('示例服务')
    expect(hits[0].text()).toContain('示例分组')
    expect(hits[0].find('.search-hit-kind').text()).toBe('条目')

    await input.trigger('keydown', { key: 'Enter' })
    await settle()
    await settle()

    expect(router.currentRoute.value.path).toBe('/')
    const target = wrapper
      .findAll('.svc-row')
      .find((item) => item.find('.svc-name').text() === '示例服务')
    expect(target).toBeTruthy()
    expect(target!.classes()).toContain('is-search-hit')
    wrapper.unmount()
  })

  it('插件 provider 返回 group hit：用 .card/.card-title 定位高亮', async () => {
    registerSearchProvider('test-groups', (query: string) =>
      query.includes('分组定位')
        ? [
            {
              key: 'group:示例分组',
              kind: 'group',
              title: '示例分组',
              hint: '1 个条目 · 在服务屏上定位',
              path: '/',
              anchor: '示例分组',
              score: 300,
            },
          ]
        : [],
    )
    const wrapper = await mountApp()

    await search(wrapper, '分组定位')
    const hit = wrapper.find('.search-hit')
    expect(hit.exists()).toBe(true)
    expect(hit.find('.search-hit-kind').text()).toBe('分组')
    await hit.trigger('click')
    await settle()
    await settle()

    const card = wrapper
      .findAll('.card')
      .find((item) => item.find('.card-title').text() === '示例分组')
    expect(card).toBeTruthy()
    expect(card!.classes()).toContain('is-search-hit')
    wrapper.unmount()
  })

  it('空查询不调用 provider；搜不到时给出空提示；Ctrl+K 聚焦搜索框', async () => {
    const provider = vi.fn(() => [])
    registerSearchProvider('empty-provider', provider)
    const wrapper = await mountApp()
    expect(provider).not.toHaveBeenCalled()

    await search(wrapper, 'zzz-不存在')
    expect(provider).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('.search-hit')).toHaveLength(0)
    expect(wrapper.find('.search-pop').text()).toContain('没有匹配')

    await search(wrapper, '')
    expect(wrapper.find('.search-pop').exists()).toBe(false)
    expect(provider).toHaveBeenCalledTimes(1)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true }))
    await flushPromises()
    const input = wrapper.find('.topbar .search input').element
    expect(document.activeElement).toBe(input)
    wrapper.unmount()
  })
})

describe('动态外壳：窄屏搜索', () => {
  it('窄屏下搜索框收成图标，点开后才出现输入框；命中后重新收起', async () => {
    stubMatchMedia({ '(max-width: 1100px)': true })
    registerSearchProvider('narrow-provider', (query: string) =>
      query.includes('示例任务')
        ? [
            {
              key: 'service:worker',
              kind: 'service',
              title: '示例后端',
              hint: '任务分组 · worker-api',
              path: '/',
              anchor: '示例后端',
              score: 200,
            },
          ]
        : [],
    )
    const wrapper = await mountApp()

    expect(wrapper.find('.topbar-search').classes()).toContain('is-narrow')
    const box = wrapper.find('.topbar .search')
    expect(box.classes()).toContain('is-collapsed')
    expect(wrapper.find('.topbar .search .kbd').exists()).toBe(false)

    await box.trigger('click')
    await flushPromises()
    expect(wrapper.find('.topbar .search').classes()).not.toContain('is-collapsed')
    expect(document.activeElement).toBe(wrapper.find('.topbar .search input').element)

    const input = await search(wrapper, '示例任务')
    const hit = wrapper.findAll('.search-hit')[0]
    expect(hit.text()).toContain('示例后端')
    await input.trigger('keydown', { key: 'Enter' })
    await settle()
    expect(wrapper.find('.topbar .search').classes()).toContain('is-collapsed')
    wrapper.unmount()
  })

  it('宽屏下搜索框常驻，不出现收起类名', async () => {
    stubMatchMedia({ '(max-width: 1100px)': false })
    const wrapper = await mountApp()
    expect(wrapper.find('.topbar-search').classes()).not.toContain('is-narrow')
    expect(wrapper.find('.topbar .search').classes()).not.toContain('is-collapsed')
    wrapper.unmount()
  })
})

describe('动态外壳：品牌、文档标题与 favicon', () => {
  it('document.title 跟随 shellState.brand 与当前路由标题，切屏同步更新', async () => {
    const wrapper = await mountApp()
    expect(document.title).toBe('服务 · 部署中枢')
    expect(wrapper.find('.brand-name').text()).toBe('部署中枢')

    applyBrand('theme', { title: '运维中枢', subtitle: 'apphub · 运维', logo: '' })
    await nextTick()
    await flushPromises()
    expect(document.title).toBe('服务 · 运维中枢')
    expect(wrapper.find('.brand-name').text()).toBe('运维中枢')
    expect(wrapper.find('.brand-scope').text()).toBe('apphub · 运维')

    await router.push('/ports')
    await settle()
    expect(document.title).toBe('进程 · 运维中枢')

    resetBrand('theme')
    await nextTick()
    expect(document.title).toBe('进程 · 部署中枢')
    wrapper.unmount()
  })

  it('favicon 跟随品牌 logo，清空时恢复到内置 href/type（多次自定义也不会覆盖内置值）', async () => {
    const builtin = document.createElement('link')
    builtin.rel = 'icon'
    builtin.setAttribute('type', 'image/svg+xml')
    builtin.setAttribute('href', 'data:image/svg+xml,builtin')
    document.head.appendChild(builtin)

    const iconHref = () =>
      document.querySelector<HTMLLinkElement>('link[rel="icon"]')?.getAttribute('href') ?? ''
    const iconType = () =>
      document.querySelector<HTMLLinkElement>('link[rel="icon"]')?.getAttribute('type') ?? ''

    applyBrand('theme', { title: '部署中枢', logo: 'data:image/png;base64,AAA' })
    const wrapper = await mountApp()
    expect(iconHref()).toBe('data:image/png;base64,AAA')
    expect(iconType()).toBe('')

    applyBrand('theme', { logo: 'data:image/png;base64,BBB' })
    await nextTick()
    expect(iconHref()).toBe('data:image/png;base64,BBB')

    applyBrand('theme', { logo: '' })
    await nextTick()
    expect(iconHref()).toBe('data:image/svg+xml,builtin')
    expect(iconType()).toBe('image/svg+xml')
    wrapper.unmount()
  })

  it('从没上传过图标时保留内置 favicon，不删除 href', async () => {
    const builtin = document.createElement('link')
    builtin.rel = 'icon'
    builtin.setAttribute('type', 'image/svg+xml')
    builtin.setAttribute('href', 'data:image/svg+xml,builtin')
    document.head.appendChild(builtin)

    const wrapper = await mountApp()
    const link = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
    expect(link?.getAttribute('href')).toBe('data:image/svg+xml,builtin')
    expect(link?.getAttribute('type')).toBe('image/svg+xml')
    wrapper.unmount()
  })
})

describe('动态外壳：后端未连接横幅', () => {
  it('apiStatus.backendDown 时显示横幅，恢复后收起并补读插件快照', async () => {
    const fetchMock = installFetchMock()
    const wrapper = await mountApp()
    expect(wrapper.find('.backend-banner').exists()).toBe(false)

    apiStatus.backendDown = true
    await nextTick()
    expect(wrapper.find('.backend-banner').exists()).toBe(true)
    expect(wrapper.find('.backend-banner').text()).toContain('后端未连接')

    const pluginGetsBefore = fetchMock.mock.calls.filter(
      ([url]) => String(url).startsWith('/api/plugins'),
    ).length
    apiStatus.backendDown = false
    await settle()
    expect(wrapper.find('.backend-banner').exists()).toBe(false)
    const pluginGetsAfter = fetchMock.mock.calls.filter(
      ([url]) => String(url).startsWith('/api/plugins'),
    ).length
    expect(pluginGetsAfter).toBeGreaterThan(pluginGetsBefore)
    wrapper.unmount()
  })
})

describe('动态外壳：登录态与令牌', () => {
  const TOKEN_KEY = 'as.apphub.token'

  it('后端重启时登录验证网络失败：保留本机令牌，不弹登录遮罩', async () => {
    window.localStorage.setItem(TOKEN_KEY, 'demo-token')
    authRequired = true
    loginFailure = 'network'
    stubMatchMedia({})

    const wrapper = await mountApp()
    expect(window.localStorage.getItem(TOKEN_KEY)).toBe('demo-token')
    expect(wrapper.find('.login-mask').exists()).toBe(false)
    wrapper.unmount()
  })

  it('后端明确回 6013 时才清掉令牌并弹登录遮罩', async () => {
    window.localStorage.setItem(TOKEN_KEY, 'wrong-token')
    authRequired = true
    loginFailure = 'rejected'
    stubMatchMedia({})

    const wrapper = await mountApp()
    expect(window.localStorage.getItem(TOKEN_KEY)).toBeNull()
    expect(wrapper.find('.login-mask').exists()).toBe(true)
    wrapper.unmount()
  })

  it('未登录时提交令牌：POST /api/auth/login，成功后隐藏遮罩并刷新插件', async () => {
    authRequired = true
    loginFailure = null
    stubMatchMedia({})
    const fetchMock = installFetchMock()

    const wrapper = await mountApp()
    expect(wrapper.find('.login-mask').exists()).toBe(true)

    await wrapper.find('.login-card input').setValue('demo-secret')
    await wrapper.find('.login-card').trigger('submit')
    await settle()

    const login = fetchMock.mock.calls.find(([url]) => String(url).startsWith('/api/auth/login'))
    expect(login).toBeTruthy()
    expect(window.localStorage.getItem(TOKEN_KEY)).toBe('demo-secret')
    expect(wrapper.find('.login-mask').exists()).toBe(false)
    expect(fetchMock.mock.calls.some(([url]) => String(url).startsWith('/api/plugins'))).toBe(true)
    wrapper.unmount()
  })

  it('地址栏带 ?token= 自动登录一次并从地址中抹掉', async () => {
    authRequired = true
    loginFailure = null
    stubMatchMedia({})
    window.history.replaceState({}, '', '/?token=demo-token')

    const wrapper = await mountApp()
    expect(window.localStorage.getItem(TOKEN_KEY)).toBe('demo-token')
    expect(window.location.href).not.toContain('token=')
    wrapper.unmount()
  })
})
