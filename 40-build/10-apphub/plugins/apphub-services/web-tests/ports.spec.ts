import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox, ElSwitch } from 'element-plus'
import { ApiError } from '@apphub/sdk'
import type { Catalog, KillPortResult, PortRow } from '../web-src/api/services'
import { killPort, listServices } from '../web-src/api/services'
import Ports from '../web-src/Ports.vue'
import { resetConsoleState, state } from '../web-src/store/console'

/**
 * 端口屏：紧凑表、端口/地址分列、表头三态排序、结束进程。
 *
 * 替身的是 `../web-src/api/services`（与 groups.spec 同一套写法）：本屏的排序/筛选是纯前端的，
 * 只有「结束」会真去杀进程。这里钉住四件会坏的事：
 * 1. 默认视图必须是端口升序（不是后端给的顺序，也不是字母序）；
 * 2. 表头三态必须是「升 → 降 → 回默认」，且 `aria-sort` 同步；
 * 3. 排序作用在筛选结果之上，两个条件叠加而不是互相覆盖；
 * 4. 结束进程必须先二次确认、确认后才发请求、结束后必须重扫列表。
 */

vi.mock('../web-src/api/services', () => ({
  CODE_NOT_RUNNING: 6004,
  CODE_ALREADY_RUNNING: 6003,
  CODE_PORT_IN_USE: 6006,
  CODE_PORT_OWNER_MISMATCH: 6011,
  CODE_KILL_SELF: 6012,
  KILL_PORT_TIMEOUT_MS: 20_000,
  getHealth: vi.fn(),
  getLog: vi.fn(),
  getService: vi.fn(),
  groupAction: vi.fn(),
  killPort: vi.fn(),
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

/** 造一行端口：契约字段一个不少（缺字段会掩盖「后端改了字段前端没接」）。 */
function makeRow(patch: Partial<PortRow> = {}): PortRow {
  return {
    port: 5085,
    pid: 4242,
    process_name: 'python.exe',
    address: '127.0.0.1',
    owner: '',
    declared: false,
    source: 'other',
    multi: false,
    mode_label: '',
    ...patch,
  }
}

function mountScreen() {
  // el-switch 在主工程由 main.ts 全局注册，测试里要显式挂上。
  return mount(Ports, { global: { plugins: [ElSwitch] } })
}

/** 表体第一列（端口号）的文字，用来断言排序结果。 */
function portColumn(wrapper: ReturnType<typeof mountScreen>): string[] {
  return wrapper.findAll('tbody tr').map((row) => row.findAll('td')[0].text())
}

function headers(wrapper: ReturnType<typeof mountScreen>) {
  return wrapper.findAll('thead th')
}

/** 表头按钮顺序：0 端口、1 进程名、2 PID、3 监听地址、4 来源条目。 */
function sortButton(wrapper: ReturnType<typeof mountScreen>, index: number) {
  return wrapper.findAll('thead .ports-sort')[index]
}

/** 按端口号取行：默认按端口升序，所以行序不等于造数据的顺序，不能按下标猜。 */
function rowByPort(wrapper: ReturnType<typeof mountScreen>, port: number) {
  const row = wrapper.findAll('tbody tr').find((item) => item.findAll('td')[0].text() === String(port))
  if (!row) throw new Error(`表里没有端口 ${port} 的行`)
  return row
}

beforeEach(() => {
  vi.clearAllMocks()
  resetConsoleState()
  state.loading = false
  // 故意乱序给：默认升序必须是本屏自己排出来的，不是撞上后端的顺序。
  state.ports = [
    makeRow({ port: 9000, pid: 900, process_name: 'node.exe', address: '0.0.0.0' }),
    makeRow({ port: 5085, pid: 4242, process_name: 'python.exe', address: '127.0.0.1', owner: '示例后端', declared: true }),
    makeRow({ port: 65500, pid: 9, process_name: '', address: '::' }),
  ]
  const catalog: Catalog = { repo_root: 'D:/repo/demo-app', tick_interval_s: 3, warnings: [], services: [], ports: state.ports }
  vi.mocked(listServices).mockResolvedValue(catalog)
  // 提示框会往 body 插节点，jsdom 里没意义；桩掉以免干扰断言。
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
})

describe('端口屏：默认排序与三态', () => {
  it('默认按端口升序，表头 aria-sort 与箭头都指向端口列', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    expect(portColumn(wrapper)).toEqual(['5085', '9000', '65500'])
    expect(headers(wrapper)[0].attributes('aria-sort')).toBe('ascending')
    // 非排序列必须明确给 none：读屏软件靠它知道「这列没在排」
    expect(headers(wrapper)[1].attributes('aria-sort')).toBe('none')
    // 箭头只出现在当前排序列
    expect(headers(wrapper)[0].find('.ports-sort-arrow').exists()).toBe(true)
    expect(headers(wrapper)[1].find('.ports-sort-arrow').exists()).toBe(false)

    wrapper.unmount()
  })

  it('点表头循环三态：升序 → 降序 → 回到默认（端口升序）', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    // 第一次点「进程名」：该列升序（node / python / 空，空值恒排最后）
    await sortButton(wrapper, 1).trigger('click')
    expect(portColumn(wrapper)).toEqual(['9000', '5085', '65500'])
    expect(headers(wrapper)[1].attributes('aria-sort')).toBe('ascending')
    expect(headers(wrapper)[0].attributes('aria-sort')).toBe('none')

    // 第二次：同列降序（空值仍然排最后，不跟着倒过来占榜首）
    await sortButton(wrapper, 1).trigger('click')
    expect(portColumn(wrapper)).toEqual(['5085', '9000', '65500'])
    expect(headers(wrapper)[1].attributes('aria-sort')).toBe('descending')

    // 第三次：回到默认——端口升序，而不是「进程名升序」
    await sortButton(wrapper, 1).trigger('click')
    expect(portColumn(wrapper)).toEqual(['5085', '9000', '65500'])
    expect(headers(wrapper)[0].attributes('aria-sort')).toBe('ascending')
    expect(headers(wrapper)[1].attributes('aria-sort')).toBe('none')

    wrapper.unmount()
  })

  it('换一列点从该列升序开始，不沿用上一列的降序', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    // PID 升序：9 / 900 / 4242
    await sortButton(wrapper, 2).trigger('click')
    expect(portColumn(wrapper)).toEqual(['65500', '9000', '5085'])
    // 再点降序
    await sortButton(wrapper, 2).trigger('click')
    expect(portColumn(wrapper)).toEqual(['5085', '9000', '65500'])

    // 换「监听地址」：应当从升序开始（`::` → 0.0.0.0 → 127.0.0.1）
    await sortButton(wrapper, 3).trigger('click')
    expect(headers(wrapper)[3].attributes('aria-sort')).toBe('ascending')
    expect(portColumn(wrapper)).toEqual(['65500', '9000', '5085'])

    wrapper.unmount()
  })
})

describe('端口屏：筛选与排序叠加', () => {
  it('先筛后排：关键词筛掉的行不参与排序，剩下的仍按当前列排', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    // 先按进程名降序
    await sortButton(wrapper, 1).trigger('click')
    await sortButton(wrapper, 1).trigger('click')

    await wrapper.find('.port-filter').setValue('exe')
    await flushPromises()

    // 只剩两条 .exe；仍按进程名降序（python > node）
    expect(portColumn(wrapper)).toEqual(['5085', '9000'])
    expect(wrapper.text()).toContain('2 / 3')

    wrapper.unmount()
  })

  it('「只显示清单内」与排序叠加：清单外的行不参与排序，也不出现在表里', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    await wrapper.findComponent(ElSwitch).vm.$emit('update:modelValue', true)
    await flushPromises()

    // 只有 5085 是清单内
    expect(portColumn(wrapper)).toEqual(['5085'])
    // 排序控件仍然有效（表头没被筛选条件弄丢）
    expect(headers(wrapper)[0].attributes('aria-sort')).toBe('ascending')

    wrapper.unmount()
  })
})

describe('端口屏：列语义', () => {
  it('监听地址与端口分列：地址里带 :端口 时只显示地址，端口不重复出现', async () => {
    state.ports = [makeRow({ port: 5085, address: '0.0.0.0:5085', process_name: 'python.exe' })]
    const wrapper = mountScreen()
    await flushPromises()

    const cells = wrapper.findAll('tbody tr')[0].findAll('td')
    expect(cells[0].text()).toBe('5085')
    expect(cells[3].text()).toBe('0.0.0.0')

    wrapper.unmount()
  })

  it('进程名读不到时显示「—」并带 tooltip 说明原因，不假装叫 Unknown', async () => {
    state.ports = [
      makeRow({ port: 5085, process_name: '' }),
      makeRow({ port: 5090, pid: 77, process_name: 'Unknown' }),
    ]
    const wrapper = mountScreen()
    await flushPromises()

    const first = wrapper.findAll('tbody tr')[0].findAll('td')[1]
    expect(first.text()).toBe('—')
    expect(first.find('.ports-proc-unknown').attributes('title')).toContain('权限不足')

    // 后端给 Unknown 与空串同义：都是「读不到」
    const second = wrapper.findAll('tbody tr')[1].findAll('td')[1]
    expect(second.text()).toBe('—')

    wrapper.unmount()
  })
})

describe('端口屏：来源三档', () => {
  /**
   * 三档必须真的画成三样：绿色（受管，能起停）、青色（端口规则认出来的常见服务）、
   * 灰字「清单外」。混成一档就分不出「这个端口能不能在这里起停」。
   */
  const SOURCE_ROWS = [
    makeRow({ port: 5085, owner: '示例服务', declared: true, source: 'service' }),
    makeRow({ port: 3389, pid: 88, process_name: 'svchost.exe', owner: 'Windows 远程桌面', source: 'label' }),
    makeRow({ port: 65500, pid: 9, process_name: 'chrome.exe', owner: '', source: 'other' }),
  ]

  function sourceCell(wrapper: ReturnType<typeof mountScreen>, port: number) {
    return wrapper
      .findAll('tbody tr')
      .find((row) => row.findAll('td')[0].text() === String(port))!
      .findAll('td')[4]
  }

  it('受管条目是绿色 pill，端口规则是青色 pill，都没命中的是灰字', async () => {
    state.ports = SOURCE_ROWS
    const wrapper = mountScreen()
    await flushPromises()

    const managed = sourceCell(wrapper, 5085)
    expect(managed.text()).toBe('示例服务')
    expect(managed.find('.pill').classes()).toContain('pill-normal')

    const labeled = sourceCell(wrapper, 3389)
    expect(labeled.text()).toBe('Windows 远程桌面')
    // 青色（tag）不是状态色：它和「运行中」的绿必须分得开，否则会被当成运行状态。
    expect(labeled.find('.pill').classes()).toContain('pill-tag')

    const foreign = sourceCell(wrapper, 65500)
    expect(foreign.text()).toBe('清单外')
    expect(foreign.find('.pill').exists()).toBe(false)

    wrapper.unmount()
  })

  it('来源列带 explain 用的 title：说清这个名字是怎么来的', async () => {
    state.ports = SOURCE_ROWS
    const wrapper = mountScreen()
    await flushPromises()

    expect(sourceCell(wrapper, 3389).find('[title]').attributes('title')).toContain('端口来源标签')
    expect(sourceCell(wrapper, 5085).find('[title]').attributes('title')).toContain('受管条目')
    expect(sourceCell(wrapper, 65500).find('[title]').attributes('title')).toContain('也没命中')

    wrapper.unmount()
  })

  it('按规则名也能筛出来：用户记得「远程桌面」这个叫法，未必记得 3389', async () => {
    state.ports = SOURCE_ROWS
    const wrapper = mountScreen()
    await flushPromises()

    await wrapper.find('.port-filter').setValue('远程桌面')
    expect(wrapper.findAll('tbody tr')).toHaveLength(1)
    expect(wrapper.findAll('tbody tr')[0].findAll('td')[0].text()).toBe('3389')

    wrapper.unmount()
  })
})

describe('端口屏：结束进程', () => {
  it('二次确认后才发请求；清单内条目要额外提示值守可能拉起；完成后重扫列表', async () => {
    vi.mocked(killPort).mockResolvedValue({ killed: true, pid: 4242, port: 5085, process_name: 'python.exe' } as KillPortResult)
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)

    const wrapper = mountScreen()
    await flushPromises()

    // 5085 是清单内条目（默认端口升序下它是第一行，但按端口号取行，不猜下标）
    const row = rowByPort(wrapper, 5085)
    await row.find('.ports-kill').trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    const [text, title] = confirm.mock.calls[0]
    expect(title).toBe('结束进程')
    expect(String(text)).toContain('强制结束')
    expect(String(text)).toContain('不可撤销')
    // 受管提示：不能让用户以为杀完就永久停了
    expect(String(text)).toContain('受管条目')
    expect(String(text)).toContain('重新拉起')

    expect(killPort).toHaveBeenCalledTimes(1)
    expect(killPort).toHaveBeenCalledWith(4242, 5085)
    // 操作后刷新列表（不是等下一轮轮询）
    expect(listServices).toHaveBeenCalledTimes(1)
    expect(String(vi.mocked(ElMessage.success).mock.calls[0][0])).toContain('端口 5085 已释放')

    wrapper.unmount()
  })

  it('取消确认不发任何请求，也不刷新列表', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')

    const wrapper = mountScreen()
    await flushPromises()

    await wrapper.findAll('tbody tr')[0].find('.ports-kill').trigger('click')
    await flushPromises()

    expect(killPort).not.toHaveBeenCalled()
    expect(listServices).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('后端回 killed=false 时报「未释放」而不是成功', async () => {
    vi.mocked(killPort).mockResolvedValue({ killed: false, pid: 4242, port: 5085, process_name: 'lsass.exe' })
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)

    const wrapper = mountScreen()
    await flushPromises()

    await rowByPort(wrapper, 5085).find('.ports-kill').trigger('click')
    await flushPromises()

    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.warning).mock.calls[0][0])).toContain('未释放')

    wrapper.unmount()
  })

  it('6011（PID 已不是该端口监听者）给告警并重扫：列表过期了，别对着旧行反复点', async () => {
    vi.mocked(killPort).mockRejectedValue(new ApiError(6011, '端口 5085 当前不是 PID 4242 在监听', 200))
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)

    const wrapper = mountScreen()
    await flushPromises()

    await rowByPort(wrapper, 5085).find('.ports-kill').trigger('click')
    await flushPromises()

    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.warning).mock.calls[0][0])).toContain('6011')
    expect(listServices).toHaveBeenCalledTimes(1)

    wrapper.unmount()
  })

  it('PID 未知（0）时按钮禁用：没有 PID 就没有可结束的目标', async () => {
    state.ports = [makeRow({ port: 5090, pid: 0, process_name: '' })]
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.find('.ports-kill').attributes('disabled')).toBeDefined()

    wrapper.unmount()
  })
})

describe('进程屏：在跑但不监听端口的受管条目', () => {
  function portlessRow() {
    return makeRow({
      port: null,
      pid: 4321,
      process_name: 'Demo.Desktop.exe',
      address: '',
      owner: '示例服务',
      declared: true,
      source: 'service',
      mode_label: '现场离线客户端',
    })
  }

  it('标题是「进程」：这一屏说的是进程，端口只是其中一列', async () => {
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.find('h1').text()).toBe('进程')
    // 副标题要说清「整机监听多少、清单声明多少」——只报总数看不出受管占比
    expect(wrapper.find('.page-sub').text()).toContain('整机监听')

    wrapper.unmount()
  })

  it('有受管进程不监听端口时，副标题把这件事说出来', async () => {
    state.ports = [makeRow({ port: 5085, pid: 4242, process_name: 'python.exe' }), portlessRow()]
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.find('.page-sub').text()).toContain('不监听端口')

    wrapper.unmount()
  })

  it('无端口行端口列显示「无端口」，并带上启动方式', async () => {
    state.ports = [makeRow({ port: 5085, pid: 4242, process_name: 'python.exe' }), portlessRow()]
    const wrapper = mountScreen()
    await flushPromises()

    const row = wrapper.findAll('tbody tr').find((item) => item.text().includes('示例服务'))
    expect(row).toBeTruthy()
    expect(row!.findAll('td')[0].text()).toBe('无端口')
    expect(row!.find('.ports-mode').text()).toContain('现场离线客户端')

    wrapper.unmount()
  })

  it('无端口行不给「结束」按钮：没有端口可核对，强杀无从校验', async () => {
    state.ports = [portlessRow()]
    const wrapper = mountScreen()
    await flushPromises()

    const button = wrapper.find('.ports-kill')
    expect(button.attributes('disabled')).toBeDefined()
    expect(button.attributes('title')).toContain('到「服务」页点停止')

    wrapper.unmount()
  })

  it('按启动方式也能搜到无端口行', async () => {
    state.ports = [makeRow({ port: 5085, pid: 4242, process_name: 'python.exe' }), portlessRow()]
    const wrapper = mountScreen()
    await flushPromises()

    await wrapper.find('.port-filter').setValue('现场离线')
    expect(wrapper.findAll('tbody tr')).toHaveLength(1)
    expect(wrapper.findAll('tbody tr')[0].text()).toContain('示例服务')

    wrapper.unmount()
  })

  it('无端口行排在有端口行之后：端口列的空值恒排最后', async () => {
    state.ports = [portlessRow(), makeRow({ port: 5085, pid: 4242, process_name: 'python.exe' })]
    const wrapper = mountScreen()
    await flushPromises()

    expect(portColumn(wrapper)).toEqual(['5085', '无端口'])

    wrapper.unmount()
  })
})
