import type { RequestOptions } from '@apphub/sdk'

/**
 * 可注入的请求函数。
 *
 * 默认走 SDK 的裸 `request`；在真实插件组件里传入 `pluginCtx.api.request` 后，
 * 非 GET 请求成功会触发宿主钩子 `notifyPluginsChanged()`，让壳重拉 `/api/plugins`
 * 并重新求值 `visibleWhen`（例如 `repo.unlocked` 由 false 变 true 后，「仓库」导航出现）。
 */
export type ApiRequester = (
  path: string,
  init?: RequestOptions,
) => Promise<any>

/** 业务 API 只关心返回类型；具体由默认 request 还是 ctx.api.request 执行由调用方决定。 */
export function callApi<T>(
  requester: ApiRequester,
  path: string,
  init?: RequestOptions,
): Promise<T> {
  return requester(path, init) as Promise<T>
}
