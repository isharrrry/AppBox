import { afterEach, describe, expect, it, vi } from 'vitest'
import { resetConsoleState, startPolling, stopPolling } from '../web-src/store/console'

/**
 * 服务页与进程页共用同一份轮询定时器；启用接管首页的插件后，服务页还可能在 `/` 与
 * `/services` 两个 KeepAlive 实例下同时持有。用引用计数保证单个实例卸载（KeepAlive 剪缓存）
 * 不会把其它实例仍在使用的轮询停掉。
 */

function envelope(data: unknown): Response {
  return {
    ok: true,
    status: 200,
    json: async () => ({ code: 0, message: 'ok', data }),
  } as unknown as Response
}

describe('services 轮询：引用计数', () => {
  afterEach(() => {
    // 把模块级引用计数归零，避免影响后续用例
    for (let i = 0; i < 6; i += 1) stopPolling()
    resetConsoleState()
    vi.restoreAllMocks()
  })

  it('多个页面/实例共用轮询时，单个实例卸载不会停掉仍在使用的定时器', () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => envelope({ values: { ui_poll_s: 2 }, revision: 1 })),
    )
    for (let i = 0; i < 6; i += 1) stopPolling()
    const clearSpy = vi.spyOn(globalThis, 'clearInterval')
    clearSpy.mockClear()

    startPolling()
    startPolling() // 例如 Services 与 Ports，或 / 与 /services 两个缓存实例同时持有
    stopPolling() // 其中一个卸载
    expect(clearSpy).not.toHaveBeenCalled()

    stopPolling() // 最后一个卸载才真正清理定时器
    expect(clearSpy).toHaveBeenCalled()
  })
})
