import { getToken, toUrl } from '@apphub/sdk'

/**
 * 需要过访问令牌的静态资源（应用 / 仓库条目图标）统一走这里。
 *
 * 为什么不让 `<img :src="/api/...">` 直连：
 * - 浏览器给 `<img>` 加不了自定义请求头，设了令牌后这类地址一律 6013 坏图；
 * - 把令牌塞进 URL 又会进历史记录、截图和随手分享的链接。
 *
 * 所以先带 `X-AppHub-Token` 用 fetch 取回二进制，再转成 blob URL 交给 `<img>`；
 * 调用方负责在地址变化或卸载时 `URL.revokeObjectURL` 释放。
 */
export async function authedBlobUrl(path: string): Promise<string> {
  const headers: Record<string, string> = {}
  const token = getToken()
  if (token) headers['X-AppHub-Token'] = token
  const response = await fetch(toUrl(path), { headers })
  if (!response.ok) throw new Error(`资源加载失败：HTTP ${response.status}`)
  return URL.createObjectURL(await response.blob())
}
