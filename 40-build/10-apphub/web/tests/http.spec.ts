import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, OfflineError, TimeoutError, apiStatus, describeError, request } from '@/api/http'

/**
 * 传输层的三类异常必须分开报。
 *
 * 其中最要命的一类曾经是「超时」：它和「连不上」共用一个 OfflineError，
 * 于是起停一个慢条目超过 8 秒，顶栏就亮「后端未连接」——把一次大概率成功的动作
 * 说成后端挂了，用户会去重启后端，而动作其实已经在后端跑完。
 */

beforeEach(() => {
  apiStatus.backendDown = false
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function respond(data: unknown, code = 0, message = 'ok') {
  return { status: 200, json: async () => ({ code, message, data, trace_id: 't' }) } as unknown as Response
}

describe('api/http：超时与不可达分开', () => {
  it('超时（AbortError）报超时并说明动作可能已完成，不点亮「后端未连接」', async () => {
    // 与真实路径一致：fetch 只在收到 abort 时失败，超时由 http 层自己的定时器触发。
    vi.stubGlobal(
      'fetch',
      vi.fn(
        (_url: string, init: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
          }),
      ),
    )

    const pending = request('/api/services/demo-web/start', { method: 'POST', timeoutMs: 5 })
    await expect(pending).rejects.toBeInstanceOf(TimeoutError)
    await expect(pending).rejects.toThrow('动作可能已在后端完成')
    expect(apiStatus.backendDown).toBe(false)
  })

  it('连接被拒才是「后端未连接」，并点亮横幅', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('Failed to fetch')
      }),
    )

    await expect(request('/api/services')).rejects.toBeInstanceOf(OfflineError)
    expect(apiStatus.backendDown).toBe(true)
  })

  it('成功一次就熄灭横幅', async () => {
    apiStatus.backendDown = true
    vi.stubGlobal('fetch', vi.fn(async () => respond({ ok: 1 })))

    await expect(request('/api/health')).resolves.toEqual({ ok: 1 })
    expect(apiStatus.backendDown).toBe(false)
  })

  it('业务失败（code≠0）是 ApiError，不影响可达性', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => respond(null, 6006, '端口已被占用')))

    await expect(request('/api/services/demo-web/start', { method: 'POST' })).rejects.toBeInstanceOf(ApiError)
    expect(apiStatus.backendDown).toBe(false)
  })
})

describe('api/http：错误文案', () => {
  it('三路文案互不串味', () => {
    expect(describeError(new ApiError(6006, '端口已被占用', 200))).toBe('端口已被占用（6006）')
    // 超时不能拼「确认后端已启动」：那会把人引去查一个其实没挂的进程
    expect(describeError(new TimeoutError())).toBe('请求超时（动作可能已在后端完成）')
    expect(describeError(new TimeoutError())).not.toContain('确认后端已在')
    expect(describeError(new OfflineError())).toContain('确认后端已在 127.0.0.1:5100 启动')
    expect(describeError(new Error('boom'))).toBe('boom')
    expect(describeError('not-an-error')).toBe('未预期的错误')
  })
})
