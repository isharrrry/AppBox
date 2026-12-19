import { mount, flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ElDrawer, ElSwitch } from 'element-plus'
import LogDrawer from '../web-src/LogDrawer.vue'
import Ports from '../web-src/Ports.vue'
import Services from '../web-src/Services.vue'
import { currentEventFilter, resetConsoleState, state } from '../web-src/store/console'

/**
 * 从旧 `web/tests/render.spec.ts` 拆出的服务屏渲染冒烟：
 * 服务屏、端口屏、日志抽屉。壳挂载骨架与事件/资源屏留在壳或各自插件。
 */

const SERVICES = [
  {
    id: 'demo-web',
    label: '示例服务',
    group: '示例分组',
    note: 'Core 规则层 + Blazor 四屏',
    mode: 'server',
    mode_label: '浏览器宿主（Demo.Server）',
    default_mode: 'server',
    modes: [
      { key: 'server', label: '浏览器宿主（Demo.Server）', cwd: 'examples/demo', cmd: 'dotnet run', ports: [5085], url: 'http://127.0.0.1:5085', ports_fixed: true },
      { key: 'desktop', label: '现场离线客户端', cwd: 'examples/demo', cmd: 'dotnet run', ports: [], url: '', ports_fixed: false },
    ],
    status: 'running',
    pid: 4242,
    started_at: 1_800_000_000,
    stopped_at: null,
    exit_code: null,
    last_error: '上次启动超时：150s 内未就绪',
    starts: 3,
    failures: 1,
    watchdog: true,
    watch_suppressed: false,
    interval_s: 5,
    startup_timeout_s: 150,
    last_watch_at: 1_800_000_100,
    last_watch_reason: 'manual',
    listen: [{ port: 5085, pid: 4242, process_name: 'dotnet', address: '127.0.0.1', ours: true }],
    ready: true,
  },
  {
    id: 'worker-api',
    label: '示例后端',
    group: '任务分组',
    note: 'FastAPI + 调度循环',
    mode: 'api',
    mode_label: '调度进程（8090）',
    default_mode: 'api',
    modes: [{ key: 'api', label: '调度进程（8090）', cwd: '实现/y', cmd: 'python -m x', ports: [8090], url: 'http://127.0.0.1:8090', ports_fixed: true }],
    status: 'failed',
    pid: null,
    started_at: null,
    stopped_at: 1_800_000_200,
    exit_code: 1,
    last_error: '',
    starts: 1,
    failures: 2,
    // 用户点了停止、但没关值守开关：watchdog 仍为 true，watch_suppressed 把它压住。
    watchdog: true,
    watch_suppressed: true,
    interval_s: 5,
    startup_timeout_s: 60,
    last_watch_at: null,
    last_watch_reason: '',
    listen: [{ port: 8090, pid: 777, process_name: 'python', address: '127.0.0.1', ours: false }],
    ready: false,
  },
]

const PORTS = [
  { port: 5085, pid: 4242, process_name: 'dotnet', address: '127.0.0.1', owner: '示例服务', declared: true, source: 'service' },
  { port: 65500, pid: 9, process_name: 'chrome', address: '0.0.0.0', owner: '', declared: false, source: 'other' },
]

const EVENTS = [{ at: 1_800_000_300, service_id: 'demo-web', kind: 'start', text: '浏览器宿主 已拉起（PID 4242，manual）' }]

function envelope(data: unknown, code = 0, message = 'ok') {
  return { status: 200, json: async () => ({ code, message, data, trace_id: 't' }) } as unknown as Response
}

function defaultRouteFetch(url: string) {
  const path = String(url)
  if (path.startsWith('/api/services/')) {
    return envelope({ service_id: 'demo-web', path: 'logs/demo-web-server.log', text: 'line1\nline2' })
  }
  if (path.startsWith('/api/services')) {
    return envelope({ repo_root: 'D:/repo/demo-app', tick_interval_s: 3, warnings: ['api-server: 端口 8008 与清单不符'], services: SERVICES, ports: PORTS })
  }
  if (path.startsWith('/api/events')) return envelope({ events: EVENTS })
  if (path.startsWith('/api/ports')) return envelope({ ports: PORTS })
  if (path.startsWith('/api/admin/services')) return envelope({ services: [], baseline: [], local: [], deleted: [] })
  return envelope({})
}

beforeEach(() => {
  resetConsoleState()
  vi.stubGlobal('fetch', vi.fn(async (url: string) => defaultRouteFetch(url)))
})

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.className = ''
})

describe('服务屏渲染冒烟', () => {
  it('服务屏渲染出分组、状态、端口徽标与错误行', async () => {
    const wrapper = mount(Services, { global: { plugins: [ElSwitch, ElDrawer] } })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('示例分组')
    expect(text).toContain('示例服务')
    expect(text).toContain('运行中')
    // 值守三态要真的渲染出来：开着且未被压住是「值守中」，
    // 开着但被手动停止压住是「值守已暂停（手动停止）」。
    expect(text).toContain('值守中')
    expect(text).toContain('值守已暂停（手动停止）')
    // 端口徽标：自己的与「被别人占」的都要出现
    expect(text).toContain('5085')
    expect(text).toContain('8090 被占')
    // 行内淡红错误
    expect(text).toContain('上次启动超时')
    expect(state.services).toHaveLength(2)

    wrapper.unmount()
  })

  it('端口屏列出清单内外两种来源', async () => {
    const wrapper = mount(Ports, { global: { plugins: [ElSwitch] } })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('65500')
    expect(text).toContain('清单外')
    expect(text).toContain('示例服务')

    wrapper.unmount()
  })
})

describe('日志抽屉', () => {
  it('读该条目日志与事件，但不改事件页的筛选与事件表', async () => {
    const wrapper = mount(LogDrawer, {
      props: { modelValue: true, serviceId: 'worker-api' },
      global: { plugins: [ElDrawer] },
    })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('logs/demo-web-server.log')
    expect(text).toContain('已拉起（PID 4242')

    // 关键：抽屉写自己的缓冲，事件页的筛选与事件表一格没动
    expect(currentEventFilter()).toBe('')
    expect(state.events).toEqual([])

    wrapper.unmount()
  })

  it('事件接口回 6025 时折成空事件并提示「事件日志插件未启用」，不影响日志显示', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        const path = String(url)
        if (path.startsWith('/api/events')) {
          return envelope(null, 6025, '事件日志插件未安装或未启用')
        }
        return defaultRouteFetch(url)
      }),
    )
    const wrapper = mount(LogDrawer, {
      props: { modelValue: true, serviceId: 'worker-api' },
      global: { plugins: [ElDrawer] },
    })
    await flushPromises()

    const text = wrapper.text()
    // 日志照常显示
    expect(text).toContain('logs/demo-web-server.log')
    expect(text).toContain('line1')
    // 事件区域给提示而不是报错
    expect(text).toContain('事件日志插件未启用')

    wrapper.unmount()
  })
})
