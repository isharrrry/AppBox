import { inject, type InjectionKey } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { request } from '../api/http'

/**
 * 插件 Web 运行时上下文（§4.5 B 表）。
 *
 * 插件组件不直接摸 `localStorage` 令牌、不爬 DOM：一律经 ctx 使用宿主能力。
 * 同文档 Vue 插件与宿主共享同一份 Vue / Element Plus 实例（import map 转发）。
 */

export type PluginSkinDef = {
  id: string
  name: string
  cssVariables: Record<string, string>
  cssUrl?: string
}

export type PluginBrand = {
  title?: string
  subtitle?: string
  logo?: string
}

export type PluginSearchHit = {
  key: string
  kind: string
  title: string
  hint?: string
  path: string
  anchor?: string
  score?: number
}

export type PluginSearchProvider = (query: string) => PluginSearchHit[]

export interface PluginCtx {
  pluginId: string
  api: {
    request: (path: string, init?: { method?: string; body?: unknown; timeoutMs?: number }) => Promise<any>
    capability: (fqn: string, args?: Record<string, unknown>, confirm?: boolean) => Promise<any>
  }
  events: {
    on: (type: string, handler: (payload: any) => void) => () => void
    emit: (type: string, payload?: any) => void
  }
  ui: {
    toast: (message: string, type?: 'success' | 'warning' | 'error' | 'info') => void
    confirm: (options: { title: string; message: string; danger?: boolean }) => Promise<boolean>
  }
  theme: {
    getMode: () => 'auto' | 'light' | 'dark'
    setMode: (mode: 'auto' | 'light' | 'dark') => void
    registerSkin: (def: PluginSkinDef) => void
    unregisterSkin: (id: string) => void
  }
  storage: {
    get: (key: string) => string | null
    set: (key: string, value: string) => void
    remove: (key: string) => void
  }
  settings: {
    get: () => Promise<{ values: Record<string, any>; secrets?: Record<string, boolean>; revision?: number; fingerprint?: string }>
    save: (patch: Record<string, unknown>, fingerprint?: string) => Promise<any>
    onChange: (cb: (values: Record<string, any>) => void) => () => void
  }
  search: {
    register: (provider: PluginSearchProvider) => () => void
  }
  brand: {
    apply: (brand: PluginBrand) => void
  }
  /** 仅供 PluginView 卸载时调用：退订本实例注册的全部监听与登记。 */
  dispose: () => void
}

export const PLUGIN_CTX_KEY: InjectionKey<PluginCtx> = Symbol('apphub-plugin-ctx')

export function usePluginCtx(): PluginCtx {
  const ctx = inject(PLUGIN_CTX_KEY, null)
  if (!ctx) throw new Error('usePluginCtx() 必须在插件组件内使用（由 PluginView 提供上下文）')
  return ctx
}

/* ------------------------------------------------------------ 宿主钩子（由壳注入） */

export interface PluginHostHooks {
  /** 非 GET 请求成功后防抖（300ms）重拉 `/api/plugins`。 */
  notifyPluginsChanged: () => void
  registerSearchProvider: (pluginId: string, provider: PluginSearchProvider) => () => void
  applyBrand: (pluginId: string, brand: PluginBrand) => void
  resetBrand: (pluginId: string) => void
  getThemeMode: () => 'auto' | 'light' | 'dark'
  setThemeMode: (mode: 'auto' | 'light' | 'dark') => void
}

const defaultHooks: PluginHostHooks = {
  notifyPluginsChanged: () => undefined,
  registerSearchProvider: () => () => undefined,
  applyBrand: () => undefined,
  resetBrand: () => undefined,
  getThemeMode: () => 'auto',
  setThemeMode: () => undefined,
}

let hostHooks: PluginHostHooks = { ...defaultHooks }

/** 壳 `main.ts` 启动时注入真实宿主钩子（测试里可留默认空实现）。 */
export function configurePluginHost(hooks: Partial<PluginHostHooks>): void {
  hostHooks = { ...defaultHooks, ...hooks }
}

/* ------------------------------------------------------------ 壳前端内存事件总线 */

type BusHandler = (payload: any) => void
const busListeners = new Map<string, Set<{ owner: number; handler: BusHandler }>>()
let busOwnerSeq = 0

export function emitPluginEvent(type: string, payload?: any): void {
  const listeners = busListeners.get(type)
  if (!listeners) return
  for (const item of [...listeners]) {
    try {
      item.handler(payload)
    } catch {
      // 单个监听器异常不影响其他监听器
    }
  }
}

/* ------------------------------------------------------------ 皮肤注册表 */

const skinRegistry = new Map<string, { owner: string; def: PluginSkinDef }>()

export function listRegisteredSkins(): PluginSkinDef[] {
  return [...skinRegistry.values()].map((item) => item.def)
}

export function registeredSkinMap(): Map<string, PluginSkinDef> {
  return new Map([...skinRegistry.values()].map((item) => [item.def.id, item.def]))
}

/* ------------------------------------------------------------ 工厂 */

// 与壳 http.ts 的 request 对齐：只接受 GET/POST/PUT/PATCH/DELETE
type AllowedMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
const ALLOWED_METHODS: AllowedMethod[] = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']

export function createPluginContext(pluginId: string): PluginCtx {
  const cleanups: Array<() => void> = []
  const ownerToken = ++busOwnerSeq
  const settingsListeners = new Set<(values: Record<string, any>) => void>()
  const disposers: Array<() => void> = []

  const storageKey = (key: string) => `as.apphub.p.${pluginId}.${key}`

  const ctx: PluginCtx = {
    pluginId,
    api: {
      async request(path: string, init: { method?: string; body?: unknown; timeoutMs?: number } = {}) {
        // 同源限制：防止把宿主令牌发给外站 URL（令牌由壳 http.ts 自动附加）
        if (typeof path !== 'string' || !path.startsWith('/api/')) {
          throw new Error(`插件 api.request 只允许同源 /api/ 路径：${String(path)}`)
        }
        const methodRaw = String(init.method ?? 'GET').toUpperCase()
        const method = (ALLOWED_METHODS.includes(methodRaw as AllowedMethod) ? methodRaw : 'GET') as AllowedMethod
        try {
          const data = await request<any>(path, { method, body: init.body, timeoutMs: init.timeoutMs })
          if (method !== 'GET') hostHooks.notifyPluginsChanged()
          return data
        } catch (error) {
          // 6025 = 属主插件刚被禁用/未激活；提示宿主刷新插件快照
          if ((error as any)?.code === 6025) hostHooks.notifyPluginsChanged()
          throw error
        }
      },
      async capability(fqn: string, args: Record<string, unknown> = {}, confirm = false) {
        const data = await request<any>('/api/capabilities/invoke', {
          method: 'POST',
          body: { fqn, args, confirm },
        })
        hostHooks.notifyPluginsChanged()
        return data
      },
    },
    events: {
      on(type, handler) {
        const set = busListeners.get(type) ?? new Set()
        const entry = { owner: ownerToken, handler }
        set.add(entry)
        busListeners.set(type, set)
        const off = () => {
          set.delete(entry)
          // 长期反复订阅/退订时回收空集合，避免 busListeners 累积空 Set
          if (set.size === 0 && busListeners.get(type) === set) busListeners.delete(type)
        }
        cleanups.push(off)
        return off
      },
      emit(type, payload) {
        emitPluginEvent(type, payload)
      },
    },
    ui: {
      toast(message, type = 'info') {
        ElMessage({ message, type, duration: type === 'error' ? 4000 : 2500 })
      },
      async confirm(options) {
        try {
          await ElMessageBox.confirm(options.message, options.title, {
            type: options.danger ? 'warning' : 'info',
            confirmButtonText: options.danger ? '确认' : '确定',
            cancelButtonText: '取消',
          })
          return true
        } catch {
          return false
        }
      },
    },
    theme: {
      getMode() {
        return hostHooks.getThemeMode()
      },
      setMode(mode) {
        hostHooks.setThemeMode(mode)
      },
      registerSkin(def) {
        skinRegistry.set(`${pluginId}:${def.id}`, { owner: pluginId, def })
        const cleanup = () => skinRegistry.delete(`${pluginId}:${def.id}`)
        cleanups.push(cleanup)
      },
      unregisterSkin(id) {
        skinRegistry.delete(`${pluginId}:${id}`)
      },
    },
    storage: {
      get(key) {
        try {
          return window.localStorage.getItem(storageKey(key))
        } catch {
          return null
        }
      },
      set(key, value) {
        try {
          window.localStorage.setItem(storageKey(key), String(value))
        } catch {
          // 隐私模式/存储被禁：静默忽略
        }
      },
      remove(key) {
        try {
          window.localStorage.removeItem(storageKey(key))
        } catch {
          // 同上
        }
      },
    },
    settings: {
      async get() {
        return request(`/api/plugins/${encodeURIComponent(pluginId)}/settings`)
      },
      async save(patch, fingerprint) {
        const data = await request<any>(`/api/plugins/${encodeURIComponent(pluginId)}/settings`, {
          method: 'PUT',
          body: { patch, fingerprint },
        })
        hostHooks.notifyPluginsChanged()
        for (const listener of [...settingsListeners]) listener(data.values ?? {})
        return data
      },
      onChange(cb) {
        settingsListeners.add(cb)
        const off = () => settingsListeners.delete(cb)
        cleanups.push(off)
        return off
      },
    },
    search: {
      register(provider) {
        const off = hostHooks.registerSearchProvider(pluginId, provider)
        cleanups.push(off)
        return off
      },
    },
    brand: {
      apply(brand) {
        hostHooks.applyBrand(pluginId, brand)
        cleanups.push(() => hostHooks.resetBrand(pluginId))
      },
    },
    dispose() {
      for (const cleanup of cleanups.splice(0).reverse()) {
        try {
          cleanup()
        } catch {
          // 清理失败不阻断其余清理
        }
      }
      for (const off of disposers.splice(0)) {
        try {
          off()
        } catch {
          // 同上
        }
      }
    },
  }
  return ctx
}

/** mount 模式插件返回的 dispose 可登记到这里，由 PluginView 统一回收。 */
export function addPluginDisposer(dispose: () => void): void {
  if (typeof dispose === 'function') {
    // 由 PluginView 自己持有返回值；这里保留导出以满足 SDK 契约稳定
  }
}

export const __pluginSdkInternal = {
  busListenerCount(): number {
    let total = 0
    for (const set of busListeners.values()) total += set.size
    return total
  },
  resetAll(): void {
    busListeners.clear()
    skinRegistry.clear()
  },
}
