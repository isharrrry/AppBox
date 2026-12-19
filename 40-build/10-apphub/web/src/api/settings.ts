import { request } from './http'

/**
 * 控制台自身设置（`/api/console/settings`）的类型化封装。
 *
 * 字段名即契约，来源是 `adapters/console_settings.py::ConsoleSettings.to_dict`：
 * - 令牌明文永不出后端，只给 `token_set`（有没有）与 `token_hint`（掩码）；
 * - `loopback_only` 是后端按 `bind_host` 算出来的只读派生值，PUT 时不传。
 *
 * 「界面轮询间隔」不在这里：它不经过后端，键与读写都在 store（`as.apphub.poll`）。
 */

/** 一条端口来源标签：`match` 是端口或闭区间（`8000-8100`），`name` 是显示名。 */
export interface PortLabel {
  match: string
  name: string
}

/** 一条进程名标签：`match` 是进程文件名（大小写不敏感），`name` 是显示名。 */
export interface ProcessLabel {
  match: string
  name: string
}

export interface ConsoleSettings {
  /** 后端是否设了访问令牌；设了的话没带令牌的请求一律过不了门。 */
  token_set: boolean
  /** 掩码，如 `li****`；没设令牌时是空串。 */
  token_hint: string
  /** 后端监听的地址；改动要重启进程才生效（uvicorn 的启动参数）。 */
  bind_host: string
  bind_port: number
  /** 巡检周期覆盖值；`null` 表示用清单里的默认值（不是 0 秒）。 */
  tick_interval_s: number | null
  app_title: string
  app_subtitle: string
  /** data URI；空串表示用前端内置图标。 */
  logo: string
  /** 日志保留天数，0 = 不清理。 */
  log_keep_days: number
  /** 端口来源标签（整份规则，按顺序先命中先返回）。 */
  port_labels: PortLabel[]
  /** 只读：当前是否还挂着后端内置的那套规则。 */
  port_labels_default: boolean
  /** 进程名标签：端口号认不出来时按「是谁在跑」再补一层。 */
  process_labels: ProcessLabel[]
  /** 只读：进程名规则是否还是后端内置那套。 */
  process_labels_default: boolean
  /** 只读：后端按 `bind_host` 判定的「只听本机」。 */
  loopback_only: boolean
}

/**
 * `PUT /api/console/settings` 的 body：**只改给了的字段**，没给的保持原值。
 *
 * 三处三态别混：
 * - `token`：不给 = 不动；`''` = 清掉令牌恢复免鉴权；非空 = 设新令牌（至少 4 位）；
 * - `tick_interval_s`：不给 = 不动；`null` = 回到「用清单默认值」（必须显式送 null）；
 * - `bind_host` / `bind_port`：改了就 `restart_required=true`，进程不重启等于没改。
 *
 * `port_labels` 也是三态：不给 = 不动；`null` = 回到后端内置默认；数组 = 整份覆盖
 * （空数组 = 一条都不要）。
 */
export interface ConsoleSettingsPatch {
  token?: string
  bind_host?: string
  bind_port?: number
  tick_interval_s?: number | null
  app_title?: string
  app_subtitle?: string
  logo?: string
  log_keep_days?: number
  port_labels?: PortLabel[] | null
  process_labels?: ProcessLabel[] | null
}

export interface ConsoleSettingsSaved extends ConsoleSettings {
  /** 监听地址是否与保存前不同：为真时后端进程还要重启一次才真的换监听。 */
  restart_required: boolean
}

/** 非法值（令牌不足 4 位、绑非本机却没令牌、端口越界…）由后端回 6010 + 中文原因。 */
export const fetchConsoleSettings = () => request<ConsoleSettings>('/api/console/settings')

export const updateConsoleSettings = (patch: ConsoleSettingsPatch) =>
  request<ConsoleSettingsSaved>('/api/console/settings', { method: 'PUT', body: patch })
