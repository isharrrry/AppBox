/**
 * 双布局外壳的纯状态函数（不依赖 Vue / Blazor）。
 *
 * 为什么要单独一份：
 * 1) 08 / 09 / hub 都是 Vue，但三个工程的 Shell 不可能共享组件实例；
 *    把「布局默认值、标签开合规则、按项目存工作区」这些容易写错的口径收在一处，
 *    三端只负责把结果画出来。
 * 2) 默认布局必须是「没有本机记录才用顶部」。如果每个模块各写一个 `|| 'top'`，
 *    总有一处会写成 `localStorage.getItem(...) ?? 'top'`，把空串也当成没记录。
 */

export type ShellLayout = 'left' | 'top'

/** 一个项目的工作区：已开标签 + 当前标签。标签用路由 path 表示。 */
export interface ShellWorkspace {
  tabs: string[]
  active: string
}

export type WorkspaceMap = Record<string, ShellWorkspace>

/** 产品默认：顶部。只有本机没有任何布局记录时才生效。 */
export const DEFAULT_SHELL_LAYOUT: ShellLayout = 'top'

/** 浏览器隐私模式下 localStorage 会抛异常；这里统一吞掉，界面照常工作。 */
function readRaw(key: string): string | null {
  if (typeof localStorage === 'undefined') return null
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function writeRaw(key: string, value: string): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(key, value)
  } catch {
    // 存不了只影响下次打开，不影响本次操作。
  }
}

/**
 * 读布局。
 *
 * 注意判断顺序：只有 `left` / `top` 才算「有记录」；
 * 空串、脏值、旧版本写入的其他字符串都按「没有记录」处理，回到顶部。
 */
export function readShellLayout(key: string): ShellLayout {
  const saved = readRaw(key)
  return saved === 'left' || saved === 'top' ? saved : DEFAULT_SHELL_LAYOUT
}

export function writeShellLayout(key: string, layout: ShellLayout): void {
  if (layout !== 'left' && layout !== 'top') return
  writeRaw(key, layout)
}

/** 侧栏收起态：各模块默认值不同，因此 fallback 由调用方给。 */
export function readShellCollapsed(key: string, fallback: boolean): boolean {
  const saved = readRaw(key)
  if (saved === '1') return true
  if (saved === '0') return false
  return fallback
}

export function writeShellCollapsed(key: string, collapsed: boolean): void {
  writeRaw(key, collapsed ? '1' : '0')
}

/**
 * 清洗一个工作区。
 *
 * 存档里可能有过期页面（模块删了一屏、路由改名），这里按当前可打开页面白名单过滤；
 * 若 active 不在过滤后的列表里，落到第一个标签；空列表保持空——空工作区是合法状态。
 */
export function sanitizeWorkspace(raw: unknown, allowed: readonly string[]): ShellWorkspace {
  const source = raw && typeof raw === 'object' ? (raw as Partial<ShellWorkspace>) : {}
  const seen = new Set<string>()
  const tabs: string[] = []
  for (const item of Array.isArray(source.tabs) ? source.tabs : []) {
    const path = String(item ?? '')
    if (!allowed.includes(path) || seen.has(path)) continue
    seen.add(path)
    tabs.push(path)
  }
  const active = typeof source.active === 'string' && tabs.includes(source.active)
    ? source.active
    : tabs[0] ?? ''
  return { tabs, active }
}

/** 读整个项目的存档；键是项目 id，值是该项目的工作区。 */
export function readWorkspaceMap(key: string, allowed: readonly string[]): WorkspaceMap {
  const raw = readRaw(key)
  if (!raw) return {}
  let parsed: unknown = null
  try {
    parsed = JSON.parse(raw)
  } catch {
    return {}
  }
  if (!parsed || typeof parsed !== 'object') return {}
  const out: WorkspaceMap = {}
  for (const [projectId, value] of Object.entries(parsed as Record<string, unknown>)) {
    out[projectId] = sanitizeWorkspace(value, allowed)
  }
  return out
}

export function writeWorkspaceMap(key: string, map: WorkspaceMap): void {
  writeRaw(key, JSON.stringify(map))
}

/** 同一页只开一份：已存在就只切 active，不重复 push。 */
export function openInWorkspace(workspace: ShellWorkspace, path: string): ShellWorkspace {
  const tabs = workspace.tabs.includes(path) ? workspace.tabs.slice() : [...workspace.tabs, path]
  return { tabs, active: path }
}

/**
 * 关标签。
 *
 * 关当前页时：先落右邻；没有右邻落左邻；一个都不剩则 active 为空（空工作区）。
 * 关非当前页时：active 不变。
 */
export function closeInWorkspace(workspace: ShellWorkspace, path: string): ShellWorkspace {
  const index = workspace.tabs.indexOf(path)
  if (index < 0) return workspace
  const tabs = workspace.tabs.filter((item) => item !== path)
  if (workspace.active !== path) return { tabs, active: workspace.active }
  const next = tabs[index] ?? tabs[index - 1] ?? ''
  return { tabs, active: next }
}

/** 标签上的 ↑↓ / ←→ 移动：到头不循环，避免键盘操作把焦点甩回另一端。 */
export function moveTab(tabs: readonly string[], path: string, step: number): string {
  const index = tabs.indexOf(path)
  if (index < 0) return path
  const next = tabs[Math.max(0, Math.min(tabs.length - 1, index + step))]
  return next ?? path
}

/** 按项目隔离的存储键：模块前缀由调用方给，避免三端互相覆盖。 */
export function projectWorkspaceKey(prefix: string, projectId: string): string {
  return `${prefix}:${projectId || '__pending__'}`
}
