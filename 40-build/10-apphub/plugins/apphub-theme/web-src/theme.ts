import { ref } from 'vue'

/**
 * 皮肤样式插件的主题三态机（从旧壳 `web/src/lib/theme.ts` 迁入）。
 *
 * 三态（auto / light / dark）最终落到 `<html data-theme>`，由 tokens.css 的两套变量接手。
 * 主题三态由本插件独占：键名 `as.apphub.theme`，并兼容旧键 `as.deployhub.theme`
 * （只读兼容，写回只写新键），避免与其他前端或旧版本互相覆盖。
 *
 * 与 `web/index.html` 里首帧内联脚本的约定：内联脚本在首帧之前用**同一个键、同一条 auto 判据**
 * 先落一次 data-theme（等插件 bundle 执行再设，深色用户会先看到一帧白）。两处判据必须一起改；
 * 插件停用时的 `disposeTheme()` 只负责解绑监听并把 data-theme 恢复成壳默认的浅色基线。
 */

export type ThemeMode = 'auto' | 'light' | 'dark'
export type ResolvedTheme = 'light' | 'dark'

export const THEME_KEY = 'as.apphub.theme'
/** 改名前旧版本用的键：新键没存过时读它，兼容老用户第一次升级打开。 */
export const LEGACY_THEME_KEY = 'as.deployhub.theme'
export const DARK_QUERY = '(prefers-color-scheme: dark)'

/** 无插件/首次使用时的品牌默认值（与 manifest schema 默认值一致）。 */
export const DEFAULT_BRAND = {
  title: '部署中枢',
  subtitle: 'apphub · 部署与运行保障',
  logo: '',
} as const

const MODES: ThemeMode[] = ['auto', 'light', 'dark']

/** 用户的选择与「实际生效的深浅」分开：auto 下选择不动，生效值随系统变。 */
export const themeMode = ref<ThemeMode>('auto')
export const resolvedTheme = ref<ResolvedTheme>('light')

export function normalizeThemeMode(value: unknown): ThemeMode {
  return MODES.includes(value as ThemeMode) ? (value as ThemeMode) : 'auto'
}

/**
 * 点一下走完三档：auto → light → dark → auto。
 *
 * 不做三个并排按钮（三档会占掉顶栏一整块），
 * 也不做「浅/深」开关：那会丢掉「跟随系统」这一档，而它是本插件的默认值。
 */
export function nextThemeMode(mode: ThemeMode): ThemeMode {
  if (mode === 'auto') return 'light'
  return mode === 'light' ? 'dark' : 'auto'
}

function media(): MediaQueryList | null {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return null
  return window.matchMedia(DARK_QUERY)
}

/** 系统当前是否深色。读不到（jsdom、老浏览器）就按浅色：浅色是设计基线。 */
export function systemPrefersDark(): boolean {
  return media()?.matches ?? false
}

export function resolveTheme(mode: ThemeMode, prefersDark: boolean = systemPrefersDark()): ResolvedTheme {
  if (mode === 'auto') return prefersDark ? 'dark' : 'light'
  return mode
}

/** 读本机上次的选择；新键优先，其次旧键；没存过或存了乱值都按 auto。 */
export function readThemeMode(): ThemeMode {
  try {
    // 用 || 而不是 ??：与 index.html 首帧脚本保持一致（空串视为「没存过」继续看旧键）。
    const raw = window.localStorage.getItem(THEME_KEY) || window.localStorage.getItem(LEGACY_THEME_KEY)
    return normalizeThemeMode(raw)
  } catch {
    return 'auto'
  }
}

function applyMode(mode: ThemeMode): ResolvedTheme {
  const resolved = resolveTheme(mode)
  if (typeof document !== 'undefined') document.documentElement.dataset.theme = resolved
  themeMode.value = mode
  resolvedTheme.value = resolved
  return resolved
}

/** 显式选档：写 localStorage 并立刻生效。写不进去（隐私模式）只影响下次打开。 */
export function setThemeMode(mode: ThemeMode): ResolvedTheme {
  const next = normalizeThemeMode(mode)
  try {
    window.localStorage.setItem(THEME_KEY, next)
  } catch {
    // 本次会话内仍然生效，不因为存不了就拒绝切换。
  }
  return applyMode(next)
}

export function cycleThemeMode(): ThemeMode {
  const next = nextThemeMode(themeMode.value)
  setThemeMode(next)
  return next
}

/* ------------------------------------------------------------ 跟随系统 */

type LegacyMediaQueryList = MediaQueryList & {
  addListener?: (fn: () => void) => void
  removeListener?: (fn: () => void) => void
}

let watched: MediaQueryList | null = null
let onSystemChange: (() => void) | null = null

/**
 * 只在 auto 档跟随系统。
 *
 * 显式选了浅/深之后系统换主题不应该改掉用户的选择，所以回调里再判一次档位，
 * 而不是在切档时解绑监听。
 */
function watchSystem(): void {
  const query = media()
  if (!query) return
  if (watched === query && onSystemChange) return
  if (watched && onSystemChange) unbind(watched, onSystemChange)
  const handler = () => {
    if (themeMode.value === 'auto') applyMode('auto')
  }
  bind(query, handler)
  watched = query
  onSystemChange = handler
}

function bind(query: MediaQueryList, handler: () => void): void {
  const legacy = query as LegacyMediaQueryList
  if (typeof query.addEventListener === 'function') query.addEventListener('change', handler)
  else if (typeof legacy.addListener === 'function') legacy.addListener(handler)
}

function unbind(query: MediaQueryList, handler: () => void): void {
  const legacy = query as LegacyMediaQueryList
  if (typeof query.removeEventListener === 'function') query.removeEventListener('change', handler)
  else if (typeof legacy.removeListener === 'function') legacy.removeListener(handler)
}

/** 启动时调一次：恢复选择、落 data-theme、开始跟随系统。幂等。 */
export function initTheme(): ThemeMode {
  const mode = readThemeMode()
  applyMode(mode)
  watchSystem()
  return mode
}

/**
 * 停用插件/顶栏按钮卸载时收尾：解绑 matchMedia 监听，清掉覆盖样式与皮肤样式表，
 * 把 `<html data-theme>` 恢复成壳默认的浅色基线。
 *
 * 不删 localStorage：用户的选择要留给下次启用/刷新，首帧脚本仍据此防闪白。幂等。
 */
export function disposeTheme(): void {
  if (watched && onSystemChange) unbind(watched, onSystemChange)
  watched = null
  onSystemChange = null
  clearOverlay()
  themeMode.value = 'auto'
  resolvedTheme.value = 'light'
  if (typeof document !== 'undefined') document.documentElement.dataset.theme = 'light'
}

/* ------------------------------------------------------------ 覆盖层（皮肤与自定义变量） */

export const OVERLAY_STYLE_ID = 'apphub-active-skin'
export const SKIN_LINK_ID = 'apphub-skin-link'

/** 皮肤定义只需要这几个字段（与 @apphub/sdk 的 PluginSkinDef 结构一致，避免纯逻辑模块依赖 SDK 运行时）。 */
export interface SkinLike {
  id: string
  name: string
  cssVariables: Record<string, string>
  cssUrl?: string
}

const TOKEN_KEY_RE = /^--[a-z0-9-]+$/
const UNSAFE_VALUE_RE = /(url\(|expression\(|javascript:|[;{}<>\\]|@import)/i
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/

/**
 * 前端兜底过滤：后端已校验 custom_tokens，但皮肤变量由其它插件通过 registerSkin 注册，
 * 不一定走过 apphub-theme 的 SettingsHub；拼进 `<style>` 前同样只放行安全键值与片段。
 */
export function sanitizeCssVariables(input: Record<string, unknown> | null | undefined): Record<string, string> {
  const out: Record<string, string> = {}
  if (!input || typeof input !== 'object') return out
  for (const [key, raw] of Object.entries(input)) {
    if (!TOKEN_KEY_RE.test(key) || typeof raw !== 'string') continue
    const value = raw.trim()
    if (!value || CONTROL_CHAR_RE.test(value) || UNSAFE_VALUE_RE.test(value)) continue
    out[key] = value
  }
  return out
}

/**
 * 把当前皮肤的变量与用户自定义变量合并写进 `<style id="apphub-active-skin">`（自定义在后覆盖皮肤），
 * 并在需要时挂载皮肤的 cssUrl 样式表。重复调用只会替换同一节点，不会叠加。
 */
export function applyOverlay(
  skin: SkinLike | null,
  customTokens?: Record<string, string> | null,
): void {
  if (typeof document === 'undefined') return
  // 先处理皮肤样式表，再写自定义变量 <style>：两者对 :root 同优先级，必须让
  // #apphub-active-skin 在文档顺序上位于 #apphub-skin-link 之后，用户的 custom_tokens
  // 才能真正覆盖皮肤变量（否则后加载的皮肤样式表会反向压掉自定义值）。
  let link = document.getElementById(SKIN_LINK_ID) as HTMLLinkElement | null
  const cssUrl = typeof skin?.cssUrl === 'string' ? skin.cssUrl.trim() : ''
  if (cssUrl && /^(\/|\.\/|https?:\/\/)/.test(cssUrl)) {
    if (!link) {
      link = document.createElement('link')
      link.id = SKIN_LINK_ID
      link.rel = 'stylesheet'
      document.head.appendChild(link)
    }
    if (link.getAttribute('href') !== cssUrl) link.setAttribute('href', cssUrl)
  } else {
    link?.remove()
    link = null
  }

  const merged: Record<string, string> = {
    ...sanitizeCssVariables(skin?.cssVariables),
    ...sanitizeCssVariables(customTokens ?? undefined),
  }
  const lines = Object.entries(merged).map(([key, value]) => `${key}: ${value};`)
  let style = document.getElementById(OVERLAY_STYLE_ID) as HTMLStyleElement | null
  if (!lines.length) {
    style?.remove()
  } else {
    if (!style) {
      style = document.createElement('style')
      style.id = OVERLAY_STYLE_ID
      document.head.appendChild(style)
    } else if (link && style.compareDocumentPosition(link) & 4) {
      // 4 = Node.DOCUMENT_POSITION_FOLLOWING：link 跟在 style 后面，说明 style 在 link 前，
      // 例如先写过自定义变量再切换皮肤。把 style 移到末尾，恢复「自定义覆盖皮肤」的顺序。
      document.head.appendChild(style)
    }
    style.textContent = `:root {\n${lines.join('\n')}\n}`
  }
}

/** 移除皮肤/自定义变量覆盖层（不动 index.html 与 tokens.css 的默认基线）。 */
export function clearOverlay(): void {
  if (typeof document === 'undefined') return
  document.getElementById(OVERLAY_STYLE_ID)?.remove()
  document.getElementById(SKIN_LINK_ID)?.remove()
}

/* ------------------------------------------------------------ 顶栏控件用 */

export const THEME_LABEL: Record<ThemeMode, string> = {
  auto: '跟随系统',
  light: '浅色',
  dark: '深色',
}

export interface ThemeView {
  mode: ThemeMode
  icon: string
  label: string
  /** 悬停提示：说清「现在在哪一档、点一下会到哪一档」。 */
  hint: string
  aria: string
}

export function themeView(mode: ThemeMode, resolved: ResolvedTheme = resolvedTheme.value): ThemeView {
  const nextLabel = THEME_LABEL[nextThemeMode(mode)]
  if (mode === 'auto') {
    const now = resolved === 'dark' ? '深色' : '浅色'
    return {
      mode,
      icon: 'disc',
      label: '跟随系统',
      hint: `主题：跟随系统（当前系统为${now}）。点击切到「${nextLabel}」`,
      aria: `主题跟随系统（当前系统为${now}），点击切到${nextLabel}`,
    }
  }
  const now = mode === 'dark' ? '深色' : '浅色'
  return {
    mode,
    icon: mode === 'dark' ? 'moon' : 'sun',
    label: now,
    hint: `主题：${now}。点击切到「${nextLabel}」`,
    aria: `当前主题为${now}，点击切到${nextLabel}`,
  }
}
