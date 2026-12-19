import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElDrawer, ElMessage, ElSwitch } from 'element-plus'
import type { Catalog, FocusResult, Service, ServiceMode } from '../web-src/api/services'
import { focusService, listServices } from '../web-src/api/services'
import Services from '../web-src/Services.vue'
import { resetConsoleState, state } from '../web-src/store/console'

/**
 * 服务屏：动作区的「聚焦」与「打开」。
 *
 * 替身的是 `../web-src/api/services`（与 groups.spec / ports.spec 同一套写法）。这里钉住三件会坏的事：
 * 1. 「聚焦」对没跑起来的条目必须禁用——后端对非 running 直接回 6004，按钮不该给这条路；
 * 2. 回包的 `action` 三态要给出三种不同的提示（在浏览器打开 / 切到前台 / 无处可聚焦），
 *    合成一句「已聚焦」会让用户分不清到底发生了什么；
 * 3. 「打开」只在「有地址 + 正在跑」时出现，它是纯浏览器动作，与「聚焦」不是同一个入口。
 */

vi.mock('../web-src/api/services', () => ({
  CODE_NOT_RUNNING: 6004,
  CODE_ALREADY_RUNNING: 6003,
  CODE_PORT_IN_USE: 6006,
  CODE_PORT_OWNER_MISMATCH: 6011,
  CODE_KILL_SELF: 6012,
  KILL_PORT_TIMEOUT_MS: 20_000,
  LEGEND_MAX_BYTES: 2 * 1024 * 1024,
  addLegend: vi.fn(),
  createService: vi.fn(),
  deleteLegend: vi.fn(),
  deleteService: vi.fn(),
  exportServices: vi.fn(),
  focusService: vi.fn(),
  getHealth: vi.fn(),
  getLog: vi.fn(),
  getService: vi.fn(),
  groupAction: vi.fn(),
  importServices: vi.fn(),
  killPort: vi.fn(),
  listAdminServices: vi.fn(),
  listEvents: vi.fn(),
  listPorts: vi.fn(),
  listServices: vi.fn(),
  restartService: vi.fn(),
  runTick: vi.fn(),
  serviceIconUrl: vi.fn(() => Promise.reject(new Error('没有图标'))),
  setMode: vi.fn(),
  setWatchdog: vi.fn(),
  startService: vi.fn(),
  stopService: vi.fn(),
  updateService: vi.fn(),
}))

const MODE_WEB: ServiceMode = {
  key: 'server',
  label: '浏览器宿主',
  cwd: '实现/30-任务分组/demo-web',
  cmd: 'dotnet run',
  ports: [5085],
  url: 'http://127.0.0.1:5085',
  ports_fixed: true,
}

const MODE_DESKTOP: ServiceMode = {
  key: 'desktop',
  label: '现场离线客户端',
  cwd: '实现/30-任务分组/demo-web',
  cmd: 'dotnet run',
  ports: [],
  url: '',
  ports_fixed: false,
}

/** 造一个字段齐全的条目：契约字段一个不少，缺字段的用例会掩盖「后端加了字段前端没接」。 */
function makeService(patch: Partial<Service> = {}): Service {
  return {
    id: 'demo-web',
    label: '示例服务',
    group: '示例分组',
    note: '备注',
    icon: '',
    legend: [],
    mode: 'server',
    mode_label: '浏览器宿主',
    default_mode: 'server',
    modes: [MODE_WEB, MODE_DESKTOP],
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

function makeFocus(patch: Partial<FocusResult> = {}): FocusResult {
  return {
    service_id: 'demo-web',
    action: 'url',
    ok: true,
    url: 'http://127.0.0.1:5085',
    message: 'http://127.0.0.1:5085',
    ...patch,
  }
}

function mountScreen() {
  // el-switch / el-drawer 在主工程由 main.ts 全局注册，测试里要显式挂上；
  // el-dialog 是 Services.vue 自己 import 的，不需要插件。
  return mount(Services, { global: { plugins: [ElSwitch, ElDrawer] } })
}

function rows(wrapper: ReturnType<typeof mountScreen>) {
  return wrapper.findAll('.svc-row')
}

beforeEach(() => {
  vi.clearAllMocks()
  resetConsoleState()
  state.loading = false
  state.services = [
    // 0：跑着且有地址（两种按钮都在）
    makeService({ id: 'demo-web', label: '示例服务', status: 'running', pid: 4242 }),
    // 1：跑着但没有地址（只有「聚焦」，没有「打开」）
    makeService({
      id: 'demo-web-desktop',
      label: '现场客户端',
      status: 'running',
      pid: 5050,
      mode: 'desktop',
      mode_label: '现场离线客户端',
      default_mode: 'desktop',
      modes: [MODE_DESKTOP],
    }),
    // 2：没起来（聚焦按钮禁用）
    makeService({ id: 'demo-console', label: '示例演示', status: 'stopped' }),
  ]
  const catalog: Catalog = {
    repo_root: 'D:/repo/demo-app',
    tick_interval_s: 3,
    warnings: [],
    services: state.services,
    ports: [],
  }
  vi.mocked(listServices).mockResolvedValue(catalog)
  // 提示框会往 body 插节点，jsdom 里没意义；桩掉以免干扰断言。
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
})

describe('服务屏：聚焦', () => {
  it('未运行的条目上「聚焦」禁用并说明原因，运行中的可用', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    const stopped = rows(wrapper)[2].find('.svc-focus')
    expect(stopped.classes()).toContain('svc-focus')
    expect(stopped.attributes('disabled')).toBeDefined()
    // 浏览器对 disabled 控件的 title 提示并不可靠，所以同一条说明也必须写在 title 上
    expect(stopped.attributes('title')).toContain('起来之后才能聚焦')

    expect(rows(wrapper)[0].find('.svc-focus').attributes('disabled')).toBeUndefined()

    wrapper.unmount()
  })

  it('有地址的条目：前端自己开新窗口，不走后端', async () => {
    // 后端 `os.startfile` 会被浏览器开成「已有窗口的新标签」，用户看不到新窗口，
    // 所以有地址时由前端 `window.open` 带 width/height 强制独立窗口。
    const open = vi.spyOn(window, 'open').mockImplementation(() => ({ opener: null }) as never)
    const wrapper = mountScreen()
    await flushPromises()

    await rows(wrapper)[0].find('.svc-focus').trigger('click')
    await flushPromises()

    expect(focusService).not.toHaveBeenCalled()
    expect(open).toHaveBeenCalledTimes(1)
    expect(String(open.mock.calls[0][0])).toBe('http://127.0.0.1:5085')
    // 带尺寸才会是新窗口；不带就是标签页。
    expect(String(open.mock.calls[0][2])).toContain('width=')
    expect(String(vi.mocked(ElMessage.success).mock.calls[0][0])).toBe('已在新窗口打开')
    expect(ElMessage.warning).not.toHaveBeenCalled()

    wrapper.unmount()
    open.mockRestore()
  })

  it('新窗口被拦截时说实话，不假装打开了', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    const wrapper = mountScreen()
    await flushPromises()

    await rows(wrapper)[0].find('.svc-focus').trigger('click')
    await flushPromises()

    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.warning).mock.calls[0][0])).toContain('拦截')

    wrapper.unmount()
    open.mockRestore()
  })

  it('action=window（无地址的桌面条目）：提示「已切到前台」', async () => {
    vi.mocked(focusService).mockResolvedValue(
      makeFocus({
        service_id: 'demo-web-desktop',
        action: 'window',
        url: undefined,
        pid: 5050,
        message: '已切到前台',
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    await rows(wrapper)[1].find('.svc-focus').trigger('click')
    await flushPromises()

    expect(focusService).toHaveBeenCalledWith('demo-web-desktop')
    expect(String(vi.mocked(ElMessage.success).mock.calls[0][0])).toBe('已切到前台')

    wrapper.unmount()
  })

  it('action=none：不是成功，走 warning 并原样显示后端原因', async () => {
    vi.mocked(focusService).mockResolvedValue(
      makeFocus({
        service_id: 'demo-web-desktop',
        action: 'none',
        ok: false,
        url: undefined,
        message: '该方式既没有地址也没有活进程，无处可聚焦',
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    await rows(wrapper)[1].find('.svc-focus').trigger('click')
    await flushPromises()

    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.warning).mock.calls[0][0])).toContain('无处可聚焦')

    wrapper.unmount()
  })

  it('ok=false 但 action=url（打开失败）：也必须报警而不是报成功', async () => {
    vi.mocked(focusService).mockResolvedValue(
      makeFocus({
        service_id: 'demo-web-desktop',
        action: 'url',
        ok: false,
        message: '打不开 http://127.0.0.1:5085（该平台未实现）',
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    await rows(wrapper)[1].find('.svc-focus').trigger('click')
    await flushPromises()

    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.warning).mock.calls[0][0])).toContain('该平台未实现')

    wrapper.unmount()
  })

  it('聚焦失败（后端拒绝）走错误通道', async () => {
    vi.mocked(focusService).mockRejectedValue(new Error('后端说不行'))
    const wrapper = mountScreen()
    await flushPromises()

    await rows(wrapper)[1].find('.svc-focus').trigger('click')
    await flushPromises()

    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toContain('后端说不行')

    wrapper.unmount()
  })
})

describe('服务屏：打开', () => {
  it('只在「有地址 + running」时出现', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    // 0：running 且 url 非空 → 有「打开」
    expect(rows(wrapper)[0].find('.svc-open').exists()).toBe(true)
    // 1：running 但该方式没有地址 → 没有「打开」
    expect(rows(wrapper)[1].find('.svc-open').exists()).toBe(false)
    // 2：没跑 → 没有「打开」
    expect(rows(wrapper)[2].find('.svc-open').exists()).toBe(false)

    wrapper.unmount()
  })

  it('点击用新窗口打开，带 noopener', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    const wrapper = mountScreen()
    await flushPromises()

    await rows(wrapper)[0].find('.svc-open').trigger('click')

    expect(open).toHaveBeenCalledTimes(1)
    expect(open).toHaveBeenCalledWith('http://127.0.0.1:5085', '_blank', 'noopener')

    wrapper.unmount()
  })
})
