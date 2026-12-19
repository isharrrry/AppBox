import { defineComponent, h, provide } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ElDrawer, ElMessage, ElSwitch } from 'element-plus'
import { PLUGIN_CTX_KEY, configurePluginHost, createPluginContext } from '@apphub/sdk'
import type { Service } from '../web-src/api/services'
import TickButton from '../web-src/TickButton.vue'
import WatchPill from '../web-src/WatchPill.vue'
import { serviceSearchRoutePath } from '../web-src/service-search'
import { resetConsoleState, state } from '../web-src/store/console'

/**
 * 从旧壳 `web/tests/shell.spec.ts` 拆出的顶栏服务槽：
 * - `shell.topbar.status` → WatchPill（看门狗药丸）；
 * - `shell.topbar.actions` → TickButton（立即检查）。
 *
 * 壳 `shell.spec.ts` 只剩通用导航/登出/主题等用例；看门狗文案与操作行为在这里钉住。
 */

function envelope(data: unknown, code = 0, message = 'ok') {
  const body = { code, message, data, trace_id: 'test-trace' }
  return { status: 200, json: async () => body } as unknown as Response
}

function healthBody(running: boolean, intervalS = 3) {
  return {
    status: 'ok',
    uptime_s: 3725,
    watchdog: { running, interval_s: intervalS },
    server_time: '2026-11-27T15:00:00',
  }
}

beforeEach(() => {
  resetConsoleState()
})

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.className = ''
  serviceSearchRoutePath.value = '/'
})

describe('顶栏状态槽：看门狗药丸', () => {
  it('看门狗在跑：绿色药丸「值守中」，父级 title 说明线程与巡检周期', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => envelope(healthBody(true, 3))))
    const wrapper = mount(WatchPill)
    await flushPromises()

    const pill = wrapper.find('.pill.pill-normal')
    expect(pill.exists()).toBe(true)
    expect(pill.text()).toContain('值守中')
    const parent = wrapper.find('.slot-status')
    const title = parent.attributes('title') ?? ''
    expect(title).toContain('看门狗线程在跑')
    expect(title).toContain('巡检周期 3s')
    wrapper.unmount()
  })

  it('看门狗没跑：告警色「值守未开」，title 说明不会自动拉起', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => envelope(healthBody(false, 3))))
    const wrapper = mount(WatchPill)
    await flushPromises()

    const pill = wrapper.find('.pill.pill-warn')
    expect(pill.exists()).toBe(true)
    expect(pill.text()).toContain('值守未开')
    expect(wrapper.find('.slot-status').attributes('title')).toContain('看门狗线程未运行')
    wrapper.unmount()
  })

  it('读不到 /api/health：故障色「后端未连接」', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('connect refused')
      }),
    )
    const wrapper = mount(WatchPill)
    await flushPromises()

    const pill = wrapper.find('.pill.pill-fault')
    expect(pill.exists()).toBe(true)
    expect(pill.text()).toContain('后端未连接')
    wrapper.unmount()
  })
})

describe('顶栏动作槽：立即检查', () => {
  function stubRoutes(tickData: unknown, tickCode = 0, tickMessage = 'ok') {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        const path = String(url)
        if (path.startsWith('/api/tick')) return envelope(tickData, tickCode, tickMessage)
        if (path.startsWith('/api/services')) {
          return envelope({ repo_root: 'D:/repo', tick_interval_s: 3, warnings: [], services: [], ports: [] })
        }
        if (path.startsWith('/api/events')) return envelope({ events: [] })
        return envelope({})
      }),
    )
  }

  it('点按钮跑一轮并汇总：状态变化 N · 值守补拉 N（有失败再追加）', async () => {
    stubRoutes({
      changed: [{ service_id: 'a' }],
      watchdog: [{ service_id: 'b', backoff_s: 5 }],
      errors: [{ service_id: 'c', message: 'boom' }],
      busy: false,
    })
    vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
    vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
    vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)

    const wrapper = mount(TickButton)
    await flushPromises()
    await wrapper.find('button.btn.btn-primary').trigger('click')
    await flushPromises()

    expect(ElMessage.success).toHaveBeenCalledTimes(1)
    expect(String(vi.mocked(ElMessage.success).mock.calls[0][0])).toBe(
      '已检查：状态变化 1 · 值守补拉 1 · 失败 1',
    )
    expect(ElMessage.info).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('撞上正在跑的一轮（busy）：提示跳过而不是报成功', async () => {
    stubRoutes({ changed: [], watchdog: [], errors: [], busy: true })
    vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
    vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
    vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)

    const wrapper = mount(TickButton)
    await flushPromises()
    await wrapper.find('button.btn.btn-primary').trigger('click')
    await flushPromises()

    expect(ElMessage.info).toHaveBeenCalledWith('上一轮检查还没结束，本轮已跳过')
    expect(ElMessage.success).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('接口业务失败：错误提示原样带出后端原因', async () => {
    stubRoutes(null, 6007, '清单有误')
    vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
    vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
    vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)

    const wrapper = mount(TickButton)
    await flushPromises()
    await wrapper.find('button.btn.btn-primary').trigger('click')
    await flushPromises()

    expect(ElMessage.error).toHaveBeenCalledTimes(1)
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toContain('清单有误')
    wrapper.unmount()
  })
})

describe('全局搜索：服务/分组搜索源（常驻顶栏槽位）', () => {
  function sampleService(): Service {
    return {
      id: 'demo-web',
      label: '示例服务',
      group: '示例分组',
      note: 'Core 规则层',
      mode: 'server',
      mode_label: '浏览器宿主',
      default_mode: 'server',
      modes: [],
      status: 'running',
      pid: 4242,
      started_at: null,
      stopped_at: null,
      exit_code: null,
      last_error: '',
      starts: 1,
      failures: 0,
      watchdog: false,
      watch_suppressed: false,
      interval_s: 5,
      startup_timeout_s: 90,
      last_watch_at: null,
      last_watch_reason: '',
      listen: [],
      ready: true,
    }
  }

  it('provider 返回 service/group 命中（带 path 与 anchor），卸载时注销', async () => {
    const providers: Array<{ pluginId: string; provider: (query: string) => any[] }> = []
    const off = vi.fn()
    configurePluginHost({
      registerSearchProvider: (pluginId, provider) => {
        providers.push({ pluginId, provider })
        return off
      },
    })
    vi.stubGlobal('fetch', vi.fn(async () => envelope({})))

    resetConsoleState()
    state.loading = false
    state.services = [sampleService()]

    const ctx = createPluginContext('apphub-services')
    const Host = defineComponent({
      setup() {
        provide(PLUGIN_CTX_KEY, ctx)
        return () => h(WatchPill)
      },
    })
    const wrapper = mount(Host, { global: { plugins: [ElSwitch, ElDrawer] } })
    await flushPromises()

    expect(providers).toHaveLength(1)
    expect(providers[0].pluginId).toBe('apphub-services')
    const serviceHits = providers[0].provider('示例服务')
    expect(serviceHits.some((hit) => hit.kind === 'service' && hit.anchor === '示例服务' && hit.path === '/')).toBe(true)
    const groupHits = providers[0].provider('示例分组')
    expect(groupHits.some((hit) => hit.kind === 'group' && hit.anchor === '示例分组')).toBe(true)
    expect(providers[0].provider('完全不匹配')).toEqual([])

    wrapper.unmount()
    expect(off).toHaveBeenCalled()

    // 还原宿主钩子，避免影响后续用例
    configurePluginHost({ registerSearchProvider: () => () => undefined })
  })

  it('首页 / 被其它插件接管时，服务搜索命中跳到备用入口 /services', async () => {
    const providers: Array<{ pluginId: string; provider: (query: string) => any[] }> = []
    configurePluginHost({
      registerSearchProvider: (pluginId, provider) => {
        providers.push({ pluginId, provider })
        return () => undefined
      },
    })
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: unknown) => {
        const url = String(input)
        if (url === '/api/plugins') {
          return envelope({ plugins: [], route_overrides: { '/': 'apphub-other' } })
        }
        return envelope({})
      }),
    )

    resetConsoleState()
    state.loading = false
    state.services = [sampleService()]

    const ctx = createPluginContext('apphub-services')
    const Host = defineComponent({
      setup() {
        provide(PLUGIN_CTX_KEY, ctx)
        return () => h(WatchPill)
      },
    })
    const wrapper = mount(Host)
    await flushPromises()

    expect(providers).toHaveLength(1)
    const hits = providers[0].provider('示例服务')
    expect(hits.some((hit) => hit.kind === 'service' && hit.path === '/services')).toBe(true)

    wrapper.unmount()
    ctx.dispose()
    configurePluginHost({ registerSearchProvider: () => () => undefined })
  })
})
