import { describeError, request } from '@apphub/sdk'

/** 事件日志后端返回的条目形状（老四键 service_id/kind/text/at 始终存在）。 */
export interface ServiceEvent {
  seq?: number
  at: number
  service_id?: string
  kind: string
  text: string
  source?: string
  plugin_id?: string
  level?: string
  data?: Record<string, unknown>
}

export interface EventQuery {
  service_id?: string
  source?: string
  kind?: string
  level?: string
  q?: string
  limit?: number
}

/**
 * 构造带查询串的 `/api/events` 地址。
 *
 * 空字符串不下发：壳门面按「参数存在且非空才过滤」语义处理，
 * 空值传过去只是让 URL 变脏，不改变结果。
 */
function buildEventPath(params: EventQuery): string {
  const search = new URLSearchParams()
  const keys: Array<keyof EventQuery> = ['service_id', 'source', 'kind', 'level', 'q', 'limit']
  for (const key of keys) {
    const value = params[key]
    if (value === undefined || value === null) continue
    const text = String(value).trim()
    if (!text) continue
    search.set(key, text)
  }
  const query = search.toString()
  return query ? `/api/events?${query}` : '/api/events'
}

/** 拉事件列表；壳 `/api/events` 薄门面转给当前生效的 EventLogProvider。 */
export async function listEvents(params: EventQuery = {}): Promise<ServiceEvent[]> {
  const data = await request<{ events?: ServiceEvent[] }>(buildEventPath(params))
  return Array.isArray(data?.events) ? data.events : []
}

/** 清空事件日志插件的缓冲/库，返回清掉的条数（不碰壳诊断日志）。 */
export async function clearEvents(): Promise<number> {
  const data = await request<{ cleared?: number }>('/api/ext/apphub-events/clear', { method: 'POST' })
  return Number(data?.cleared ?? 0)
}

/** 读一次事件日志插件设置（事件页据此决定是否自动刷新）。 */
export async function getEventSettings(): Promise<Record<string, any>> {
  const data = await request<{ values?: Record<string, any> }>('/api/plugins/apphub-events/settings')
  return data?.values ?? {}
}

/** 统一错误文案，组件里直接展示，不必各自写 instanceof 分支。 */
export function eventErrorMessage(error: unknown): string {
  return describeError(error)
}
