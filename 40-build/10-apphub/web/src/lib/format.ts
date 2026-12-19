/**
 * 展示层格式化。
 *
 * 全部是纯函数：不读系统时钟、不读 store、不改入参。
 * 这样表格里的时刻、时长、端口串都能在 vitest 里断言，
 * 不必靠在浏览器里「看着像对」来验收。
 *
 * 约定：空值一律给半角调号 `—`，不用空白——空白和「值是 0」在表里看不出来。
 */

const DASH = '—'

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

/** unix 秒 → 本机时区 `YYYY-MM-DD HH:mm:ss`。 */
export function formatClock(unixSeconds: number | null | undefined): string {
  if (typeof unixSeconds !== 'number' || !Number.isFinite(unixSeconds)) return DASH
  const date = new Date(unixSeconds * 1000)
  return (
    `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ` +
    `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`
  )
}

/**
 * 运行时长。
 *
 * 分档而不是一律 `HH:MM:SS`：开发期最常看的是「起来多久了」，
 * 超过一天还给秒会把要看的位数挤到右边。
 */
export function formatUptime(seconds: number | null | undefined): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return DASH
  const total = Math.floor(seconds)
  if (total < 60) return `${total} 秒`

  const minutes = Math.floor(total / 60)
  if (total < 3600) {
    const rest = total % 60
    return rest === 0 ? `${minutes} 分` : `${minutes} 分 ${rest} 秒`
  }

  const hours = Math.floor(minutes / 60)
  if (total < 86400) {
    const rest = minutes % 60
    return rest === 0 ? `${hours} 小时` : `${hours} 小时 ${rest} 分`
  }

  const days = Math.floor(hours / 24)
  const restHours = hours % 24
  return restHours === 0 ? `${days} 天` : `${days} 天 ${restHours} 小时`
}

/**
 * 「距今多久」。
 *
 * `now` 显式传进来（不读 Date.now）一是为了可测，二是为了让同一屏里
 * 十几行时间都用同一个基准，不会出现「3 秒前 / 2 秒前」交错。
 */
export function formatRelative(atUnixSeconds: number | null | undefined, nowUnixSeconds?: number): string {
  if (typeof atUnixSeconds !== 'number' || !Number.isFinite(atUnixSeconds)) return DASH
  const now = typeof nowUnixSeconds === 'number' && Number.isFinite(nowUnixSeconds)
    ? nowUnixSeconds
    : Math.floor(Date.now() / 1000)
  const diff = Math.floor(now - atUnixSeconds)
  // 负数（本机时钟比服务端慢）也归到「刚刚」：显示「-3 秒前」只会让人怀疑数据。
  if (diff < 5) return '刚刚'
  if (diff < 60) return `${diff} 秒前`
  if (diff < 3600) return `${Math.floor(diff / 60)} 分前`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`
  return `${Math.floor(diff / 86400)} 天前`
}

/**
 * 启动方式声明的端口串。
 *
 * 空数组不是「忘了填」而是「端口由程序自己决定」（如 desktop、或读环境变量的服务），
 * 所以这里必须写成文字，不能让表格留白。
 */
export function formatPorts(ports: number[] | null | undefined): string {
  if (!ports || !ports.length) return '端口不自定'
  return ports.join(' · ')
}
