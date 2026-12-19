import type { Service, ServiceDef, ServiceMode, ServiceStatus } from '../api/services'

/**
 * 与 StatusPill 的 tone 一一对应：状态色只能在平台四态里挑，本工程不新增**状态**颜色。
 *
 * `tag` 不是第五种状态，是「中性强调」：端口页用它标「这个端口是什么服务」，
 * 与「正在运行」的绿分开（所以取蓝），避免把一条静态识别结果看成运行状态。
 */
export type Tone = 'normal' | 'warn' | 'fault' | 'off' | 'plain' | 'tag' | 'proc'

export const STATUS_LABEL: Record<ServiceStatus, string> = {
  stopped: '未运行',
  starting: '启动中',
  running: '运行中',
  stopping: '停止中',
  failed: '失败',
}

/**
 * 绿色只给真的在跑的条目。
 * `stopping` 判告警而不是「正常」：它已经有进程在手，用户此时点启动会被后端拒（6003）。
 */
export const STATUS_TONE: Record<ServiceStatus, Tone> = {
  stopped: 'off',
  starting: 'warn',
  running: 'normal',
  stopping: 'warn',
  failed: 'fault',
}

export function statusLabel(status: string): string {
  return STATUS_LABEL[status as ServiceStatus] ?? status
}

export function statusTone(status: string): Tone {
  return STATUS_TONE[status as ServiceStatus] ?? 'plain'
}

/** 过渡态与运行态：此时既不能再启动，也不能切启动方式。 */
export function isBusy(status: string): boolean {
  return status === 'starting' || status === 'running' || status === 'stopping'
}

export function canStart(service: Pick<Service, 'status'>): boolean {
  return service.status === 'stopped' || service.status === 'failed'
}

/** 「停止」按进程判而不是按状态判：失败但进程还挂着的条目也必须有办法停掉。 */
export function canStop(service: Pick<Service, 'status' | 'pid'>): boolean {
  return isBusy(service.status) || service.pid !== null
}

export function canRestart(service: Pick<Service, 'status'>): boolean {
  return service.status !== 'starting' && service.status !== 'stopping'
}

/** 切换启动方式只对「下次启动」生效，所以运行中一律禁用，避免界面显示与实际跑法不一致。 */
export function canSwitchMode(service: Pick<Service, 'status'>): boolean {
  return !isBusy(service.status)
}

/**
 * 「聚焦」只对跑着的条目开放。
 *
 * 后端对非 running 直接回 6004：对着一个没起的条目聚焦，要么打开一个空白页，
 * 要么把毫不相干的窗口当成它——两种都会让人以为服务是好的，所以按钮先禁用。
 */
export function canFocus(service: Pick<Service, 'status'>): boolean {
  return service.status === 'running'
}

/**
 * 「打开」只在「当前启动方式配了地址」且条目在跑时出现。
 *
 * 与「聚焦」的分工：打开是纯浏览器动作（不碰窗口），所以它可以只在有 URL 时存在；
 * 聚焦还要覆盖没有地址的桌面程序，按钮常驻但由 `canFocus` 控制可用性。
 */
export function canOpenUrl(service: Pick<Service, 'status'>, url: string): boolean {
  return service.status === 'running' && url.trim() !== ''
}

/**
 * 整组动作的可用性。
 *
 * 判据与单条目同一套（`canStart`/`isBusy`），只是从「这一条」放大到「组内还有一条」：
 * 一条都不满足时按钮该是禁用的，否则点下去只会收到一串 `skipped`，看起来像失败。
 */
export function groupCanStart(items: Array<Pick<Service, 'status'>>): boolean {
  return items.some((item) => canStart(item))
}

export function groupCanStop(items: Array<Pick<Service, 'status'>>): boolean {
  return items.some((item) => isBusy(item.status))
}

export interface WatchView {
  tone: Tone
  text: string
  hint: string
}

/** 有没有在「真值守」：开关开着且没被手动停止压住。计数与显示共用这一处判断。 */
export function isWatching(service: Pick<Service, 'watchdog' | 'watch_suppressed'>): boolean {
  return service.watchdog && !service.watch_suppressed
}

/**
 * 值守三态。
 *
 * 开关只表达「允许自动拉起」，真正会不会拉还有两个前提，必须分别说出来：
 * - 开着但还没到下一轮（条目未运行）→「值守中·待拉起」，否则用户在 3 秒空窗里
 *   看到「未运行 + 已开值守」，会以为值守没生效；
 * - 开着但被压住 →「值守已暂停」。压住有两种原因，必须分开说：手动停止、
 *   以及**接续来的进程启动超时**（那种进程不许杀，补拉只会让状态在
 *   failed↔starting 之间每轮翻转）。混成一句会把后者误报成「你手动停的」。
 */
export function watchView(
  service: Pick<Service, 'watchdog' | 'watch_suppressed' | 'status' | 'interval_s' | 'adopted'>,
): WatchView {
  if (!service.watchdog) {
    return { tone: 'plain', text: '值守未开', hint: '开启后，条目未运行时会在下一轮自动拉起' }
  }
  if (service.watch_suppressed) {
    if (service.adopted && service.status === 'failed') {
      return {
        tone: 'warn',
        text: '值守已暂停（接续进程未就绪）',
        hint: '这个进程是控制台重启前拉起的，启动超时也不会被终止；确认它可以停之后再点「重启」，值守才会恢复',
      }
    }
    return {
      tone: 'warn',
      text: '值守已暂停（手动停止）',
      hint: `手动停止后看门狗被压住：下一轮（每 ${service.interval_s}s）不会自动拉起；点「启动」或重新打开值守开关即恢复`,
    }
  }
  if (service.status === 'stopped' || service.status === 'failed') {
    return {
      tone: 'warn',
      text: '值守中·待拉起',
      hint: `已开启值守：下一轮（每 ${service.interval_s}s）会尝试拉起，连续失败会指数退避`,
    }
  }
  return { tone: 'normal', text: '值守中', hint: '已开启值守：进程掉线后自动补拉' }
}

export const EVENT_LABEL: Record<string, string> = {
  start: '启动',
  stop: '停止',
  ready: '就绪',
  exit: '退出',
  watchdog: '值守',
  error: '错误',
}

export const EVENT_TONE: Record<string, Tone> = {
  start: 'plain',
  stop: 'off',
  ready: 'normal',
  exit: 'off',
  watchdog: 'warn',
  error: 'fault',
}

export function eventLabel(kind: string): string {
  return EVENT_LABEL[kind] ?? kind
}

export function eventTone(kind: string): Tone {
  return EVENT_TONE[kind] ?? 'plain'
}

export interface ServiceGroup {
  name: string
  items: Service[]
}

/**
 * 按 group 分组。
 *
 * 组序取清单里的首次出现顺序，不按字母排：分组是配置作者的意图
 * （示例分组 → 任务分组），排序会把这个意图洗掉。
 */
export function groupServices(services: Service[]): ServiceGroup[] {
  const groups: ServiceGroup[] = []
  const index = new Map<string, ServiceGroup>()
  for (const service of services) {
    const name = service.group || '未分组'
    let group = index.get(name)
    if (!group) {
      group = { name, items: [] }
      index.set(name, group)
      groups.push(group)
    }
    group.items.push(service)
  }
  return groups
}

/* ------------------------------------------------------------ 新增 / 编辑条目的纯逻辑 */

/**
 * 新增/编辑弹窗的草稿。
 *
 * 与 `ServiceDef` 的差别只有两处：`modes` 用数组（弹窗里逐行编辑比按 key 遍历好写），
 * 且不含 `legend`——图例有自己的上传/删除入口，混进这个表单会让「保存」顺手覆盖掉它。
 */
export interface ServiceDraft {
  id: string
  label: string
  group: string
  note: string
  icon: string
  default_mode: string
  interval_s: number
  startup_timeout_s: number
  watchdog: boolean
  modes: ServiceMode[]
}

/** 新增条目时的唯一启动方式 key：本屏不做「新增方式」，新条目先带一个空壳让用户填。 */
export const NEW_MODE_KEY = 'default'

/** 深拷贝一个启动方式：草稿必须与行内的活对象脱钩，否则边打字行内就跟着变了。 */
function cloneMode(mode: ServiceMode): ServiceMode {
  return {
    key: mode.key,
    label: mode.label,
    cwd: mode.cwd,
    cmd: mode.cmd,
    ports: [...mode.ports],
    url: mode.url,
    // 不带上 env 的话，界面上改一个无关字段再保存，后端会收到「没有 env」把它清空。
    env: { ...(mode.env ?? {}) },
    ports_fixed: mode.ports_fixed,
  }
}

/** 从运行视图取草稿（`GET /api/services` 的条目）。 */
export function draftFromService(
  service: Pick<
    Service,
    | 'id'
    | 'label'
    | 'group'
    | 'note'
    | 'icon'
    | 'default_mode'
    | 'interval_s'
    | 'startup_timeout_s'
    | 'watchdog'
    | 'modes'
  >,
): ServiceDraft {
  return {
    id: service.id,
    label: service.label,
    group: service.group,
    note: service.note,
    icon: service.icon ?? '',
    default_mode: service.default_mode,
    interval_s: service.interval_s,
    startup_timeout_s: service.startup_timeout_s,
    watchdog: service.watchdog,
    modes: service.modes.map(cloneMode),
  }
}

/** 从条目定义取草稿（`GET /api/admin/services` 的条目，`modes` 是 record）。 */
export function draftFromDef(def: ServiceDef): ServiceDraft {
  return {
    id: def.id,
    label: def.label,
    group: def.group,
    note: def.note,
    icon: def.icon ?? '',
    default_mode: def.default_mode,
    interval_s: def.interval_s,
    startup_timeout_s: def.startup_timeout_s,
    watchdog: def.watchdog,
    modes: Object.values(def.modes ?? {}).map(cloneMode),
  }
}

/** 新增条目的空草稿：默认值取清单里的常见值（5 秒值守、90 秒就绪超时）。 */
export function blankDraft(group: string): ServiceDraft {
  return {
    id: '',
    label: '',
    group,
    note: '',
    icon: '',
    default_mode: NEW_MODE_KEY,
    interval_s: 5,
    startup_timeout_s: 90,
    watchdog: false,
    modes: [
      { key: NEW_MODE_KEY, label: '默认方式', cwd: '', cmd: '', ports: [], url: '', ports_fixed: false },
    ],
  }
}

/** 草稿里的方式数组 → 契约要的 record；键顺序沿用数组顺序，让 diff 的 JSON 比较稳定。 */
export function modesPayload(modes: ServiceMode[]): Record<string, ServiceMode> {
  const out: Record<string, ServiceMode> = {}
  for (const mode of modes) out[mode.key] = mode
  return out
}

/** 新增条目的完整 body。 */
export function createPayload(draft: ServiceDraft): ServiceDef {
  return {
    id: draft.id.trim(),
    label: draft.label.trim(),
    group: draft.group,
    note: draft.note,
    icon: draft.icon,
    default_mode: draft.default_mode,
    interval_s: draft.interval_s,
    startup_timeout_s: draft.startup_timeout_s,
    watchdog: draft.watchdog,
    modes: modesPayload(draft.modes),
  }
}

/** 会被 diff 的标量字段；`id` 不在其中——编辑时 ID 不可改，不该出现在 PUT 里。 */
const SCALAR_KEYS = [
  'label',
  'group',
  'note',
  'icon',
  'default_mode',
  'interval_s',
  'startup_timeout_s',
  'watchdog',
] as const

/**
 * 编辑条目的 body：**只带改动过的字段**。
 *
 * 全量 PUT 会把「别人刚改过的其它字段」按本表单的旧快照覆盖回去；只发 diff 时，
 * 没碰的东西后端一个字节都不会动。
 */
export function changePayload(before: ServiceDraft, after: ServiceDraft): Partial<ServiceDef> {
  const patch: Partial<ServiceDef> = {}
  for (const key of SCALAR_KEYS) {
    if (before[key] !== after[key]) (patch as Record<string, unknown>)[key] = after[key]
  }
  if (JSON.stringify(modesPayload(before.modes)) !== JSON.stringify(modesPayload(after.modes))) {
    patch.modes = modesPayload(after.modes)
  }
  return patch
}
