/**
 * 壳与插件之间的数据契约类型（对齐《插件化施工接口契约》§3 与 `/api/plugins` 响应）。
 *
 * 这里只描述「后端给前端吃什么」：所有 `effective` / `visible` / `mountPath` / `entryUrl`
 * 都由壳后端算好，前端不再猜、不自己拼 `/plugin-assets/...` 路径。
 * 字段尽量保留可选：老版本后端或测试夹具少给某个键时，前端按缺省值降级而不是崩掉。
 */

/** 运行态单值（§4.3）。保留 string 兜底，前端只对 active/inactive 渲染贡献。 */
export type PluginStatus =
  | 'disabled'
  | 'pending_consent'
  | 'blocked_missing_dep'
  | 'blocked_duplicate'
  | 'incompatible'
  | 'safe_mode_skipped'
  | 'inactive'
  | 'activating'
  | 'active'
  | 'error'

/** 插件激活失败的诊断对象：`locked=true` 表示不再自动重试（需 reload）。 */
export interface PluginError {
  code: number
  message: string
  phase?: string
  locked?: boolean
}

/** 需要用户确认权限时下发的摘要对象。 */
export interface PluginConsent {
  digest: string
  id: string
  version: string
  permissions: Array<{ id: string; label: string }>
  file_count?: number
  has_python?: boolean
  source?: string
  unverified?: boolean
}

/** 插件管理页展示的诊断条目（结构由后端定义，前端原样透传/展示）。 */
export interface PluginDiagnostic {
  code?: number
  message?: string
  plugin_id?: string
  path?: string
  [key: string]: unknown
}

/** 导航贡献项：`visible` 已由后端求值（`visibleWhen` 指向 capability 的情况也在这里收敛）。 */
export interface PluginNavContribution {
  pluginId?: string
  path: string
  label: string
  icon?: string
  group?: string
  order?: number
  visible?: boolean
  entryUrl?: string
}

/** 路由贡献项：`effective=false` 表示冲突中未胜出，前端不得挂载。 */
export interface PluginRouteContribution {
  pluginId?: string
  path: string
  /** `replaces` 生效时的实际挂载路径；缺省回落到 `path`。 */
  mountPath?: string
  title: string
  keywords?: string[]
  mode?: 'component' | 'mount'
  componentExport?: string
  keepAlive?: boolean
  replaces?: string
  effective?: boolean
  entryUrl?: string
}

/** 设置页 Tab 贡献项（每个插件最多 1 项，`id` 等于插件 id）。 */
export interface PluginSettingsTabContribution {
  pluginId?: string
  id: string
  title: string
  icon?: string
  order?: number
  mode?: 'component' | 'mount'
  componentExport?: string
  schema?: Record<string, unknown> | null
  entryUrl?: string
}

/**
 * 槽位贡献项。
 *
 * 注意两个「模式」不是一回事：
 * - `mode`：槽位注入方式（append/prepend/replace/block/hide），只给槽位求值器看；
 * - `entryMode`：前端组件形态（component/mount），映射为 PluginView 的 `mode` prop。
 */
export interface PluginSlotContribution {
  pluginId?: string
  slot: string
  mode?: 'append' | 'prepend' | 'replace' | 'block' | 'hide' | string
  priority?: number
  entryMode?: 'component' | 'mount'
  componentExport?: string
  entryUrl?: string
}

/** 能力声明项：`bound` 表示 `register(ctx)` 阶段是否真的绑定了 handler。 */
export interface PluginCapabilityContribution {
  pluginId?: string
  fqn: string
  object: string
  action: string
  title?: string
  description?: string
  dangerous?: boolean
  bound?: boolean
}

/** 单个插件的全部贡献。 */
export interface PluginContributions {
  nav?: PluginNavContribution[]
  routes?: PluginRouteContribution[]
  settingsTabs?: PluginSettingsTabContribution[]
  slots?: PluginSlotContribution[]
  capabilities?: PluginCapabilityContribution[]
}

/** `GET /api/plugins` 的 `data` 中单个插件项。 */
export interface PluginInfo {
  id: string
  name: string
  version: string
  apiVersion?: string
  status: PluginStatus | string
  enabled?: boolean
  activation?: 'startup' | 'on-demand' | string
  origin?: string
  pinned?: boolean
  consent_digest?: string | null
  consent?: PluginConsent | null
  error?: PluginError | null
  diagnostics?: PluginDiagnostic[]
  permissions?: string[]
  permission_labels?: Record<string, string>
  webBaseUrl?: string
  entryUrl?: string
  webCssUrl?: string
  contributes?: PluginContributions | null
  /** 插件的原始贡献声明（插件管理页展示用，运行态贡献以 `contributes` 为准）。 */
  declared?: PluginContributions | null
}

/** `GET /api/plugins` 的 `data` 整体载荷。 */
export interface PluginsPayload {
  revision: number
  root_claimed: boolean
  profile: string
  safe_mode: boolean
  route_overrides?: Record<string, string>
  preferred_providers?: Record<string, string>
  diagnostics?: PluginDiagnostic[]
  plugins: PluginInfo[]
}

/** `GET /api/health` 的 `data` 结构：`plugins_revision` 变化时前端需重拉 `/api/plugins`。 */
export interface ShellHealth {
  status: string
  uptime_s: number
  watchdog: { running: boolean; interval_s: number }
  server_time: string
  plugins_revision?: number
  profile?: string
  safe_mode?: boolean
}
