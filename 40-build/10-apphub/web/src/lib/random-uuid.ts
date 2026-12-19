/**
 * `crypto.randomUUID` 只在安全上下文（HTTPS 或 localhost）可用。
 *
 * 用 `http://192.168.x.x:5100` 这类局域网地址打开时它是 `undefined`，
 * 页面脚本与浏览器插件调用它会直接抛 `TypeError: crypto.randomUUID is not a function`，
 * 连带后面的交互全部中断。这里在启动时补一个等价实现。
 */
export function ensureRandomUUID(): void {
  const target = globalThis.crypto as (Crypto & { randomUUID?: () => string }) | undefined
  if (!target || typeof target.randomUUID === 'function') return

  const fallback = (): string => {
    const bytes = new Uint8Array(16)
    if (typeof target.getRandomValues === 'function') {
      target.getRandomValues(bytes)
    } else {
      // 连 getRandomValues 都没有的极老内核：退化成时间戳 + 随机串，够唯一即可。
      for (let index = 0; index < 16; index += 1) bytes[index] = Math.floor(Math.random() * 256)
    }
    // RFC 4122 v4 位标记，让字符串看起来与真实 UUID 一致。
    bytes[6] = (bytes[6] & 0x0f) | 0x40
    bytes[8] = (bytes[8] & 0x3f) | 0x80
    const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
    return [
      hex.slice(0, 8),
      hex.slice(8, 12),
      hex.slice(12, 16),
      hex.slice(16, 20),
      hex.slice(20),
    ].join('-')
  }

  try {
    Object.defineProperty(target, 'randomUUID', {
      value: fallback,
      configurable: true,
      writable: true,
    })
  } catch {
    // 属性不可写（极少见）：只能让调用方自己的 try/catch 兜底，不能因此阻塞启动。
  }
}
