import { request } from '@apphub/sdk'

/**
 * 应用包内插件部署（P7）的前端共用类型与动作。
 *
 * 后端各接口都直接吃壳的统一信封，所以这里统一走 `@apphub/sdk` 的 `request`；
 * 与 `ctx.api.request` 的区别是它不会自动触发壳刷新插件快照，动作成功后再由
 * 组件通知父级刷新，并派发一个无副作用的 `apphub:plugins-changed` 事件（壳 5s
 * 心跳也会兜底同步）。
 */

/** 壳 `apphub-apps` 注册的能力：识别并部署某个安装记录里声明的包内插件。 */
export const DEPLOY_BUNDLED_PLUGINS_FQN = 'apphub:apphub-apps:app.deploy-bundled-plugins'

/** 拿不到确认摘要时的兜底入口：壳「插件管理」设置页。 */
export const PLUGIN_MANAGER_HASH = '#/settings?tab=plugin-manager'

/** `GET /api/plugins` 里与确认 digest 相关的字段（只声明用到的部分）。 */
export interface PluginConsentLike {
  digest?: string
  [key: string]: unknown
}

export interface PluginInfoLike {
  id?: string
  status?: string
  consent?: PluginConsentLike | null
  consent_digest?: string | null
  [key: string]: unknown
}

export interface PluginsPayloadLike {
  plugins?: PluginInfoLike[]
  [key: string]: unknown
}

export interface PluginDeployPluginResult {
  id?: string
  version?: string
  dir_name?: string
  state?: string
  retryable?: boolean
  code?: number
  message?: string
  consent?: PluginConsentLike | null
  [key: string]: unknown
}

/**
 * 壳 `PluginPackageBridge.deploy_from_install` 的返回结构。
 *
 * `state` 由壳给出：ok / pending_consent / partial / failed / none / skipped；
 * `partial`/`failed` 时 `plugins` 里第一项带 message/code 的就是首个错误原因。
 */
export interface PluginDeployResult {
  install_id?: string
  app_id?: string
  state: string
  code?: number
  message?: string
  plugins?: PluginDeployPluginResult[]
  retryable?: boolean
  [key: string]: unknown
}

export interface PluginDeploySummary {
  tone: 'normal' | 'warn' | 'fault'
  text: string
  detail: string
  canRetry: boolean
  canConfirm: boolean
}

function firstErrorDetail(result: PluginDeployResult, plugins: PluginDeployPluginResult[]): string {
  const broken = plugins.find((item) => Boolean(item?.message) || Number(item?.code) > 0)
  const code = Number(broken?.code || result.code || 0)
  const message = String(broken?.message || result.message || '').trim()
  const head = code > 0 ? `错误码 ${code}` : ''
  if (head && message) return `${head}：${message}`
  return head || message
}

function pendingPluginNames(plugins: PluginDeployPluginResult[]): string {
  const names = plugins
    .filter((item) => item?.id && (item.state === 'pending_consent' || item.consent))
    .map((item) => String(item.id))
  return names.length ? `待确认插件：${names.join('、')}` : ''
}

/**
 * 把后端 `plugin_deploy` 视图翻成界面要展示的摘要。
 *
 * 关键约束：`none`/`skipped` 返回 null（普通应用零变化），不显示任何插件 UI。
 */
export function pluginDeploySummary(result?: PluginDeployResult | null): PluginDeploySummary | null {
  if (!result || typeof result !== 'object') return null
  const state = String(result.state || '').toLowerCase()
  if (!state || state === 'none' || state === 'skipped') return null
  const plugins = Array.isArray(result.plugins) ? result.plugins : []
  if (state === 'ok' || state === 'active') {
    return {
      tone: 'normal',
      text: '插件已部署并启用',
      detail: '',
      canRetry: false,
      canConfirm: false,
    }
  }
  if (state === 'pending_consent') {
    return {
      tone: 'warn',
      text: '应用已安装，插件待信任确认',
      detail: pendingPluginNames(plugins),
      canRetry: false,
      canConfirm: true,
    }
  }
  if (state === 'partial' || state === 'failed') {
    return {
      tone: 'fault',
      text: state === 'partial' ? '应用已安装，插件部署部分成功' : '应用已安装，插件部署失败',
      detail: firstErrorDetail(result, plugins),
      // 壳在 partial/failed 时一定标 retryable；这里同时认 failed 保证旧数据也能重试。
      canRetry: Boolean(result.retryable) || state === 'failed' || state === 'partial',
      canConfirm: false,
    }
  }
  // error / blocked / incompatible 等其它非空状态：如实报失败原因，不冒充成功。
  return {
    tone: 'fault',
    text: '应用已安装，插件部署未完成',
    detail: firstErrorDetail(result, plugins),
    canRetry: Boolean(result.retryable),
    canConfirm: false,
  }
}

/**
 * 读取「下载后自动部署插件」的默认勾选值。
 *
 * 接口不可用、字段缺失或类型不对时回退 true（沿用 D-02 推荐值），
 * 不让一次设置读取失败把用户拦在下载确认弹窗外。
 */
export async function readAutoDeployPluginsPreference(): Promise<boolean> {
  try {
    const snapshot = await request<{
      values?: Record<string, unknown>
      auto_deploy_plugins?: unknown
    }>('/api/plugins/apphub-apps/settings')
    const values =
      snapshot && typeof snapshot.values === 'object' && snapshot.values !== null
        ? snapshot.values
        : {}
    const value =
      typeof values.auto_deploy_plugins === 'boolean'
        ? values.auto_deploy_plugins
        : snapshot?.auto_deploy_plugins
    return typeof value === 'boolean' ? value : true
  } catch {
    return true
  }
}

/** 调能力重新识别并部署此安装记录里的包内插件。 */
export async function invokeDeployBundledPlugins(installId: string): Promise<unknown> {
  return request('/api/capabilities/invoke', {
    method: 'POST',
    body: {
      fqn: DEPLOY_BUNDLED_PLUGINS_FQN,
      args: { install_id: installId },
      confirm: false,
    },
    // 部署可能要激活多个插件（每个 register 预算 5s），给比默认 8s 更宽的超时。
    timeoutMs: 30_000,
  })
}

function normalizePlugins(raw: unknown): PluginInfoLike[] {
  if (Array.isArray(raw)) return raw as PluginInfoLike[]
  const data = raw as PluginsPayloadLike | null
  return Array.isArray(data?.plugins) ? data!.plugins! : []
}

/**
 * 待信任确认 → 逐个提交 consent → 再调一次能力完成部署。
 *
 * 返回 false 表示「拿不到确认摘要 / 找不到对应插件」，由按钮跳插件管理兜底；
 * 网络或业务错误直接抛出，让调用方 toast 具体原因。
 */
export async function confirmAndDeployPendingPlugins(
  deploy: PluginDeployResult,
  installId: string,
): Promise<boolean> {
  let raw: unknown
  try {
    raw = await request<unknown>('/api/plugins')
  } catch {
    // 插件列表读不到时拿不到 digest，交给按钮走插件管理入口。
    return false
  }
  const infos = normalizePlugins(raw)
  const plugins = Array.isArray(deploy.plugins) ? deploy.plugins : []
  const pendingIds = plugins
    .filter((item) => {
      const state = String(item?.state || '').toLowerCase()
      return Boolean(item?.id) && (state === 'pending_consent' || Boolean(item?.consent))
    })
    .map((item) => String(item.id))
  // 优先按 deploy.plugins 里的 id 精确定位；旧数据没带 plugins 时再按插件状态兜底。
  const targets = pendingIds.length
    ? infos.filter((item) => pendingIds.includes(String(item.id || '')))
    : infos.filter(
        (item) =>
          item.status === 'pending_consent' ||
          Boolean(item.consent?.digest) ||
          Boolean(item.consent_digest),
      )
  if (!targets.length) return false
  const consents: Array<{ id: string; digest: string }> = []
  for (const item of targets) {
    const id = String(item.id || '')
    const digest = String(item.consent?.digest || item.consent_digest || '')
    if (!id || !digest) return false
    consents.push({ id, digest })
  }
  for (const item of consents) {
    await request(`/api/plugins/${encodeURIComponent(item.id)}/consent`, {
      method: 'POST',
      body: { digest: item.digest, confirm: true },
    })
  }
  await invokeDeployBundledPlugins(installId)
  return true
}

/** 通知壳/插件页面插件快照有变化（无监听者时是无副作用的事件）。 */
export function notifyPluginDeployChanged(): void {
  if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return
  try {
    window.dispatchEvent(new CustomEvent('apphub:plugins-changed'))
  } catch {
    // 旧环境不支持 CustomEvent 时忽略：壳的 5s 心跳仍会同步。
  }
}

/** 拿不到确认摘要时跳到壳的插件管理页。 */
export function goPluginManager(): void {
  if (typeof window === 'undefined') return
  try {
    window.location.hash = PLUGIN_MANAGER_HASH
  } catch {
    // 地址改写失败不影响其余提示
  }
}
