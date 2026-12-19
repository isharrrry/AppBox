import { getToken, request } from '@apphub/sdk'

/**
 * 后端端点的类型化封装。
 *
 * 字段名即契约（`application/supervisor/usecase.py` 的 `_service_view` / `_ports_view`）：
 * 这里只声明，不做改名与默认值补齐——「后端没给」和「后端给了空值」在界面上不是一回事。
 */

export type ServiceStatus = 'stopped' | 'starting' | 'running' | 'stopping' | 'failed'

export interface ServiceMode {
  key: string
  label: string
  cwd: string
  cmd: string
  ports: number[]
  url: string
  /** 该方式要注入的环境变量；为空对象时后端按无注入处理。 */
  env?: Record<string, string>
  ports_fixed: boolean
}

/**
 * 图例：一张可放大的截图 + 一行标题。
 *
 * `image` 是相对路径且**已带 `{service_id}/` 前缀**（如 `demo-web/abc123.png`），
 * 显示时只需拼到 `GET /api/legends/` 后面，不要再插一遍 service_id。
 */
export interface ServiceLegend {
  title: string
  image: string
}

/** 条目定义：`GET /api/admin/services` 的一项，也是 `POST` / `PUT` 的 body 形状。 */
export interface ServiceDef {
  id: string
  label: string
  group: string
  note: string
  icon?: string
  legend?: ServiceLegend[]
  default_mode: string
  modes: Record<string, ServiceMode>
  watchdog: boolean
  interval_s: number
  startup_timeout_s: number
}

export interface AdminCatalog {
  services: ServiceDef[]
  baseline_count: number
  local_count: number
  deleted: string[]
}

/** 重载报告：这次写操作让清单发生了什么，以及「改了但还得再动一步」的条目。 */
export interface ReloadReport {
  created: string[]
  removed: string[]
  changed: string[]
  /** 正在运行、定义却变了的条目：进程不会自己搬家，要重启该条目才换。 */
  running_stale: Array<{ service_id: string; pid: number | null; mode: string }>
  /** 已从清单删除、但进程还在的条目：后端不替你结束它。 */
  orphaned: Array<{ service_id: string; pid: number | null; status: string }>
}

/**
 * 管理类写操作统一回这个。
 *
 * `restart_required: false` = 后端**当场重装了清单**，下一次起停就用新定义，
 * 不用重启控制台。`true` 只在两种情况下出现：后端没装热重载能力，或者重载
 * 本身失败了（那时带 `reload_error` 说明原因，但文件其实已经保存成功）。
 */
export interface RestartRequired {
  restart_required: boolean
  reloaded?: ReloadReport
  reload_error?: string
}

export interface ImportResult extends RestartRequired {
  created: string[]
  updated: string[]
  skipped: string[]
}

export interface LegendResult extends RestartRequired {
  legend: ServiceLegend[]
}

/**
 * 「聚焦」的回包。
 *
 * `action` 必须分开处理：`url` 是在浏览器打开了、`window` 是把窗口切到前台，
 * 两者用户一眼能分辨；`none` 是「无处可聚焦」，只配得到一句 warning。
 */
export interface FocusResult {
  service_id: string
  action: 'url' | 'window' | 'none'
  ok: boolean
  url?: string
  pid?: number
  message: string
}

/** 条目自己声明端口上的实时占用情况；`ours:false` 表示占着的是别人的进程。 */
export interface ListenPort {
  port: number
  pid: number
  process_name: string
  address: string
  ours: boolean
}

export interface Service {
  id: string
  label: string
  group: string
  note: string
  /**
   * 图标名（`icons.json` 的键）。
   *
   * 声明为可选：运行视图不保证带展示字段，缺了就由界面回落 `layers`。
   */
  icon?: string
  /** 图例列表；同样可能来自 `GET /api/admin/services` 而不是运行视图。 */
  legend?: ServiceLegend[]
  mode: string
  mode_label: string
  default_mode: string
  modes: ServiceMode[]
  status: ServiceStatus
  pid: number | null
  started_at: number | null
  stopped_at: number | null
  exit_code: number | null
  last_error: string
  starts: number
  failures: number
  watchdog: boolean
  /**
   * 看门狗被「手动停止」压住。
   *
   * 独立于 `watchdog` 存在：用户停了进程但没关值守开关，这时 `watchdog` 仍是 true，
   * 只靠开关判断会显示成「值守中」，实际看门狗一轮都不会拉。手动 start 或重开值守开关后变回 false。
   */
  watch_suppressed: boolean
  interval_s: number
  startup_timeout_s: number
  last_watch_at: number | null
  last_watch_reason: string
  listen: ListenPort[]
  ready: boolean
  /**
   * 这个进程是「控制台重启前拉起的」，重启后被认回来的（`adopted`）。
   *
   * 声明为可选：旧版后端不返回这个字段，缺了就当「不是接续的」。
   * 界面据此给一个提示，免得用户疑惑「我什么都没点，它怎么在跑」。
   */
  adopted?: boolean
  /** 这条记录由某个应用部署清单托管时的应用 id；空串/缺省表示手工条目。 */
  managed_by_app?: string
  /** 托管安装 id（后端规范字段；解绑时优先使用）。 */
  managed_install_id?: string
  /** 托管安装 id（后端若给就用它直接解绑，不给则由界面查应用当前安装）。 */
  managed_by_install_id?: string
  /** 包内服务 id；缺省时界面从 `id = app-<app_id>-<bundle_service_id>` 反推。 */
  managed_bundle_service_id?: string
}

/** 端口表的一行：`owner` 是这个端口的来源名字，`source` 说明它是哪一档来的。
 *
 * 同一端口可能有多个监听者（SO_REUSEADDR 双绑定），此时会出现多行同 `port`，
 * 且 `multi` 全为 true。后端不做按端口去重——去重会让「谁占着」取决于扫描行序。
 *
 * `process_name` 可能为空串或 `Unknown`：Unix 非 root 时 `ss` 不给别人的进程名，
 * Windows 上 System 这类受保护进程也读不到。这不是后端 bug，界面要如实显示缺失。
 */
export interface PortRow {
  /**
   * 监听端口；`null` 表示**这个受管条目在跑、但它声明的端口一个都没在听**
   * （桌面壳这类无端口方式，或端口没绑上）。补这类行的目的就一句：
   * 「起了没起」不能因为「它不监听端口」而在进程屏上完全看不见。
   */
  port: number | null
  pid: number
  process_name: string
  address: string
  owner: string
  declared: boolean
  /**
   * 来源分档，界面据此上四种颜色：
   * - `service`：受管条目（命中声明端口，或它在跑却没有端口）；
   * - `label`：命中「端口来源标签」规则（系统常见端口 / 用户在设置里改的）；
   * - `process`：端口号认不出，但按「是谁在跑」认出来了（进程名标签）；
   * - `other`：三样都没命中，只剩进程名可看。
   */
  source: 'service' | 'label' | 'process' | 'other'
  multi: boolean
  /** 无端口行才有内容：说明它当前用的是哪种启动方式。 */
  mode_label: string
}

/** 结束端口监听者的回包。`killed` 是**再探一次**的真实结果，不是「命令发出去了」。 */
export interface KillPortResult {
  killed: boolean
  pid: number
  port: number
  process_name: string
}

export interface Catalog {
  repo_root: string
  tick_interval_s: number
  warnings: string[]
  services: Service[]
  ports: PortRow[]
}

export interface Health {
  status: string
  uptime_s: number
  watchdog: { running: boolean; interval_s: number }
  server_time: string
}

export interface ServiceEvent {
  at: number
  service_id: string
  kind: string
  text: string
}

export interface LogPayload {
  service_id: string
  path: string
  text: string
}

export interface TickResult {
  changed: Array<{ service_id: string; status?: string }>
  watchdog: Array<{ service_id: string; backoff_s: number }>
  errors: Array<{ service_id: string; message: string }>
  /**
   * 上一轮还没跑完：本次没有再跑，界面要说明是「跳过」而不是「跑过了」。
   *
   * 后端每个 tick 回包都带它（不只守门狗包装层），所以声明为必填——缺字段当 false 处理
   * 会让「撞上在跑的那一轮」被误报成「检查完了，什么都没变」。
   */
  busy: boolean
}

/** 业务码：只在前端需要「换个说法或补一步」时引用，其余一律原样显示 message。 */
export const CODE_NOT_RUNNING = 6004
export const CODE_ALREADY_RUNNING = 6003
export const CODE_PORT_IN_USE = 6006
/** 要结束的 PID 不是该端口当前的监听者（进程已退 / PID 被复用）：列表过期了，重扫一次即可。 */
export const CODE_PORT_OWNER_MISMATCH = 6011
/** 目标是 apphub 自己或它的进程树：后端一律拒绝，界面不该给这条路。 */
export const CODE_KILL_SELF = 6012

const enc = encodeURIComponent

export const getHealth = () => request<Health>('/api/health')

export const listServices = () => request<Catalog>('/api/services')

export const getService = (id: string) => request<Service>(`/api/services/${enc(id)}`)

export const listPorts = () => request<{ ports: PortRow[] }>('/api/ports')

/**
 * 结束端口监听者的超时。
 *
 * 后端要下发 `taskkill /T /F`（最坏 15 s）**再**复核端口是否真的释放，默认 8 s 会在真杀成功的
 * 请求上先认输，界面就变成「超时」而其实已经杀掉了——用户会换个方式再杀一次。
 */
export const KILL_PORT_TIMEOUT_MS = 20_000

/** 结束某个端口的监听者（整棵进程树）；`killed` 是后端复核后的真实结果。 */
export const killPort = (pid: number, port: number) =>
  request<KillPortResult>('/api/ports/kill', {
    method: 'POST',
    body: { pid, port },
    timeoutMs: KILL_PORT_TIMEOUT_MS,
  })

export const listEvents = (serviceId = '', limit = 80) =>
  request<{ events: ServiceEvent[] }>(`/api/events?service_id=${enc(serviceId)}&limit=${limit}`)

export const getLog = (id: string, lines = 200) =>
  request<LogPayload>(`/api/services/${enc(id)}/log?lines=${lines}`)

export const startService = (id: string, body: { mode?: string; force?: boolean } = {}) =>
  request<Service>(`/api/services/${enc(id)}/start`, { method: 'POST', body })

export const stopService = (id: string) =>
  request<Service>(`/api/services/${enc(id)}/stop`, { method: 'POST' })

export const restartService = (id: string, body: { mode?: string } = {}) =>
  request<Service>(`/api/services/${enc(id)}/restart`, { method: 'POST', body })

export const setMode = (id: string, mode: string) =>
  request<Service>(`/api/services/${enc(id)}/mode`, { method: 'POST', body: { mode } })

export const setWatchdog = (id: string, enabled: boolean) =>
  request<Service>(`/api/services/${enc(id)}/watchdog`, { method: 'POST', body: { enabled } })

/** 手动跑一轮巡检：与看门狗线程同一入口，`busy` 表示撞上了在跑的那一轮。 */
export const runTick = () => request<TickResult>('/api/tick', { method: 'POST' })

/* ------------------------------------------------------------ 聚焦 */

/**
 * 把条目带到眼前。
 *
 * 后端按「该启动方式有没有地址」二选一：有地址开浏览器（`action:'url'`），
 * 没地址把它自己的窗口切到前台（`action:'window'`）。条目没在跑时回 6004。
 */
export const focusService = (id: string) =>
  request<FocusResult>(`/api/services/${enc(id)}/focus`, { method: 'POST' })

/* ------------------------------------------------------------ 条目管理 */

/**
 * 图例图片的大小上限，与后端一致（`<= 2 MB`）。
 *
 * 前端先挡一道：把 8 MB 的图读成 base64 再被后端拒，用户要等好几秒才看到一句「太大」。
 */
export const LEGEND_MAX_BYTES = 2 * 1024 * 1024

/**
 * 需要过访问令牌的静态资源（图例图、条目图标）统一走这里。
 *
 * `<img :src="/api/...">` 带不了请求头，设了令牌之后一律 6013 坏图；
 * 先 `fetch` 成 blob 再交给 img，调用方负责 `URL.revokeObjectURL`。
 */
export async function authedBlobUrl(path: string): Promise<string> {
  const headers: Record<string, string> = {}
  const token = getToken()
  if (token) headers['X-AppHub-Token'] = token
  const res = await fetch(path, { headers })
  if (!res.ok) throw new Error(`资源加载失败：HTTP ${res.status}`)
  return URL.createObjectURL(await res.blob())
}

/** 图例图片：`image` 已带 `{service_id}/` 前缀，直接拼到端点后面。 */
export function legendObjectUrl(image: string): Promise<string> {
  return authedBlobUrl(`/api/legends/${String(image || '').replace(/^\/+/, '')}`)
}

/**
 * 条目程序图标的地址。
 *
 * 条目没配图标时，后端会按「它跑的是什么程序」解析一张：`dotnet run` 是 .NET 图标，
 * `python -m ...` 是 Python 图标。解析不出来回 404，调用方按「没有图标」处理。
 */
export function serviceIconUrl(id: string): Promise<string> {
  return authedBlobUrl(`/api/services/${encodeURIComponent(id)}/icon`)
}

/**
 * 按本机路径取一张自定义图标。
 *
 * 条目的 `icon` 可以写成 `C:\icons\a.ico` 这种本机路径，`<img :src>` 打不开——浏览器的
 * 图片地址不是文件系统路径。只能让后端读成字节再 fetch 回来；同样要过访问令牌。
 */
export function localIconUrl(path: string): Promise<string> {
  return authedBlobUrl(`/api/icon?path=${enc(path)}`)
}

export const listAdminServices = () => request<AdminCatalog>('/api/admin/services')

/** 新增条目：body 是完整条目定义，至少要有 id / label / modes / default_mode。 */
export const createService = (body: ServiceDef) =>
  request<RestartRequired>('/api/admin/services', { method: 'POST', body })

/** 改条目：body 只给要改的字段（后端按字段覆盖，不给的保持原值）。 */
export const updateService = (id: string, body: Partial<ServiceDef>) =>
  request<RestartRequired>(`/api/admin/services/${enc(id)}`, { method: 'PUT', body })

/** 删条目：只删界面配置里的副本，不动代码与基线清单。 */
export const deleteService = (id: string) =>
  request<RestartRequired>(`/api/admin/services/${enc(id)}`, { method: 'DELETE' })

/** 导出条目定义（可直接下载的 JSON 对象）；给 group 时只导该分组。 */
export const exportServices = (group = '') =>
  request<Record<string, unknown>>(
    `/api/admin/services/export${group ? `?group=${enc(group)}` : ''}`,
  )

/**
 * 导入条目定义。
 *
 * `mode` 固定 `merge`：本屏没有「整体替换」的入口，误点一次就把别人的条目太危险。
 */
export const importServices = (payload: unknown, mode: 'merge' | 'replace' = 'merge') =>
  request<ImportResult>('/api/admin/services/import', { method: 'POST', body: { payload, mode } })

/** 给条目追加一张图例；`image_data` 是 data URI（后端落盘后回相对路径）。 */
export const addLegend = (id: string, title: string, imageData: string) =>
  request<LegendResult>(`/api/admin/services/${enc(id)}/legend`, {
    method: 'POST',
    body: { title, image_data: imageData },
  })

/** 按序号删一张图例；回包直接带新列表，界面不必再查一遍。 */
export const deleteLegend = (id: string, index: number) =>
  request<LegendResult>(`/api/admin/services/${enc(id)}/legend/${index}`, { method: 'DELETE' })

/* ------------------------------------------------------------ 自动识别 */

/** 识别出来的条目草稿：形状是条目定义的子集（没给的字段由表单的缺省值补）。 */
export interface DetectDraft {
  id: string
  label: string
  group: string
  note: string
  default_mode: string
  modes: Record<
    string,
    {
      key?: string
      label: string
      cwd: string
      cmd: string
      ports: number[]
      url: string
      ports_fixed: boolean
    }
  >
  icon: string
}

export interface DetectResult {
  /** 启动命令推出来了才算 `true`；`false` 时看 `warnings`，**不是错误**。 */
  ok: boolean
  kind: string
  path: string
  draft: DetectDraft | null
  /** 「这个值是从哪儿读出来的」：逐条给，界面原样显示，方便核对。 */
  hints: string[]
  /** 「哪一项没读出来、要你自己补」。 */
  warnings: string[]
  /** 可执行文件的图标预览（data URI）；**不写进草稿的 icon**，只是让人先看一眼。 */
  icon_preview: string
}

/**
 * 识别一个本机路径，回条目草稿。
 *
 * 后端会扫文件内容找端口、读 package.json / launchSettings 之类的工程标志，
 * 把能填的都填上；填不了的写进 `warnings`，绝不猜一个看起来合理的值。
 */
export const detectEntry = (path: string, group = '导入的条目') =>
  request<DetectResult>('/api/admin/services/detect', { method: 'POST', body: { path, group } })

export interface PickResult {
  path: string
  /** 用户按了取消：不是错误，界面不该报错。 */
  cancelled: boolean
  /** 弹不出来（无桌面会话 / 超时）：界面要如实说，并提示改成粘贴路径。 */
  reason: string
}

/**
 * 弹系统原生的「选择文件 / 选择文件夹」对话框。
 *
 * 浏览器拿不到拖入文件的完整路径（安全限制），所以「选一个 exe」只能由本机后端弹框。
 * 后端会一直等到用户选完（最长 3 分钟），所以超时必须放宽到比它更长——
 * 用默认的 8 秒会在用户还在翻目录时就先认输。
 */
export const PICK_TIMEOUT_MS = 200_000

export const pickLocalPath = (kind: 'file' | 'dir' = 'file') =>
  request<PickResult>('/api/admin/services/pick', {
    method: 'POST',
    body: { kind },
    timeoutMs: PICK_TIMEOUT_MS,
  })


/* ------------------------------------------------------------ 分组批量 */

/**
 * 整组起停的超时。
 *
 * 后端串行做：一个个拉起、一个个等进程退出，最坏就是「组内条目数 × 单条超时」。
 * 沿用 8 秒的默认值会在整组停止时先认输——超时只是我们不再等回包，动作其实已经做完，
 * 界面却说「超时」，用户会去重复点一次。
 */
export const GROUP_ACTION_TIMEOUT_MS = 120_000

export interface GroupActionResult {
  group: string
  action: 'start' | 'stop' | 'restart'
  total: number
  ok: string[]
  /** 本来就满足（已在跑 / 未在跑）：不是错误，不能并进 `failed` 一起报。 */
  skipped: Array<{ service_id: string; reason: string }>
  failed: Array<{ service_id: string; code: number; message: string }>
}

/** 分组名是中文，只能放 body；路径段只接受三个动作动词。 */
export function groupAction(
  group: string,
  action: 'start' | 'stop' | 'restart',
): Promise<GroupActionResult> {
  return request<GroupActionResult>(`/api/groups/${enc(action)}`, {
    method: 'POST',
    body: { group },
    timeoutMs: GROUP_ACTION_TIMEOUT_MS,
  })
}
