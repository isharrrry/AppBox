import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { configurePluginHost, createPluginContext } from '@/plugin-sdk/ctx'
import { __pluginSdkInternal } from '@/plugin-sdk/ctx'
import { notifyPluginsChanged, shellState } from '@/store/shell'

/**
 * Web `ctx` 与壳刷新机制（附录 A：`http.spec.ts` 补充 `ctx.api` 同源限制与写后防抖测试）。
 */

function okBody(data: unknown) {
  return { status: 200, json: async () => ({ code: 0, message: 'ok', data, trace_id: 't' }) }
}

describe('插件 ctx.api：同源限制与写后通知', () => {
  const hooks = {
    notifyPluginsChanged: vi.fn(),
    registerSearchProvider: vi.fn(() => () => undefined),
    applyBrand: vi.fn(),
    resetBrand: vi.fn(),
    getThemeMode: vi.fn(() => 'auto' as const),
    setThemeMode: vi.fn(),
  }
  let fetchMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    vi.clearAllMocks()
    for (const value of Object.values(hooks)) {
      if (typeof value === 'function' && 'mockClear' in value) value.mockClear()
    }
    configurePluginHost(hooks)
    fetchMock = vi.fn(async () => okBody({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('只允许同源 /api/ 路径：外站 URL 与非 /api 路径直接拒绝且不发请求', async () => {
    const ctx = createPluginContext('demo')
    await expect(ctx.api.request('https://evil.example/api/x')).rejects.toThrow('/api/')
    await expect(ctx.api.request('//evil.example/api/x')).rejects.toThrow('/api/')
    await expect(ctx.api.request('/plugin-assets/x.mjs')).rejects.toThrow('/api/')
    await expect(ctx.api.request('api/services')).rejects.toThrow('/api/')
    expect(fetchMock).not.toHaveBeenCalled()
    ctx.dispose()
  })

  it('GET 成功不触发插件快照刷新；POST 成功触发一次 notifyPluginsChanged', async () => {
    const ctx = createPluginContext('demo')
    await ctx.api.request('/api/notes')
    expect(hooks.notifyPluginsChanged).not.toHaveBeenCalled()

    await ctx.api.request('/api/notes', { method: 'POST', body: { title: 'x' } })
    expect(hooks.notifyPluginsChanged).toHaveBeenCalledTimes(1)
    const [, init] = fetchMock.mock.calls[1] as [string, RequestInit]
    expect(init.method).toBe('POST')
    expect(init.body).toBe(JSON.stringify({ title: 'x' }))
    ctx.dispose()
  })

  it('api.capability 走 POST /api/capabilities/invoke 并透传 fqn/args/confirm', async () => {
    const ctx = createPluginContext('demo')
    await ctx.api.capability('apphub:demo:svc.restart', { service_id: 's1' }, true)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(String(url)).toBe('/api/capabilities/invoke')
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toEqual({
      fqn: 'apphub:demo:svc.restart',
      args: { service_id: 's1' },
      confirm: true,
    })
    expect(hooks.notifyPluginsChanged).toHaveBeenCalledTimes(1)
    ctx.dispose()
  })

  it('events.on 退订后清空 Set，不累积空集合；emit 只投递给当前订阅者', async () => {
    __pluginSdkInternal.resetAll()
    const ctx = createPluginContext('demo')
    const handler = vi.fn()
    const off = ctx.events.on('demo:changed', handler)
    expect(__pluginSdkInternal.busListenerCount()).toBe(1)
    ctx.events.emit('demo:changed', { n: 1 })
    expect(handler).toHaveBeenCalledWith({ n: 1 })
    off()
    expect(__pluginSdkInternal.busListenerCount()).toBe(0)
    // 反复订阅/退订不会在 busListeners 里留下空 Set
    for (let i = 0; i < 10; i += 1) {
      const stop = ctx.events.on('demo:changed', handler)
      expect(__pluginSdkInternal.busListenerCount()).toBe(1)
      stop()
    }
    expect(__pluginSdkInternal.busListenerCount()).toBe(0)
    ctx.events.emit('demo:changed', { n: 2 })
    expect(handler).toHaveBeenCalledTimes(1)
    ctx.dispose()
    expect(__pluginSdkInternal.busListenerCount()).toBe(0)
  })

  it('storage 使用 as.apphub.p.<pluginId>.<key> 命名空间，防插件间覆盖', () => {
    window.localStorage.clear()
    const a = createPluginContext('plugin-a')
    const b = createPluginContext('plugin-b')
    a.storage.set('poll', '5')
    b.storage.set('poll', '9')
    expect(window.localStorage.getItem('as.apphub.p.plugin-a.poll')).toBe('5')
    expect(window.localStorage.getItem('as.apphub.p.plugin-b.poll')).toBe('9')
    expect(a.storage.get('poll')).toBe('5')
    a.storage.remove('poll')
    expect(a.storage.get('poll')).toBeNull()
    a.dispose()
    b.dispose()
  })
})

describe('壳 notifyPluginsChanged 300ms 防抖', () => {
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('连续多次写成功只合并成一次 /api/plugins 重拉', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn(async () =>
      okBody({
        revision: 1,
        root_claimed: false,
        profile: 'bare',
        safe_mode: false,
        route_overrides: {},
        preferred_providers: {},
        diagnostics: [],
        plugins: [],
      }),
    )
    vi.stubGlobal('fetch', fetchMock)
    // 不计测试准备阶段可能残留的请求
    fetchMock.mockClear()
    notifyPluginsChanged()
    notifyPluginsChanged()
    notifyPluginsChanged()
    await vi.advanceTimersByTimeAsync(299)
    expect(fetchMock).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(2)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String((fetchMock.mock.calls[0] as unknown[])[0])).toBe('/api/plugins')
    expect(shellState.revision).toBe(1)
  })
})
