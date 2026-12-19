import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PLUGIN_CTX_KEY } from '@apphub/sdk'
import EventsView from '../web-src/Events.vue'
import SettingsView from '../web-src/Settings.vue'

/**
 * apphub-events 前端测试：事件屏与事件日志设置 Tab。
 *
 * 用假 fetch 包住壳 `request` 的统一信封，用 provide 注入假 ctx；
 * 不依赖 store/console、api/services 或任何未落地壳模块。
 */

const EVENTS = [
  {
    seq: 2,
    at: 1_800_000_100,
    service_id: 'demo-web',
    kind: 'start',
    text: '示例服务已启动',
    source: 'supervisor',
    plugin_id: 'apphub-services',
    level: 'info',
    data: {},
  },
  {
    seq: 1,
    at: 1_800_000_000,
    service_id: 'worker',
    kind: 'error',
    text: 'API 进程异常退出',
    source: 'watchdog',
    plugin_id: 'apphub-services',
    level: 'error',
    data: {},
  },
]

const DEFAULT_SETTINGS_VALUES = {
  max_events: 300,
  persist: false,
  retention_days: 7,
  auto_refresh: false,
  refresh_interval_s: 3,
}

const eventsCalls: string[] = []
let fetchMock: ReturnType<typeof vi.fn>

function reply(data: unknown) {
  return {
    status: 200,
    json: async () => ({ code: 0, message: 'ok', data, trace_id: '' }),
  } as unknown as Response
}

function installFetch(settingsValues: Record<string, unknown> = DEFAULT_SETTINGS_VALUES) {
  eventsCalls.length = 0
  fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url.startsWith('/api/events')) {
      eventsCalls.push(url)
      return reply({ events: EVENTS })
    }
    if (url.startsWith('/api/ext/apphub-events/clear')) {
      return reply({ cleared: EVENTS.length })
    }
    if (url.startsWith('/api/plugins/apphub-events/settings')) {
      const method = String(init?.method ?? 'GET').toUpperCase()
      if (method === 'PUT') {
        const body = init?.body ? (JSON.parse(String(init.body)) as { patch?: Record<string, unknown> }) : {}
        return reply({
          pluginId: 'apphub-events',
          fingerprint: 'fp-events-next',
          values: body.patch ?? settingsValues,
          secrets: {},
        })
      }
      return reply({
        pluginId: 'apphub-events',
        fingerprint: 'fp-events',
        values: settingsValues,
        secrets: {},
      })
    }
    return reply({})
  })
  vi.stubGlobal('fetch', fetchMock)
}

function fakeCtx(overrides: Record<string, any> = {}) {
  return {
    pluginId: 'apphub-events',
    api: { request: vi.fn(), capability: vi.fn() },
    events: { on: vi.fn(() => () => undefined), emit: vi.fn() },
    ui: { toast: vi.fn(), confirm: vi.fn(async () => true) },
    theme: {
      getMode: () => 'auto',
      setMode: vi.fn(),
      registerSkin: vi.fn(),
      unregisterSkin: vi.fn(),
    },
    storage: { get: vi.fn(() => null), set: vi.fn(), remove: vi.fn() },
    settings: {
      get: vi.fn(async () => ({
        pluginId: 'apphub-events',
        fingerprint: 'fp-snapshot',
        values: { ...DEFAULT_SETTINGS_VALUES },
        secrets: {},
      })),
      save: vi.fn(async (patch: Record<string, unknown>, fingerprint?: string) => ({
        pluginId: 'apphub-events',
        fingerprint: fingerprint ? `${fingerprint}-next` : 'fp-next',
        values: patch,
        secrets: {},
      })),
      onChange: vi.fn(() => () => undefined),
    },
    search: { register: vi.fn(() => () => undefined) },
    brand: { apply: vi.fn() },
    dispose: vi.fn(),
    ...overrides,
  }
}

function mountWithCtx(component: any, ctx: any) {
  return mount(component, {
    global: { provide: { [PLUGIN_CTX_KEY as any]: ctx } },
  })
}

beforeEach(() => {
  installFetch()
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('Events.vue', () => {
  it('渲染事件行：时间/来源/类型/内容', async () => {
    const wrapper = mountWithCtx(EventsView, fakeCtx())
    await flushPromises()

    const rows = wrapper.findAll('tbody tr')
    expect(rows.length).toBe(2)
    const text = wrapper.text()
    expect(text).toContain('示例服务已启动')
    expect(text).toContain('demo-web')
    expect(text).toContain('启动')
    expect(text).toContain('API 进程异常退出')
    expect(text).toContain('worker')
    expect(text).toContain('错误')
    expect(eventsCalls[0]).toContain('/api/events?limit=80')
  })

  it('筛选条件变成 /api/events 查询参数', async () => {
    const wrapper = mountWithCtx(EventsView, fakeCtx())
    await flushPromises()

    await wrapper.find('select[aria-label="按服务筛选"]').setValue('demo-web')
    await flushPromises()
    expect(eventsCalls.at(-1)).toContain('service_id=demo-web')

    await wrapper.find('select[aria-label="按来源筛选"]').setValue('watchdog')
    await flushPromises()
    expect(eventsCalls.at(-1)).toContain('source=watchdog')

    await wrapper.find('select[aria-label="按类型筛选"]').setValue('error')
    await flushPromises()
    expect(eventsCalls.at(-1)).toContain('kind=error')

    await wrapper.find('select[aria-label="按级别筛选"]').setValue('error')
    await flushPromises()
    expect(eventsCalls.at(-1)).toContain('level=error')

    const keyword = wrapper.find('input[aria-label="按关键词筛选"]')
    await keyword.setValue('异常')
    await keyword.trigger('keyup.enter')
    await flushPromises()
    expect(decodeURIComponent(eventsCalls.at(-1) ?? '')).toContain('q=异常')
  })

  it('默认不轮询；点击刷新才重新请求', async () => {
    const setIntervalSpy = vi.spyOn(window, 'setInterval')
    const wrapper = mountWithCtx(EventsView, fakeCtx())
    await flushPromises()

    expect(setIntervalSpy.mock.calls.length).toBe(0)
    const before = eventsCalls.length
    await wrapper.find('[data-testid="events-refresh"]').trigger('click')
    await flushPromises()
    expect(eventsCalls.length).toBe(before + 1)
  })

  it('auto_refresh=true 时按 refresh_interval_s 启动定时刷新', async () => {
    installFetch({ ...DEFAULT_SETTINGS_VALUES, auto_refresh: true, refresh_interval_s: 5 })
    const setIntervalSpy = vi.spyOn(window, 'setInterval')
    const wrapper = mountWithCtx(EventsView, fakeCtx())
    await flushPromises()

    expect(setIntervalSpy).toHaveBeenCalledTimes(1)
    const [handler, delay] = setIntervalSpy.mock.calls[0] as [() => void, number]
    expect(delay).toBe(5000)
    const before = eventsCalls.length
    handler()
    await flushPromises()
    expect(eventsCalls.length).toBe(before + 1)
    wrapper.unmount()
  })

  it('清空事件缓冲需确认，确认后 POST 并刷新列表', async () => {
    const ctx = fakeCtx()
    const wrapper = mountWithCtx(EventsView, ctx)
    await flushPromises()

    const before = eventsCalls.length
    await wrapper.find('[data-testid="events-clear"]').trigger('click')
    await flushPromises()

    expect(ctx.ui.confirm).toHaveBeenCalledTimes(1)
    const calls = fetchMock.mock.calls as Array<[RequestInfo | URL, RequestInit | undefined]>
    const clearCall = calls.find(([url]) => String(url).startsWith('/api/ext/apphub-events/clear'))
    expect(clearCall).toBeTruthy()
    expect(clearCall?.[1]?.method).toBe('POST')
    expect(eventsCalls.length).toBe(before + 1)
  })

  it('取消确认时不调用清空接口', async () => {
    const ctx = fakeCtx({ ui: { toast: vi.fn(), confirm: vi.fn(async () => false) } })
    const wrapper = mountWithCtx(EventsView, ctx)
    await flushPromises()

    await wrapper.find('[data-testid="events-clear"]').trigger('click')
    await flushPromises()
    const calls = fetchMock.mock.calls as Array<[RequestInfo | URL, RequestInit | undefined]>
    expect(calls.some(([url]) => String(url).startsWith('/api/ext/apphub-events/clear'))).toBe(false)
  })
})

describe('Settings.vue', () => {
  function settingsCtx(values: Record<string, unknown>, fingerprint = 'fp-1') {
    return fakeCtx({
      settings: {
        get: vi.fn(async () => ({
          pluginId: 'apphub-events',
          fingerprint,
          values,
          secrets: {},
        })),
        save: vi.fn(async (patch: Record<string, unknown>, fp?: string) => ({
          pluginId: 'apphub-events',
          fingerprint: fp ? `${fp}-next` : 'fp-next',
          values: patch,
          secrets: {},
        })),
        onChange: vi.fn(() => () => undefined),
      },
    })
  }

  it('从 ctx.settings.get 回填表单并说明不影响壳诊断日志', async () => {
    const ctx = settingsCtx(
      {
        max_events: 420,
        persist: true,
        retention_days: 14,
        auto_refresh: true,
        refresh_interval_s: 8,
      },
      'fp-1',
    )
    const wrapper = mountWithCtx(SettingsView, ctx)
    await flushPromises()

    expect(ctx.settings.get).toHaveBeenCalledTimes(1)
    expect((wrapper.find('[data-testid="setting-max-events"]').element as HTMLInputElement).value).toBe('420')
    expect((wrapper.find('[data-testid="setting-retention-days"]').element as HTMLInputElement).value).toBe('14')
    expect((wrapper.find('[data-testid="setting-refresh-interval"]').element as HTMLInputElement).value).toBe('8')
    expect((wrapper.find('[data-testid="setting-persist"]').element as HTMLInputElement).checked).toBe(true)
    expect((wrapper.find('[data-testid="setting-auto-refresh"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="events-settings-scope"]').text()).toContain('不影响壳诊断日志')
  })

  it('保存时提交完整 patch 与 fingerprint', async () => {
    const ctx = settingsCtx(
      {
        max_events: 420,
        persist: true,
        retention_days: 14,
        auto_refresh: true,
        refresh_interval_s: 8,
      },
      'fp-1',
    )
    const wrapper = mountWithCtx(SettingsView, ctx)
    await flushPromises()

    await wrapper.find('[data-testid="setting-max-events"]').setValue('500')
    await wrapper.find('[data-testid="setting-persist"]').setValue(false)
    await wrapper.find('[data-testid="events-settings-save"]').trigger('click')
    await flushPromises()

    expect(ctx.settings.save).toHaveBeenCalledWith(
      {
        max_events: 500,
        persist: false,
        retention_days: 14,
        auto_refresh: true,
        refresh_interval_s: 8,
      },
      'fp-1',
    )
  })

  it('恢复默认把默认值写回后端', async () => {
    const ctx = settingsCtx(
      {
        max_events: 420,
        persist: true,
        retention_days: 14,
        auto_refresh: true,
        refresh_interval_s: 8,
      },
      'fp-1',
    )
    const wrapper = mountWithCtx(SettingsView, ctx)
    await flushPromises()

    await wrapper.find('[data-testid="events-settings-reset"]').trigger('click')
    await flushPromises()
    expect(ctx.settings.save).toHaveBeenCalledWith({ ...DEFAULT_SETTINGS_VALUES }, 'fp-1')
  })

  it('清空事件缓冲二次确认后 POST 插件扩展接口', async () => {
    const ctx = settingsCtx({ ...DEFAULT_SETTINGS_VALUES }, 'fp-1')
    const wrapper = mountWithCtx(SettingsView, ctx)
    await flushPromises()

    await wrapper.find('[data-testid="events-settings-clear"]').trigger('click')
    await flushPromises()
    expect(ctx.ui.confirm).toHaveBeenCalledTimes(1)
    const calls = fetchMock.mock.calls as Array<[RequestInfo | URL, RequestInit | undefined]>
    const clearCall = calls.find(([url]) => String(url).startsWith('/api/ext/apphub-events/clear'))
    expect(clearCall).toBeTruthy()
    expect(clearCall?.[1]?.method).toBe('POST')
  })
})
