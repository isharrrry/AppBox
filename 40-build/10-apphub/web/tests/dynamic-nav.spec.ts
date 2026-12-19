import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { apiStatus } from '@/api/http'
import { router } from '@/router'
import PluginWelcome from '@/screens/PluginWelcome.vue'
import {
  __resetShellStoreForTests,
  installPluginRoutes,
  navItems,
  refreshPlugins,
  settingsTabItems,
  shellState,
  startShellPolling,
  stopShellPolling,
} from '@/store/shell'
import type { PluginContributions, PluginInfo, PluginsPayload } from '@/plugin-sdk/types'

/**
 * 动态导航 / 路由测试：
 * - nav 合并排序、visible=false 过滤、设置固定最后；
 * - 设置 Tab 固定两项 + 插件 Tab 排序；
 * - addRoute 后路由可达，禁用后路由被 remover 移除并回退欢迎页；
 * - 插件认领 `/` 时欢迎页让位，`root_claimed` 同步；
 * - /api/plugins 失败保留旧数据并记录 loadError；
 * - /api/health 5s 轮询发现 plugins_revision 变化重拉 /api/plugins，后台暂停/前台补拉。
 */

const envelope = (data: unknown) => ({
  status: 200,
  json: async () => ({ code: 0, message: 'ok', data, trace_id: 't' }),
})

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
    revision: 1,
    root_claimed: false,
    profile: 'bare',
    safe_mode: false,
    route_overrides: {},
    preferred_providers: {},
    diagnostics: [],
    plugins,
    ...extra,
  }
}

let payload: PluginsPayload
let healthRevision: number

function installFetchMock(): ReturnType<typeof vi.fn> {
  const mock = vi.fn(async (url: string) => {
    const path = String(url)
    if (path.startsWith('/api/plugins/available')) return envelope([])
    if (path.startsWith('/api/plugins')) return envelope(payload)
    if (path.startsWith('/api/health')) {
      return envelope({
        status: 'ok',
        uptime_s: 12,
        watchdog: { running: false, interval_s: 0 },
        server_time: '2026-12-23T00:00:00',
        plugins_revision: healthRevision,
        profile: payload.profile,
        safe_mode: payload.safe_mode,
      })
    }
    if (path.startsWith('/api/auth/status')) return envelope({ required: false })
    if (path.startsWith('/api/console/settings')) return envelope({})
    return envelope({})
  })
  vi.stubGlobal('fetch', mock)
  return mock
}

function alphaActive(): PluginInfo {
  return makePlugin('alpha', {
    nav: [
      { pluginId: 'alpha', path: '/alpha', label: '阿尔法', icon: 'layers', group: '工具', order: 20, visible: true },
      { pluginId: 'alpha', path: '/alpha-hidden', label: '隐藏项', order: 1, visible: false },
    ],
    routes: [
      {
        pluginId: 'alpha',
        path: '/alpha',
        title: '阿尔法',
        keywords: ['甲', '阿尔法关键词'],
        mode: 'component',
        componentExport: 'default',
        effective: true,
        entryUrl: '/plugin-assets/alpha@1.0.0/index.mjs',
      },
    ],
  })
}

function betaActive(): PluginInfo {
  return makePlugin('beta', {
    nav: [{ pluginId: 'beta', path: '/beta', label: '贝塔', icon: 'chip', order: 10, visible: true }],
  })
}

beforeEach(() => {
  __resetShellStoreForTests()
  apiStatus.backendDown = false
  apiStatus.unauthorized = false
  payload = makePayload([])
  healthRevision = 1
  installFetchMock()
})

afterEach(() => {
  stopShellPolling()
  __resetShellStoreForTests()
  vi.unstubAllGlobals()
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
  vi.useRealTimers()
})

describe('navItems / settingsTabItems 动态合成', () => {
  it('按 (order, path) 合并插件 nav，过滤 visible=false，设置固定最后且用 gear 图标', async () => {
    payload.plugins = [alphaActive(), betaActive()]
    await refreshPlugins()

    expect(shellState.ready).toBe(true)
    expect(navItems.value.map((item) => item.path)).toEqual(['/beta', '/alpha', '/settings'])
    expect(navItems.value.some((item) => item.path === '/alpha-hidden')).toBe(false)

    const settings = navItems.value[navItems.value.length - 1]
    expect(settings).toMatchObject({ path: '/settings', label: '设置', icon: 'gear' })
  })

  it('同 path 只保留排序靠前的一项，且插件不能覆盖壳保留的 /settings', async () => {
    payload.plugins = [
      makePlugin('first', {
        nav: [
          { path: '/dup', label: '先到', order: 5, visible: true },
          { path: '/settings', label: '假设置', order: 1, visible: true },
        ],
      }),
      makePlugin('second', {
        nav: [{ path: '/dup', label: '后到', order: 50, visible: true }],
      }),
    ]
    await refreshPlugins()

    const dup = navItems.value.filter((item) => item.path === '/dup')
    expect(dup).toHaveLength(1)
    expect(dup[0].label).toBe('先到')
    const settings = navItems.value.filter((item) => item.path === '/settings')
    expect(settings).toHaveLength(1)
    expect(settings[0].pluginId).toBe('')
  })

  it('设置 Tab：固定 general/plugin-manager + 插件 Tab，按 (isCore, order, id) 排序并带状态与入口', async () => {
    payload.plugins = [
      makePlugin('alpha', {
        settingsTabs: [
          {
            pluginId: 'alpha',
            id: 'alpha',
            title: '阿尔法设置',
            icon: 'gear',
            order: 5,
            mode: 'component',
            componentExport: 'SettingsPanel',
            schema: { fields: { poll_s: { type: 'number', default: 5 } } },
            entryUrl: '/plugin-assets/alpha@1.0.0/settings.mjs',
          },
        ],
      }),
    ]
    await refreshPlugins()

    expect(settingsTabItems.value.map((tab) => tab.id)).toEqual(['general', 'plugin-manager', 'alpha'])
    const alphaTab = settingsTabItems.value.find((tab) => tab.id === 'alpha')!
    expect(alphaTab).toMatchObject({
      pluginId: 'alpha',
      isCore: false,
      status: 'active',
      entryUrl: '/plugin-assets/alpha@1.0.0/settings.mjs',
      mode: 'component',
      componentExport: 'SettingsPanel',
      hasComponent: true,
      pluginVersion: '1.0.0',
      schema: { fields: { poll_s: { type: 'number', default: 5 } } },
    })
    const general = settingsTabItems.value[0]
    expect(general).toMatchObject({ id: 'general', title: '通用与访问', isCore: true })
  })

  it('只有 schema 没有 componentExport 的插件 Tab：hasComponent=false，componentExport 回退 default，schema 原样下发', async () => {
    payload.plugins = [
      makePlugin('beta', {
        settingsTabs: [
          {
            pluginId: 'beta',
            id: 'beta',
            title: '贝塔设置',
            icon: 'gear',
            order: 6,
            mode: 'component',
            componentExport: '',
            schema: { fields: { enabled: { type: 'boolean', default: true } } },
            entryUrl: '/plugin-assets/beta@1.0.0/index.mjs',
          },
        ],
      }),
    ]
    await refreshPlugins()
    const beta = settingsTabItems.value.find((tab) => tab.id === 'beta')!
    expect(beta.hasComponent).toBe(false)
    expect(beta.componentExport).toBe('default')
    expect(beta.schema).toEqual({ fields: { enabled: { type: 'boolean', default: true } } })
    expect(beta.webCssUrl).toBe('')
    expect(beta.pluginVersion).toBe('1.0.0')
  })
})

describe('installPluginRoutes：动态路由与禁用回退', () => {
  it('addRoute 后插件路由可达，meta 带 title/keywords/pluginId，name 带插件前缀', async () => {
    payload.plugins = [alphaActive(), betaActive()]
    await refreshPlugins()

    expect(router.hasRoute('plugin:alpha:/alpha')).toBe(true)
    await router.push('/alpha')
    expect(router.currentRoute.value.name).toBe('plugin:alpha:/alpha')
    expect(router.currentRoute.value.meta.title).toBe('阿尔法')
    expect(router.currentRoute.value.meta.pluginId).toBe('alpha')
    expect(router.currentRoute.value.meta.keywords).toEqual(['甲', '阿尔法关键词'])

    // 无插件认领 `/` 时挂欢迎页
    expect(router.hasRoute('shell:welcome')).toBe(true)
    expect(router.resolve('/').name).toBe('shell:welcome')
  })

  it('插件被禁用后路由被移除并回退欢迎页，导航同步清空插件项', async () => {
    payload.plugins = [alphaActive()]
    await refreshPlugins()
    expect(router.hasRoute('plugin:alpha:/alpha')).toBe(true)
    expect(router.hasRoute('shell:welcome')).toBe(true)

    // 即使后端仍带回贡献，前端也按 status 兜底不挂 disabled 的路由
    payload = makePayload([{ ...alphaActive(), status: 'disabled', enabled: false }], { revision: 2 })
    healthRevision = 2
    await refreshPlugins()

    expect(router.hasRoute('plugin:alpha:/alpha')).toBe(false)
    expect(router.hasRoute('shell:welcome')).toBe(true)
    expect(navItems.value.map((item) => item.path)).toEqual(['/settings'])
  })

  it('插件认领 `/` 时欢迎页被替换；取消认领后欢迎页回来', async () => {
    const homeClaimer = makePlugin('home', {
      routes: [
        {
          pluginId: 'home',
          path: '/',
          title: '插件首页',
          mode: 'component',
          componentExport: 'default',
          effective: true,
          entryUrl: '/plugin-assets/home@1.0.0/index.mjs',
        },
      ],
    })
    payload = makePayload([homeClaimer], { root_claimed: true })
    await refreshPlugins()

    expect(shellState.rootClaimed).toBe(true)
    expect(router.hasRoute('shell:welcome')).toBe(false)
    expect(router.hasRoute('plugin:home:/')).toBe(true)
    expect(router.resolve('/').name).toBe('plugin:home:/')

    payload = makePayload([], { revision: 2, root_claimed: false })
    healthRevision = 2
    await refreshPlugins()

    expect(shellState.rootClaimed).toBe(false)
    expect(router.hasRoute('plugin:home:/')).toBe(false)
    expect(router.hasRoute('shell:welcome')).toBe(true)
    expect(router.resolve('/').name).toBe('shell:welcome')
  })

  it('root_claimed=true 但快照里没有可挂的 `/` 路由时，也不挂欢迎页（尊重后端认领状态）', async () => {
    payload = makePayload([makePlugin('declarer')], { root_claimed: true })
    await refreshPlugins()
    expect(shellState.rootClaimed).toBe(true)
    expect(router.hasRoute('shell:welcome')).toBe(false)
  })

  it('installPluginRoutes 可重复调用且不残留旧路由', async () => {
    payload.plugins = [alphaActive()]
    await refreshPlugins()
    installPluginRoutes()
    installPluginRoutes()
    const pluginRoutes = router
      .getRoutes()
      .filter((record) => String(record.name ?? '').startsWith('plugin:'))
    expect(pluginRoutes.map((record) => record.name)).toEqual(['plugin:alpha:/alpha'])
    expect(router.getRoutes().filter((record) => record.name === 'shell:welcome')).toHaveLength(1)
  })
})

describe('refreshPlugins 失败与健康轮询', () => {
  it('拉取失败时保留旧插件数据，记录 loadError，并且不吞掉已挂路由', async () => {
    payload.plugins = [alphaActive()]
    await refreshPlugins()
    expect(shellState.plugins).toHaveLength(1)
    expect(shellState.loadError).toBe('')

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('网络不可达')
      }),
    )
    await refreshPlugins()

    expect(shellState.plugins).toHaveLength(1)
    expect(shellState.loadError).not.toBe('')
    expect(router.hasRoute('plugin:alpha:/alpha')).toBe(true)
  })

  it('5s 轮询 /api/health；plugins_revision 变化时立即重拉 /api/plugins', async () => {
    vi.useFakeTimers()
    payload = makePayload([], { revision: 1 })
    healthRevision = 1
    const fetchMock = installFetchMock()

    startShellPolling()
    await vi.advanceTimersByTimeAsync(0)
    expect(shellState.revision).toBe(1)

    // 后端插件发生变化：revision=2，下一轮心跳应触发重拉
    payload = makePayload([alphaActive()], { revision: 2 })
    healthRevision = 2
    await vi.advanceTimersByTimeAsync(5000)

    expect(shellState.revision).toBe(2)
    expect(shellState.plugins).toHaveLength(1)
    expect(router.hasRoute('plugin:alpha:/alpha')).toBe(true)

    const healthCalls = fetchMock.mock.calls.filter(([url]) => String(url).startsWith('/api/health'))
    expect(healthCalls.length).toBeGreaterThanOrEqual(2)
  })

  it('页面不可见时暂停轮询，回到前台立即补拉一次', async () => {
    vi.useFakeTimers()
    payload = makePayload([], { revision: 1 })
    healthRevision = 1
    const fetchMock = installFetchMock()

    startShellPolling()
    await vi.advanceTimersByTimeAsync(0)
    const countHealth = () =>
      fetchMock.mock.calls.filter(([url]) => String(url).startsWith('/api/health')).length
    const initialCalls = countHealth()
    expect(initialCalls).toBe(1)

    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(15_000)
    expect(countHealth()).toBe(initialCalls)

    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(0)
    expect(countHealth()).toBe(initialCalls + 1)
  })
})

describe('PluginWelcome：通用架子首页', () => {
  it('展示已安装数/profile/safeMode，列出可用包并一键安装（POST body=package_id）后刷新插件', async () => {
    payload = makePayload([alphaActive()], { profile: 'bare', safe_mode: true })
    const installBodies: unknown[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        const path = String(url)
        if (path.startsWith('/api/plugins/available')) {
          return envelope([
            {
              package_id: 'apphub-notes@1.0.0',
              plugin_id: 'apphub-notes',
              name: '笔记',
              version: '1.0.0',
              installed: false,
            },
            {
              package_id: 'apphub-apps@1.0.0',
              plugin_id: 'apphub-apps',
              name: '应用和仓库',
              version: '1.0.0',
              installed: true,
            },
          ])
        }
        if (path.startsWith('/api/plugins/install')) {
          installBodies.push(JSON.parse(String(init?.body ?? '{}')))
          payload = makePayload([alphaActive(), makePlugin('apphub-notes')], {
            revision: 2,
            profile: 'bare',
            safe_mode: true,
          })
          return envelope({ installed: true })
        }
        if (path.startsWith('/api/plugins')) return envelope(payload)
        return envelope({})
      }),
    )
    await refreshPlugins()

    const wrapper = mount(PluginWelcome, { global: { plugins: [router] } })
    await flushPromises()

    expect(wrapper.text()).toContain('通用架子')
    expect(wrapper.text()).toContain('尚未安装会认领首页的插件')
    expect(wrapper.text()).toContain('已安装插件 1 个')
    expect(wrapper.text()).toContain('Profile：bare')
    expect(wrapper.text()).toContain('安全模式')
    const goManager = wrapper.findAll('button').find((btn) => btn.text().includes('去插件管理'))
    expect(goManager).toBeTruthy()

    const cards = wrapper.findAll('.welcome-card')
    expect(cards).toHaveLength(2)
    expect(cards[0].text()).toContain('笔记')
    expect(cards[0].text()).toContain('v1.0.0')
    expect(cards[1].find('button').text()).toContain('已安装')
    expect(cards[1].find('button').attributes('disabled')).toBeDefined()

    await cards[0].find('button').trigger('click')
    await flushPromises()

    expect(installBodies).toEqual([{ package_id: 'apphub-notes@1.0.0' }])
    expect(shellState.plugins.map((plugin) => plugin.id)).toContain('apphub-notes')
    expect(wrapper.text()).toContain('已安装插件 2 个')
    wrapper.unmount()
  })
})
