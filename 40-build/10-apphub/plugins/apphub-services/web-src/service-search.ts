import { ref } from 'vue'
import type { PluginCtx, PluginSearchHit } from '@apphub/sdk'
import { groupServices, statusLabel } from './lib/status'
import { state } from './store/console'

/**
 * 服务/分组的全局搜索源。
 *
 * 为什么不放在 Services.vue 里：启用接管首页的其他插件后，
 * 服务插件的 `/` 路由没有生效，KeepAlive 会剪掉原 `/` 页面实例并注销其搜索源；
 * 用户还没点过 `/services` 时就没有任何 Services 实例，默认首页将搜不到服务。
 * 因此改由常驻顶栏槽位 WatchPill 在挂载时注册，生命周期跟随整个插件而非路由页。
 */

/** 服务页当前实际挂载路径：`/` 未被其它插件占用时为 `/`，被占用时走备用入口 `/services`。 */
export const serviceSearchRoutePath = ref('/')

const ROUTE_REFRESH_MS = 5000
let lastRouteRefreshAt = 0
let routeRefreshInFlight = false
let routeRefreshQueued = false

async function refreshServiceRoutePath(ctx: PluginCtx): Promise<void> {
  if (routeRefreshInFlight) {
    // 首次读取可能与别的插件写 route_overrides（PATCH）同时发生：这里记一个待重跑，
    // 当前请求结束后立刻再读一次最新偏好，而不是把旧结果缓存到下次节流窗口。
    routeRefreshQueued = true
    return
  }
  routeRefreshInFlight = true
  try {
    do {
      routeRefreshQueued = false
      lastRouteRefreshAt = Date.now()
      try {
        const payload = await ctx.api.request('/api/plugins')
        const overrides =
          payload &&
          typeof payload === 'object' &&
          payload.route_overrides &&
          typeof payload.route_overrides === 'object'
            ? (payload.route_overrides as Record<string, string>)
            : {}
        const owner = typeof overrides['/'] === 'string' ? overrides['/'] : ''
        serviceSearchRoutePath.value = owner && owner !== 'apphub-services' ? '/services' : '/'
      } catch {
        // 读取失败保留当前路径（默认 /），不阻断搜索。
      }
    } while (routeRefreshQueued)
  } finally {
    routeRefreshInFlight = false
  }
}

/** 注册服务/分组搜索源；返回退订函数。无插件上下文（如裸组件测试）时返回空清理函数。 */
export function registerServiceSearch(ctx: PluginCtx | null): () => void {
  if (!ctx) return () => undefined
  void refreshServiceRoutePath(ctx)
  // 其它插件修改首页 route_overrides 后会广播该事件：
  // 立即重读，避免搜索路径在节流窗口内仍指向旧 `/`。
  const offRouteEvent = ctx.events.on('route:overrides-changed', () => {
    void refreshServiceRoutePath(ctx)
  })
  const offSearch = ctx.search.register((query: string): PluginSearchHit[] => {
    // 搜索输入会连续调用 provider：按节流刷新路由归属，避免路由主用变化后缓存过期。
    if (Date.now() - lastRouteRefreshAt >= ROUTE_REFRESH_MS) void refreshServiceRoutePath(ctx)

    const q = String(query || '').trim().toLowerCase()
    if (!q) return []
    const path = serviceSearchRoutePath.value
    const hits: PluginSearchHit[] = []
    for (const service of state.services) {
      const haystack = [service.id, service.label, service.group, service.note]
        .join('\n')
        .toLowerCase()
      if (!haystack.includes(q)) continue
      hits.push({
        key: `service:${service.id}`,
        kind: 'service',
        title: service.label,
        hint: `${service.group || '未分组'} · ${statusLabel(service.status)}`,
        path,
        anchor: service.label,
        score: 60,
      })
    }
    for (const group of groupServices(state.services)) {
      if (!group.name.toLowerCase().includes(q)) continue
      hits.push({
        key: `group:${group.name}`,
        kind: 'group',
        title: group.name,
        hint: `${group.items.length} 个条目`,
        path,
        anchor: group.name,
        score: 50,
      })
    }
    return hits
  })
  return () => {
    offSearch()
    offRouteEvent()
  }
}
