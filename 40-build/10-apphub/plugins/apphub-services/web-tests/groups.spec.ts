import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElDrawer, ElMessage, ElSwitch } from 'element-plus'
import type { Catalog, GroupActionResult, Service } from '../web-src/api/services'
import { groupAction, listServices } from '../web-src/api/services'
import Services from '../web-src/Services.vue'
import { resetConsoleState, state } from '../web-src/store/console'

/**
 * 分组卡片上的整组起停。
 *
 * 这里替身的是 `../web-src/api/services`（与 resource.spec 同一套写法）：分组批量要么真起四个
 * `dotnet run`，要么起不了；能在此处钉住的是「按钮发什么请求」「三种结果怎么提示」
 * 「在途时按钮不许再点」——这三处正是模板绑定与提示分支写错才会坏的地方。
 */

vi.mock('../web-src/api/services', () => ({
  CODE_NOT_RUNNING: 6004,
  CODE_ALREADY_RUNNING: 6003,
  CODE_PORT_IN_USE: 6006,
  getHealth: vi.fn(),
  getLog: vi.fn(),
  getService: vi.fn(),
  groupAction: vi.fn(),
  listEvents: vi.fn(),
  listPorts: vi.fn(),
  listServices: vi.fn(),
  restartService: vi.fn(),
  runTick: vi.fn(),
  setMode: vi.fn(),
  setWatchdog: vi.fn(),
  startService: vi.fn(),
  stopService: vi.fn(),
}))

/** 造一个字段齐全的条目：契约字段一个不少，缺字段的用例会掩盖「后端加了字段前端没接」。 */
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

/** 两组：第一组「一条没跑 + 一条在跑」，第二组两条都在跑——用于区分按钮的可用性。 */
function makeServices(): Service[] {
  return [
    makeService({ id: 'demo-web', label: '示例服务', group: '示例分组', status: 'stopped' }),
    makeService({ id: 'demo-console', label: '示例演示', group: '示例分组', status: 'running', pid: 4242 }),
    makeService({ id: 'api-server', label: '示例后端', group: '任务分组', status: 'running', pid: 8080 }),
    makeService({ id: 'worker-web', label: '示例前端', group: '任务分组', status: 'running', pid: 9000 }),
  ]
}

function makeResult(patch: Partial<GroupActionResult> = {}): GroupActionResult {
  return {
    group: '示例分组',
    action: 'start',
    total: 2,
    ok: ['demo-console'],
    skipped: [{ service_id: 'demo-web', reason: '示例服务 正在运行（PID 1234）' }],
    failed: [],
    ...patch,
  }
}

function mountScreen() {
  // el-switch / el-drawer 在主工程由 main.ts 全局注册，测试里要显式挂上。
  return mount(Services, { global: { plugins: [ElSwitch, ElDrawer] } })
}

function groupCards(wrapper: ReturnType<typeof mountScreen>) {
  return wrapper.findAll('.card').map((card) => card.findAll('.svc-group-actions button'))
}

beforeEach(() => {
  vi.clearAllMocks()
  resetConsoleState()
  const items = makeServices()
  state.loading = false
  state.services = items
  const catalog: Catalog = { repo_root: 'D:/repo/demo-app', tick_interval_s: 3, warnings: [], services: items, ports: [] }
  vi.mocked(listServices).mockResolvedValue(catalog)
  // 提示框会往 body 插节点，jsdom 里没意义；桩掉以免干扰断言。
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
})

describe('服务屏：整组起停', () => {
  it('整组启动只发一次分组请求：动作在路径里、组名在参数里，回包后刷新清单', async () => {
    vi.mocked(groupAction).mockResolvedValue(makeResult())
    const wrapper = mountScreen()
    await flushPromises()

    const [start] = groupCards(wrapper)[0]
    expect(start.text()).toContain('全部启动')
    await start.trigger('click')
    await flushPromises()

    expect(groupAction).toHaveBeenCalledTimes(1)
    // 分组名是中文，不能拼进路径；动作只能落在第二个参数
    expect(groupAction).toHaveBeenCalledWith('示例分组', 'start')
    // 批量接口不回条目状态，界面必须自己再读一次清单，否则按钮可用性停在点之前
    expect(listServices).toHaveBeenCalledTimes(1)

    wrapper.unmount()
  })

  it('skipped 不算失败：提示是 success，并且把「跳过」单独说出来', async () => {
    vi.mocked(groupAction).mockResolvedValue(makeResult())
    const wrapper = mountScreen()
    await flushPromises()

    await groupCards(wrapper)[0][0].trigger('click')
    await flushPromises()

    expect(ElMessage.success).toHaveBeenCalledTimes(1)
    const shown = String(vi.mocked(ElMessage.success).mock.calls[0][0])
    expect(shown).toBe('分组「示例分组」已全部启动（成功 1、跳过 1）')
    // 「本来就满足」不能走告警或错误通道，否则一键停止会永远报一片红
    expect(ElMessage.warning).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('failed 时提示里带条目名与后端原因，不是一句「部分失败」', async () => {
    vi.mocked(groupAction).mockResolvedValue(
      makeResult({
        group: '任务分组',
        action: 'stop',
        ok: ['worker-web'],
        skipped: [],
        failed: [{ service_id: 'api-server', code: 6005, message: '停止超时（进程仍在）' }],
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const [, stop] = groupCards(wrapper)[1]
    await stop.trigger('click')
    await flushPromises()

    expect(groupAction).toHaveBeenCalledWith('任务分组', 'stop')
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()
    const shown = String(vi.mocked(ElMessage.warning).mock.calls[0][0])
    // 服务名要用条目名（labelOf），不要甩 api-server 给用户
    expect(shown).toContain('示例后端')
    expect(shown).toContain('停止超时（进程仍在）')
    expect(shown).toContain('失败 1')

    wrapper.unmount()
  })

  it('该组执行中：两个按钮都禁用并显示进行中，结算后恢复', async () => {
    let settle!: (value: GroupActionResult) => void
    vi.mocked(groupAction).mockReturnValue(
      new Promise<GroupActionResult>((resolve) => {
        settle = resolve
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const [start, stop] = groupCards(wrapper)[0]
    await start.trigger('click')
    await flushPromises()

    expect(start.attributes('disabled')).toBeDefined()
    expect(stop.attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('.card')[0].text()).toContain('执行中…')
    // 在途期间再点一次不能再发请求
    await start.trigger('click')
    await flushPromises()
    expect(groupAction).toHaveBeenCalledTimes(1)

    settle(makeResult())
    await flushPromises()

    expect(start.attributes('disabled')).toBeUndefined()
    expect(stop.attributes('disabled')).toBeUndefined()
    expect(wrapper.findAll('.card')[0].text()).not.toContain('执行中…')

    wrapper.unmount()
  })

  it('按钮可用性跟着组内状态走：全在跑的组只能停，有未运行的组才能起', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    const [demoStart, demoStop] = groupCards(wrapper)[0]
    const [trainingStart, trainingStop] = groupCards(wrapper)[1]

    // 示例分组：demo-web 停着、demo-console 在跑 → 起停都可用
    expect(demoStart.attributes('disabled')).toBeUndefined()
    expect(demoStop.attributes('disabled')).toBeUndefined()
    // 任务分组：两条都在跑 → 没有可起的，只有该停的
    expect(trainingStart.attributes('disabled')).toBeDefined()
    expect(trainingStop.attributes('disabled')).toBeUndefined()

    wrapper.unmount()
  })
})
