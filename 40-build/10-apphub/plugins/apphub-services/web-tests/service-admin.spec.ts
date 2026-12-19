import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElDrawer, ElMessage, ElMessageBox, ElSwitch } from 'element-plus'
import ICONS from '@shared/icons.json'
import type { AdminCatalog, Catalog, Service, ServiceDef, ServiceMode } from '../web-src/api/services'
import {
  addLegend,
  createService,
  deleteLegend,
  deleteService,
  detectEntry,
  exportServices,
  importServices,
  legendObjectUrl,
  listAdminServices,
  listServices,
  localIconUrl,
  pickLocalPath,
  updateService,
} from '../web-src/api/services'
import Services from '../web-src/Services.vue'
import { resetConsoleState, state } from '../web-src/store/console'

/**
 * 服务屏：图标、条目新增/编辑/删除、图例、导出导入。
 *
 * 替身的是 `../web-src/api/services`。这里钉住的都是「接口接错位」才会坏的地方：
 * PUT 只发改动字段、导出的文件真的被点了下载、非法 JSON 不发请求、
 * 超过 2 MB 的图在前端就被挡下、图例地址不带重复的 service_id。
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
  detectEntry: vi.fn(),
  exportServices: vi.fn(),
  focusService: vi.fn(),
  getHealth: vi.fn(),
  getLog: vi.fn(),
  getService: vi.fn(),
  groupAction: vi.fn(),
  importServices: vi.fn(),
  killPort: vi.fn(),
  legendObjectUrl: vi.fn(),
  listAdminServices: vi.fn(),
  listEvents: vi.fn(),
  listPorts: vi.fn(),
  listServices: vi.fn(),
  localIconUrl: vi.fn(() => Promise.resolve('blob:local-icon')),
  pickLocalPath: vi.fn(),
  restartService: vi.fn(),
  runTick: vi.fn(),
  serviceIconUrl: vi.fn(() => Promise.reject(new Error('没有图标'))),
  setMode: vi.fn(),
  setWatchdog: vi.fn(),
  startService: vi.fn(),
  stopService: vi.fn(),
  updateService: vi.fn(),
}))

const ICON_PATHS = ICONS as unknown as Record<string, string>

/**
 * 取图标里所有 path 的 `d`：不同图标的差别全在这里。
 *
 * 不比整串 markup——内联进 DOM 后自闭合标签会被序列化成 `<path></path>`，
 * 断言会败在格式上而不是「渲染了哪个图标」上。
 */
function iconPaths(markup: string): string {
  return [...markup.matchAll(/\sd="([^"]*)"/g)].map((match) => match[1]).join(' | ')
}

const iconOf = (name: string) => iconPaths(ICON_PATHS[name])

const MODE_WEB: ServiceMode = {
  key: 'server',
  label: '浏览器宿主',
  cwd: '实现/30-任务分组/demo-web',
  cmd: 'dotnet run',
  ports: [5085],
  url: 'http://127.0.0.1:5085',
  ports_fixed: true,
}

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
    modes: [MODE_WEB],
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

/** 条目定义的形状（`GET /api/admin/services` 的一项）。 */
function makeDef(patch: Partial<ServiceDef> = {}): ServiceDef {
  return {
    id: 'demo-web',
    label: '示例服务',
    group: '示例分组',
    note: '备注',
    icon: 'chip',
    legend: [],
    default_mode: 'server',
    modes: { server: MODE_WEB },
    watchdog: false,
    interval_s: 5,
    startup_timeout_s: 150,
    ...patch,
  }
}

function adminCatalog(services: ServiceDef[]): AdminCatalog {
  return { services, baseline_count: services.length, local_count: 0, deleted: [] }
}

const createObjectURL = vi.fn(() => 'blob:mock-url')

function mountScreen() {
  // el-switch / el-drawer 由 main.ts 全局注册，测试里显式挂上；el-dialog 是屏自己 import 的。
  return mount(Services, { global: { plugins: [ElSwitch, ElDrawer] } })
}

/**
 * 给一个 input 塞文件：jsdom 里只能靠 defineProperty，`files` 是只读的。
 *
 * 必须等一个真实定时器：FileReader 的回调排在 jsdom 自己的宏任务队列里，
 * `flushPromises()`（一轮 setTimeout 0）覆盖不到，只等微任务会读到「还没读完」。
 */
async function pickFile(wrapper: ReturnType<typeof mountScreen>, selector: string, file: File) {
  const input = wrapper.find(selector)
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change')
  await new Promise((resolve) => setTimeout(resolve, 20))
  await flushPromises()
}

function mountWith(services: Service[], defs: ServiceDef[] = []) {
  state.loading = false
  state.services = services
  const catalog: Catalog = {
    repo_root: 'D:/repo/demo-app',
    tick_interval_s: 3,
    warnings: [],
    services,
    ports: [],
  }
  vi.mocked(listServices).mockResolvedValue(catalog)
  vi.mocked(listAdminServices).mockResolvedValue(adminCatalog(defs))
  return mountScreen()
}

beforeEach(() => {
  vi.clearAllMocks()
  resetConsoleState()
  Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true, writable: true })
  Object.defineProperty(URL, 'revokeObjectURL', { value: vi.fn(), configurable: true, writable: true })
  // 图例走 fetch + blob：默认给一个成功的 blob 地址，个别用例可覆盖成失败。
  vi.mocked(legendObjectUrl).mockResolvedValue('blob:mock-url')
  // 提示框与确认框会往 body 插节点；桩掉以免干扰断言，也免得真的弹窗。
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
})

describe('服务屏：条目图标', () => {
  it('用 service.icon；为空时回落 layers', async () => {
    const wrapper = mountWith([
      makeService({ id: 'demo-web', label: '示例服务', icon: 'chip' }),
      makeService({ id: 'demo-console', label: '示例演示', icon: '' }),
    ])
    await flushPromises()

    const icons = wrapper.findAll('.svc-icon')
    expect(icons).toHaveLength(2)
    expect(iconPaths(icons[0].element.innerHTML)).toBe(iconOf('chip'))
    // 空串不是「没图标」而是「用默认」：渲染成空白等于这行少了半个标识
    expect(iconPaths(icons[1].element.innerHTML)).toBe(iconOf('layers'))

    wrapper.unmount()
  })

  it('运行视图没带 icon 时用条目定义里的', async () => {
    // 定义里有 chip，运行视图（Service.icon）是空串
    const wrapper = mountWith([makeService({ icon: '' })], [makeDef({ icon: 'chip' })])
    await flushPromises()

    expect(wrapper.find('.svc-icon').exists()).toBe(true)
    expect(iconPaths(wrapper.find('.svc-icon').element.innerHTML)).toBe(iconOf('chip'))

    wrapper.unmount()
  })
})

describe('服务屏：新增条目', () => {
  it('填 id/label/命令后 POST 完整定义，成功后提示重启并刷新清单', async () => {
    vi.mocked(createService).mockResolvedValue({ restart_required: true })
    const wrapper = mountWith([makeService()])
    await flushPromises()

    await wrapper.find('.svc-add').trigger('click')
    await flushPromises()

    // 新增时 ID 可填、分组带出当前分组
    expect(wrapper.find('.entry-id').exists()).toBe(true)
    await wrapper.find('.entry-id').setValue('mod-99')
    await wrapper.find('.entry-label').setValue('新条目')
    await wrapper.find('.entry-cmd').setValue('python -m serve')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    expect(createService).toHaveBeenCalledTimes(1)
    const body = vi.mocked(createService).mock.calls[0][0]
    expect(body.id).toBe('mod-99')
    expect(body.label).toBe('新条目')
    expect(body.group).toBe('示例分组')
    expect(body.default_mode).toBe('default')
    expect(Object.keys(body.modes)).toEqual(['default'])
    expect(body.modes.default.cmd).toBe('python -m serve')

    expect(String(vi.mocked(ElMessage.success).mock.calls[0][0])).toBe('已保存，重启部署中枢后生效')
    // 保存后必须自己再读一次清单：这张表来自轮询，不刷新就还停在保存前的样子
    expect(listServices).toHaveBeenCalledTimes(1)
    // 弹窗关闭（el-dialog 关掉后是 v-show=false，节点还在但不可见）
    expect(wrapper.find('.entry-dialog').isVisible()).toBe(false)

    wrapper.unmount()
  })

  it('ID 为空时不发请求，只提示', async () => {
    const wrapper = mountWith([makeService()])
    await flushPromises()

    await wrapper.find('.svc-add').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-label').setValue('只有名字')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    expect(createService).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toContain('ID 不能为空')

    wrapper.unmount()
  })
})

describe('服务屏：自动识别', () => {
  /** 后端识别出的一条草稿：形状与 `POST /api/admin/services/detect` 的 `data` 一致。 */
  const DETECTED = {
    ok: true,
    kind: 'py',
    path: 'C:/tools/serve.py',
    draft: {
      id: 'serve',
      label: 'serve',
      group: '示例分组',
      note: '',
      default_mode: 'run',
      modes: {
        run: {
          key: 'run',
          label: '直接启动（py）',
          cwd: 'apps',
          cmd: 'python serve.py',
          ports: [8099],
          url: 'http://127.0.0.1:8099',
          ports_fixed: true,
        },
      },
      icon: '',
    },
    hints: ['按 .py 后缀用 python 执行', '文件里写了 port=8099'],
    warnings: [],
    icon_preview: '',
  }

  async function openCreateDialog(services: Service[] = [makeService()]) {
    const wrapper = mountWith(services)
    await flushPromises()
    await wrapper.find('.svc-add').trigger('click')
    await flushPromises()
    return wrapper
  }

  it('识别成功后把 id / 名称 / 命令 / 端口都填进表单，并列出依据', async () => {
    vi.mocked(detectEntry).mockResolvedValue(DETECTED)
    const wrapper = await openCreateDialog()

    await wrapper.find('.entry-detect-path').setValue('C:/tools/serve.py')
    await wrapper.find('.entry-detect-run').trigger('click')
    await flushPromises()

    // 分组沿用弹窗打开时那一组：识别不该顺手把新条目挪到别的分组去。
    expect(detectEntry).toHaveBeenCalledWith('C:/tools/serve.py', '示例分组')
    expect((wrapper.find('.entry-id').element as HTMLInputElement).value).toBe('serve')
    expect((wrapper.find('.entry-label').element as HTMLInputElement).value).toBe('serve')
    expect((wrapper.find('.entry-cmd').element as HTMLTextAreaElement).value).toBe('python serve.py')
    expect((wrapper.find('.entry-ports').element as HTMLInputElement).value).toBe('8099')
    // 依据要显示出来：用户得能核对「这个 8099 是从哪儿来的」而不是照单全收。
    expect(wrapper.find('.entry-detect-list').text()).toContain('port=8099')

    wrapper.unmount()
  })

  it('识别不出来时只显示原因，不拿空结果覆盖已填的表单', async () => {
    vi.mocked(detectEntry).mockResolvedValue({
      ok: false,
      kind: 'unknown',
      path: 'nope.txt',
      draft: null,
      hints: [],
      warnings: ['路径不存在：nope.txt'],
      icon_preview: '',
    })
    const wrapper = await openCreateDialog()
    await wrapper.find('.entry-label').setValue('我先填的名字')

    await wrapper.find('.entry-detect-path').setValue('nope.txt')
    await wrapper.find('.entry-detect-run').trigger('click')
    await flushPromises()

    expect((wrapper.find('.entry-label').element as HTMLInputElement).value).toBe('我先填的名字')
    expect(wrapper.find('.entry-detect-list.is-warn').text()).toContain('路径不存在')

    wrapper.unmount()
  })

  it('有缺口时照样填能填的，缺口写成待办', async () => {
    vi.mocked(detectEntry).mockResolvedValue({
      ...DETECTED,
      warnings: ['没从文件里读出端口：启动后到「进程」屏看它实际监听了哪个端口'],
    })
    const wrapper = await openCreateDialog()

    await wrapper.find('.entry-detect-path').setValue('C:/tools/serve.py')
    await wrapper.find('.entry-detect-run').trigger('click')
    await flushPromises()

    expect((wrapper.find('.entry-cmd').element as HTMLTextAreaElement).value).toBe('python serve.py')
    expect(wrapper.find('.entry-detect-list.is-warn').text()).toContain('没从文件里读出端口')

    wrapper.unmount()
  })

  it('点「选择文件…」用系统对话框选到的路径直接识别', async () => {
    vi.mocked(pickLocalPath).mockResolvedValue({ path: 'C:/tools/tool.exe', cancelled: false, reason: '' })
    vi.mocked(detectEntry).mockResolvedValue(DETECTED)
    const wrapper = await openCreateDialog()

    await wrapper.find('.entry-detect-pick').trigger('click')
    await flushPromises()

    expect(pickLocalPath).toHaveBeenCalledWith('file')
    expect(detectEntry).toHaveBeenCalledWith('C:/tools/tool.exe', '示例分组')
    expect((wrapper.find('.entry-detect-path').element as HTMLInputElement).value).toBe('C:/tools/tool.exe')

    wrapper.unmount()
  })

  it('用户取消选择不报错，也不发识别请求', async () => {
    vi.mocked(pickLocalPath).mockResolvedValue({ path: '', cancelled: true, reason: '' })
    const wrapper = await openCreateDialog()

    await wrapper.find('.entry-detect-pick').trigger('click')
    await flushPromises()

    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(ElMessage.warning).not.toHaveBeenCalled()
    expect(detectEntry).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('选择框弹不出来时如实说明，并指向「粘贴路径」这条替代路', async () => {
    vi.mocked(pickLocalPath).mockResolvedValue({
      path: '',
      cancelled: false,
      reason: '无法弹出系统选择框（无桌面会话），请直接粘贴路径',
    })
    const wrapper = await openCreateDialog()

    await wrapper.find('.entry-detect-pick').trigger('click')
    await flushPromises()

    expect(String(vi.mocked(ElMessage.warning).mock.calls[0][0])).toContain('请直接粘贴路径')

    wrapper.unmount()
  })

  it('编辑已有条目时不出现自动识别区：那条已经填好了', async () => {
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()

    expect(wrapper.find('.entry-detect').exists()).toBe(false)

    wrapper.unmount()
  })
})

describe('服务屏：编辑条目', () => {
  it('改 label 后 PUT 只带改动字段', async () => {
    vi.mocked(updateService).mockResolvedValue({ restart_required: true })
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()

    // 编辑时 ID 只读
    expect(wrapper.find('.entry-id').attributes('readonly')).toBeDefined()
    await wrapper.find('.entry-label').setValue('示例服务（改）')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    expect(updateService).toHaveBeenCalledTimes(1)
    const [id, patch] = vi.mocked(updateService).mock.calls[0]
    expect(id).toBe('demo-web')
    // 关键：全量 PUT 会把别人刚改过的字段按这份旧快照覆盖回去
    expect(patch).toEqual({ label: '示例服务（改）' })

    wrapper.unmount()
  })

  it('保存后后端已热重载时提示「已立即生效」，不能再说要重启控制台', async () => {
    // 这是用户报的那个 bug 的界面侧：改了 cwd、看到「重启后生效」，于是不去试，
    // 或者试了发现还是老路径。后端现在当场重装清单，文案必须跟着改。
    vi.mocked(updateService).mockResolvedValue({
      restart_required: false,
      reloaded: { created: [], removed: [], changed: ['demo-web'], running_stale: [], orphaned: [] },
    })
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-label').setValue('示例服务（改）')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    const shown = String(vi.mocked(ElMessage.success).mock.calls[0][0])
    expect(shown).toContain('已立即生效')
    expect(shown).not.toContain('重启部署中枢')

    wrapper.unmount()
  })

  it('正在运行的条目定义变了，要指名说要重启该条目', async () => {
    // 进程不会自己搬家：改 cwd 后旧进程还在老目录里跑，只说「已生效」就是骗人。
    vi.mocked(updateService).mockResolvedValue({
      restart_required: false,
      reloaded: {
        created: [],
        removed: [],
        changed: ['demo-web'],
        running_stale: [{ service_id: 'demo-web', pid: 4321, mode: 'server' }],
        orphaned: [],
      },
    })
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-label').setValue('示例服务（改）')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    const shown = String(vi.mocked(ElMessage.success).mock.calls[0][0])
    expect(shown).toContain('demo-web')
    expect(shown).toContain('要重启该条目')

    wrapper.unmount()
  })

  it('重载失败时如实说「已保存但要重启」，不谎称生效', async () => {
    vi.mocked(updateService).mockResolvedValue({
      restart_required: true,
      reload_error: '重新加载清单失败：boom；重启控制台后才生效',
    })
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-label').setValue('示例服务（改）')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    const shown = String(vi.mocked(ElMessage.success).mock.calls[0][0])
    expect(shown).toContain('已保存')
    expect(shown).toContain('boom')
    expect(shown).not.toContain('已立即生效')

    wrapper.unmount()
  })

  it('没有改动时不发 PUT', async () => {
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    expect(updateService).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.info).mock.calls[0][0])).toContain('没有要保存的改动')

    wrapper.unmount()
  })

  it('改启动方式的端口与命令会进 modes；端口文本解析成数字数组', async () => {
    vi.mocked(updateService).mockResolvedValue({ restart_required: true })
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-ports').setValue('5085, 5086')
    await wrapper.find('.entry-cwd').setValue('实现/新目录')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    const [, patch] = vi.mocked(updateService).mock.calls[0]
    expect(patch.modes?.server.ports).toEqual([5085, 5086])
    expect(patch.modes?.server.cwd).toBe('实现/新目录')

    wrapper.unmount()
  })

  it('改启动方式时把 env 原样带回去（后端对 modes 是整体替换，漏了它等于清空环境变量）', async () => {
    vi.mocked(updateService).mockResolvedValue({ restart_required: true })
    const def = makeDef({
      modes: { server: { ...MODE_WEB, env: { ASPNETCORE_URLS: 'http://127.0.0.1:5085' } } },
    })
    const wrapper = mountWith([makeService()], [def])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-cmd').setValue('dotnet run --no-build')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    const [, patch] = vi.mocked(updateService).mock.calls[0]
    expect(patch.modes?.server.cmd).toBe('dotnet run --no-build')
    expect(patch.modes?.server.env).toEqual({ ASPNETCORE_URLS: 'http://127.0.0.1:5085' })

    wrapper.unmount()
  })

  it('删除走二次确认，确认后调 DELETE 并刷新清单', async () => {
    vi.mocked(deleteService).mockResolvedValue({ restart_required: true })
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-delete').trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    const [text, title] = confirm.mock.calls[0]
    expect(title).toBe('删除条目')
    // 两句都必须写明白：删的只是界面配置（不碰代码），且保存后立即生效
    expect(String(text)).toContain('只删界面配置，不删代码')
    expect(String(text)).toContain('保存后立即生效')

    expect(deleteService).toHaveBeenCalledWith('demo-web')
    expect(listServices).toHaveBeenCalledTimes(1)

    wrapper.unmount()
  })

  it('取消删除不发请求', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()

    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
    await wrapper.find('.entry-delete').trigger('click')
    await flushPromises()

    expect(deleteService).not.toHaveBeenCalled()

    wrapper.unmount()
  })
})

describe('服务屏：图标选择', () => {
  /** 打开编辑弹窗（`makeDef` 给的是没配图标的条目）。 */
  async function openEditor(wrapper: ReturnType<typeof mountWith>): Promise<void> {
    await wrapper.find('.svc-edit').trigger('click')
    await flushPromises()
  }

  it('下拉里前一半是中文：用户看不懂的英文键退到括号里', async () => {
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()
    await openEditor(wrapper)

    const texts = wrapper.findAll('.entry-icon option').map((item) => item.text().trim())
    expect(texts[0]).toContain('默认')
    expect(texts).toContain('芯片（chip）')
    // 一整条中文都没有的选项 = 漏了译名；这条会把漏网的英文键钉出来
    for (const text of texts.slice(1, -1)) {
      expect(text, `选项「${text}」里没有中文`).toMatch(/[\u4e00-\u9fa5]/)
    }
    expect(texts[texts.length - 1]).toContain('自定义图片')

    wrapper.unmount()
  })

  it('选内置图标后保存：PUT 只带 icon，且存的是英文键不是中文名', async () => {
    vi.mocked(updateService).mockResolvedValue({ restart_required: true })
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()
    await openEditor(wrapper)

    await wrapper.find('.entry-icon').setValue('shield')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    expect(vi.mocked(updateService).mock.calls[0][1]).toEqual({ icon: 'shield' })
    wrapper.unmount()
  })

  it('选了「自定义图片或路径」才出现输入框，本机路径走 localIconUrl 取预览', async () => {
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()
    await openEditor(wrapper)

    // 默认没有这行输入框：不给自定义入口时它不该占地方
    expect(wrapper.find('.entry-icon-path').exists()).toBe(false)

    await wrapper.find('.entry-icon').setValue('__custom__')
    const path = wrapper.find('.entry-icon-path')
    expect(path.exists()).toBe(true)

    await path.setValue('C:\\icons\\ms.ico')
    await flushPromises()

    // 浏览器打不开 C:\ 这种地址，只能让后端读成字节
    expect(vi.mocked(localIconUrl)).toHaveBeenCalledWith('C:\\icons\\ms.ico')
    expect(wrapper.find('.entry-icon-img').attributes('src')).toBe('blob:local-icon')

    wrapper.unmount()
  })

  it('自定义路径原样存进 icon（后端按字符串收，不做路径校验）', async () => {
    vi.mocked(updateService).mockResolvedValue({ restart_required: true })
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()
    await openEditor(wrapper)

    await wrapper.find('.entry-icon').setValue('__custom__')
    await wrapper.find('.entry-icon-path').setValue('C:\\icons\\ms.ico')
    await wrapper.find('.entry-save').trigger('click')
    await flushPromises()

    expect(vi.mocked(updateService).mock.calls[0][1]).toEqual({ icon: 'C:\\icons\\ms.ico' })
    wrapper.unmount()
  })

  it('读不出来的路径给一句人话，不静默回落', async () => {
    vi.mocked(localIconUrl).mockRejectedValueOnce(new Error('404'))
    const wrapper = mountWith([makeService()], [makeDef()])
    await flushPromises()
    await openEditor(wrapper)

    await wrapper.find('.entry-icon').setValue('__custom__')
    await wrapper.find('.entry-icon-path').setValue('C:\\nope\\missing.png')
    await flushPromises()

    expect(wrapper.find('.entry-icon-error').text()).toContain('读不到图片')
    wrapper.unmount()
  })
})

describe('服务屏：图例', () => {  const LEGEND = { title: '界面总览', image: 'demo-web/abc123.png' }

  it('缩略图走 legendObjectUrl 取 blob（image 已含 service_id，不重复拼）', async () => {
    const wrapper = mountWith([makeService({ legend: [LEGEND] })])
    await flushPromises()

    // 图例要过访问令牌，裸 <img src> 带不了请求头，所以必须先 fetch 成 blob 地址。
    expect(vi.mocked(legendObjectUrl)).toHaveBeenCalledWith('demo-web/abc123.png')
    const thumb = wrapper.find('.legend-thumb img')
    expect(thumb.attributes('src')).toBe('blob:mock-url')
    expect(wrapper.find('.legend-title').text()).toBe('界面总览')

    wrapper.unmount()
  })

  it('点缩略图弹出放大模态框，里面是原图', async () => {
    const wrapper = mountWith([makeService({ legend: [LEGEND] })])
    await flushPromises()

    expect(wrapper.find('.legend-full').exists()).toBe(false)
    await wrapper.find('.legend-thumb').trigger('click')
    await flushPromises()

    const full = wrapper.find('.legend-full')
    expect(full.exists()).toBe(true)
    expect(full.attributes('src')).toBe('blob:mock-url')

    wrapper.unmount()
  })

  it('图例拉不到时不炸屏，缩略图是空 src', async () => {
    vi.mocked(legendObjectUrl).mockRejectedValue(new Error('HTTP 6013'))
    const wrapper = mountWith([makeService({ legend: [LEGEND] })])
    await flushPromises()

    expect(wrapper.find('.legend-title').text()).toBe('界面总览')
    expect(wrapper.find('.legend-thumb img').attributes('src')).toBe('')

    wrapper.unmount()
  })

  it('没有图例时显示「暂无图例」，点删除先二次确认再 DELETE', async () => {
    vi.mocked(deleteLegend).mockResolvedValue({ restart_required: true, legend: [] })
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const wrapper = mountWith([makeService({ legend: [LEGEND] })])
    await flushPromises()

    await wrapper.find('.legend-del').trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(deleteLegend).toHaveBeenCalledWith('demo-web', 0)
    // 删掉最后一张后只剩那个虚线「图例」按钮，不再有缩略图
    expect(wrapper.find('.legend-thumb').exists()).toBe(false)
    expect(wrapper.find('.legend-add').exists()).toBe(true)

    wrapper.unmount()
  })

  it('上传超过 2 MB 的图在前端就被挡下，不发请求', async () => {
    const wrapper = mountWith([makeService({ legend: [] })])
    await flushPromises()

    await wrapper.find('.legend-add').trigger('click')
    await flushPromises()

    await wrapper.find('.legend-title-input').setValue('大图')
    const big = new File([new Uint8Array(2 * 1024 * 1024 + 1)], 'big.png', { type: 'image/png' })
    await pickFile(wrapper, '.legend-file-native', big)

    expect(addLegend).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toContain('2 MB')

    wrapper.unmount()
  })

  it('非图片文件被拒，且不读成 data URI', async () => {
    const wrapper = mountWith([makeService({ legend: [] })])
    await flushPromises()

    await wrapper.find('.legend-add').trigger('click')
    await flushPromises()

    await pickFile(wrapper, '.legend-file-native', new File(['hello'], 'a.txt', { type: 'text/plain' }))

    expect(addLegend).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toContain('只能上传图片')

    wrapper.unmount()
  })

  it('粘贴图片即选中，走同一条大小校验', async () => {
    const wrapper = mountWith([makeService({ legend: [] })])
    await flushPromises()

    await wrapper.find('.legend-add').trigger('click')
    await flushPromises()

    const file = new File([new Uint8Array(16)], 'clip.png', { type: 'image/png' })
    const event = new Event('paste') as ClipboardEvent
    Object.defineProperty(event, 'clipboardData', {
      value: { files: [file] },
      configurable: true,
    })
    window.dispatchEvent(event)
    await flushPromises()
    await new Promise((resolve) => setTimeout(resolve, 20))

    const drop = wrapper.find('.legend-drop')
    expect(drop.classes()).toContain('has-image')
    expect(drop.find('.legend-drop-preview').exists()).toBe(true)
    // 有图之后上传按钮才可用
    expect(wrapper.find('.legend-submit').attributes('disabled')).toBeUndefined()

    wrapper.unmount()
  })

  it('标题为空时不上传（后端要 6010，前端先说清楚）', async () => {
    const wrapper = mountWith([makeService({ legend: [] })])
    await flushPromises()

    await wrapper.find('.legend-add').trigger('click')
    await flushPromises()
    // 先选一张合法的小图，让按钮不因「没图」而禁用，才能验到标题这一关
    await pickFile(
      wrapper,
      '.legend-file-native',
      new File([new Uint8Array(16)], 'ok.png', { type: 'image/png' }),
    )
    await wrapper.find('.legend-submit').trigger('click')
    await flushPromises()

    expect(addLegend).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toContain('标题不能为空')

    wrapper.unmount()
  })
})

describe('服务屏：导出 / 导入', () => {
  it('导出按分组取定义、用 Blob 触发下载，文件名带分组与日期', async () => {
    vi.mocked(exportServices).mockResolvedValue({ services: [] })
    const clicked: HTMLAnchorElement[] = []
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      clicked.push(this)
    })
    const wrapper = mountWith([makeService()])
    await flushPromises()

    await wrapper.find('.svc-export').trigger('click')
    await flushPromises()

    expect(exportServices).toHaveBeenCalledWith('示例分组')
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    expect(clicked).toHaveLength(1)
    expect(clicked[0].download).toMatch(/^apphub-示例分组-\d{8}\.json$/)

    wrapper.unmount()
  })

  it('导入非法 JSON：报错且不发请求', async () => {
    const wrapper = mountWith([makeService()])
    await flushPromises()

    await pickFile(wrapper, '.svc-import-input', new File(['这不是 json'], 'bad.json', { type: 'application/json' }))

    expect(importServices).not.toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toBe('不是合法的 JSON 文件')

    wrapper.unmount()
  })

  it('导入合法 JSON：走 merge 模式，提示里报新增/更新条数', async () => {
    vi.mocked(importServices).mockResolvedValue({
      created: ['mod-11'],
      updated: ['demo-web'],
      skipped: [],
      restart_required: true,
    })
    const wrapper = mountWith([makeService()])
    await flushPromises()

    const payload = JSON.stringify({ services: [{ id: 'mod-11' }] })
    await pickFile(wrapper, '.svc-import-input', new File([payload], 'ok.json', { type: 'application/json' }))

    expect(importServices).toHaveBeenCalledTimes(1)
    expect(vi.mocked(importServices).mock.calls[0][0]).toEqual({ services: [{ id: 'mod-11' }] })
    expect(vi.mocked(importServices).mock.calls[0][1]).toBe('merge')
    const shown = String(vi.mocked(ElMessage.success).mock.calls[0][0])
    expect(shown).toContain('新增 1')
    expect(shown).toContain('更新 1')
    expect(shown).toContain('重启部署中枢后生效')

    wrapper.unmount()
  })
})
