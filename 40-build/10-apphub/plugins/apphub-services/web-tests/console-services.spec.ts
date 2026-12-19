import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { Catalog, PortRow, Service, ServiceEvent } from '../web-src/api/services'
import {
  applyService,
  applyUiPollFromSettings,
  backendDown,
  currentEventFilter,
  fetchServiceEvents,
  isPending,
  labelOf,
  mergeEvents,
  mergeServices,
  pollIntervalMs,
  refreshCatalog,
  refreshEvents,
  resetConsoleState,
  setPollIntervalSeconds,
  state,
} from '../web-src/store/console'

/**
 * 从旧壳 `web/tests/console.spec.ts` 拆出的服务部分（11 条）：
 * 列表合并、拉取清单、行内瞬态、事件缓冲归属。品牌广播 2 条留在壳测试。
 * 另补 2 条界面轮询设置（`ui_poll_s` 应用与旧键兜底）。
 */

function makeService(patch: Partial<Service> = {}): Service {
  return {
    id: 'demo-web',
    label: '示例服务',
    group: '示例分组',
    note: '备注',
    mode: 'server',
    mode_label: '浏览器宿主',
    default_mode: 'server',
    modes: [],
    status: 'stopped',
    pid: null,
    started_at: null,
    stopped_at: null,
    exit_code: null,
    last_error: '',
    starts: 0,
    failures: 0,
    watchdog: false,
    watch_suppressed: false,
    interval_s: 5,
    startup_timeout_s: 150,
    last_watch_at: null,
    last_watch_reason: '',
    listen: [],
    ready: false,
    ...patch,
  }
}

function makePort(patch: Partial<PortRow> = {}): PortRow {
  return {
    port: 5085,
    pid: 100,
    process_name: 'dotnet',
    address: '127.0.0.1',
    owner: '示例服务',
    declared: true,
    source: 'service',
    multi: false,
    mode_label: '',
    ...patch,
  }
}

function makeCatalog(patch: Partial<Catalog> = {}): Catalog {
  return {
    repo_root: 'D:/repo/demo-app',
    tick_interval_s: 3,
    warnings: [],
    services: [makeService()],
    ports: [makePort()],
    ...patch,
  }
}

/** 后端一律回统一信封：code/message/data/trace_id。 */
function respond(data: unknown, code = 0, message = 'ok') {
  const body = { code, message, data, trace_id: 'test-trace' }
  return { status: 200, json: async () => body } as unknown as Response
}

function stubCatalog(catalog: Catalog) {
  vi.stubGlobal('fetch', vi.fn(async () => respond(catalog)))
}

beforeEach(() => {
  resetConsoleState()
  try {
    localStorage.clear()
  } catch {
    // jsdom 下 localStorage 可用；被禁时忽略
  }
})

describe('store/console：列表合并', () => {
  it('同 id 复用行对象，顺序跟服务端走，消失的条目被剔除', () => {
    const first = [makeService({ id: 'a' }), makeService({ id: 'b' })]
    const merged = mergeServices(first, [makeService({ id: 'b', status: 'running' }), makeService({ id: 'c' })])

    expect(merged.map((item) => item.id)).toEqual(['b', 'c'])
    // 引用复用：轮询不能把行重建一遍，否则行内下拉与焦点会被打断
    expect(merged[0]).toBe(first[1])
    expect(merged[0].status).toBe('running')
  })

  it('新条目按服务端顺序追加，不插到最前', () => {
    const merged = mergeServices([], [makeService({ id: 'x' }), makeService({ id: 'y' })])
    expect(merged.map((item) => item.id)).toEqual(['x', 'y'])
  })

  it('事件按 (时刻,条目,类型,内容) 去重后倒序并截断', () => {
    const repeat: ServiceEvent = { at: 100, service_id: 'a', kind: 'start', text: '已拉起' }
    const newer: ServiceEvent = { at: 200, service_id: 'a', kind: 'ready', text: '已就绪' }
    const middle: ServiceEvent = { at: 150, service_id: 'b', kind: 'stop', text: '已停止' }

    const merged = mergeEvents([repeat], [repeat, newer, middle], 10)
    expect(merged.map((item) => item.at)).toEqual([200, 150, 100])
    // 截断只留最新两条
    expect(mergeEvents([repeat], [repeat, newer, middle], 2).map((item) => item.at)).toEqual([200, 150])
  })
})

describe('store/console：拉取后端清单', () => {
  it('把清单落到状态里，并清掉首屏 loading', async () => {
    stubCatalog(makeCatalog({ warnings: ['api-server: 端口 8008 与清单不符'] }))
    await refreshCatalog()

    expect(state.services.map((item) => item.id)).toEqual(['demo-web'])
    expect(state.ports.map((item) => item.port)).toEqual([5085])
    expect(state.repoRoot).toBe('D:/repo/demo-app')
    expect(state.tickIntervalS).toBe(3)
    expect(state.warnings).toHaveLength(1)
    expect(state.loading).toBe(false)
    expect(state.lastError).toBe('')
    expect(backendDown.value).toBe(false)
  })

  it('第二轮刷新复用行对象并更新字段（2 秒轮询不能重建整表）', async () => {
    stubCatalog(makeCatalog())
    await refreshCatalog()
    const rowRef = state.services[0]

    stubCatalog(makeCatalog({ services: [makeService({ status: 'running', pid: 4242, starts: 1 })] }))
    await refreshCatalog()

    expect(state.services).toHaveLength(1)
    expect(state.services[0]).toBe(rowRef)
    expect(state.services[0].status).toBe('running')
    expect(state.services[0].pid).toBe(4242)
  })

  it('业务错误只记 lastError，不把整表清空', async () => {
    stubCatalog(makeCatalog())
    await refreshCatalog()

    vi.stubGlobal('fetch', vi.fn(async () => respond(null, 6007, '清单有误')))
    await refreshCatalog()

    expect(state.lastError).toContain('清单有误')
    expect(state.services).toHaveLength(1)
  })

  it('后端不可达：横幅状态亮起，界面仍保留上一轮数据', async () => {
    stubCatalog(makeCatalog())
    await refreshCatalog()

    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new Error('connect refused')
    }))
    await refreshCatalog()

    expect(backendDown.value).toBe(true)
    expect(state.lastError).toContain('后端未连接')
    expect(state.services).toHaveLength(1)
  })
})

describe('store/console：行内瞬态', () => {
  it('动作回包直接写回列表，pending 与名称查询同步', () => {
    state.services = [makeService({ id: 'worker-web', label: '示例前端' })]

    applyService(makeService({ id: 'worker-web', label: '示例前端', status: 'starting', pid: 999 }))

    expect(state.services).toHaveLength(1)
    expect(state.services[0].status).toBe('starting')
    expect(isPending('worker-web')).toBe(false)
    expect(labelOf('worker-web')).toBe('示例前端')
    expect(labelOf('')).toBe('（全局）')
    expect(labelOf('unknown-id')).toBe('unknown-id')
  })
})

/* 曾经的 bug：eventFilter 是模块级单例，日志抽屉打开某条目时也调 refreshEvents(该条目)，
   于是事件页的筛选项被改成抽屉里的条目、state.events 被截成该条目 50 条—— */
describe('store/console：事件缓冲的归属', () => {
  const ev = (service_id: string, at: number, text: string): ServiceEvent => ({
    at,
    service_id,
    kind: 'start',
    text,
  })

  it('抽屉拉单个条目的事件：返回结果，但不改事件页的筛选与列表', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => respond({ events: [ev('demo-web', 200, 'demo-web 已拉起')] })))
    await refreshEvents('demo-web')
    expect(currentEventFilter()).toBe('demo-web')
    const pageRows = state.events
    expect(pageRows).toHaveLength(1)

    // 抽屉打开另一个条目
    vi.stubGlobal('fetch', vi.fn(async () => respond({ events: [ev('worker-api', 300, 'worker-api 已就绪')] })))
    const drawerRows = await fetchServiceEvents('worker-api', 50)

    expect(drawerRows.map((item) => item.text)).toEqual(['worker-api 已就绪'])
    // 事件页的筛选没被抽屉改掉（下拉仍停在 demo-web）
    expect(currentEventFilter()).toBe('demo-web')
    // 事件页的列表连引用都没被换，更没被截成抽屉那一张
    expect(state.events).toBe(pageRows)
    expect(state.events.every((item) => item.service_id === 'demo-web')).toBe(true)
  })

  it('同一筛选继续合并去重，换筛选整体替换（旧筛选的行不能留在表里）', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => respond({ events: [ev('', 100, 'A')] })))
    await refreshEvents('')

    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        respond({
          events: [ev('', 100, 'A'), ev('', 200, 'B')],
        }),
      ),
    )
    await refreshEvents('')
    expect(state.events.map((item) => item.text)).toEqual(['B', 'A'])

    vi.stubGlobal('fetch', vi.fn(async () => respond({ events: [ev('demo-web', 50, 'C')] })))
    await refreshEvents('demo-web')
    expect(state.events.map((item) => item.text)).toEqual(['C'])
    expect(currentEventFilter()).toBe('demo-web')
  })

  it('抽屉请求失败原样抛出（由抽屉 toast），不写进事件页的 lastError', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('connect refused')
      }),
    )

    await expect(fetchServiceEvents('demo-web', 50)).rejects.toThrow()
    expect(state.lastError).toBe('')
    expect(state.events).toEqual([])
  })
})

describe('store/console：界面轮询间隔（ui_poll_s）', () => {
  it('applyUiPollFromSettings 夹紧 1~30 秒并立即改变 pollIntervalMs', () => {
    expect(pollIntervalMs()).toBe(2000)
    expect(applyUiPollFromSettings(5)).toBe(5)
    expect(pollIntervalMs()).toBe(5000)
    // 越界/垃圾值回落默认 2 秒
    expect(applyUiPollFromSettings(0)).toBe(2)
    expect(applyUiPollFromSettings(999)).toBe(2)
    expect(applyUiPollFromSettings('abc')).toBe(2)
    expect(pollIntervalMs()).toBe(2000)
  })

  it('尚未读到插件设置时，旧 localStorage 键 as.apphub.poll 仍能兜底；setPollIntervalSeconds 生效', () => {
    localStorage.setItem('as.apphub.poll', '7')
    expect(pollIntervalMs()).toBe(7000)

    // 越界的旧值不生效，回落默认 2 秒
    localStorage.setItem('as.apphub.poll', '0')
    expect(pollIntervalMs()).toBe(2000)

    expect(setPollIntervalSeconds(12)).toBe(12)
    expect(pollIntervalMs()).toBe(12000)
    expect(setPollIntervalSeconds(0)).toBe(2)
    expect(pollIntervalMs()).toBe(2000)
  })
})
