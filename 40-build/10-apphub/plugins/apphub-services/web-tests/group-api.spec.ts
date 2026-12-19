import { afterEach, describe, expect, it, vi } from 'vitest'
import { GROUP_ACTION_TIMEOUT_MS, groupAction } from '../web-src/api/services'
import { ApiError } from '@apphub/sdk'

/**
 * 分组批量端点的传输层契约。
 *
 * 组件测试里 `../web-src/api/services` 是假的，测不到这三条；而它们恰好是两个真实故障点：
 * 中文分组名被塞进 URL（编码/路由都会出错），以及沿用 8 秒默认超时——
 * 整组停止后端是串行等进程退出的，8 秒一到前端先认输，动作其实已经做完。
 */

/** 后端一律回统一信封：code/message/data/trace_id。 */
function respond(data: unknown, code = 0, message = 'ok') {
  const body = { code, message, data, trace_id: 'test-trace' }
  return { status: 200, json: async () => body } as unknown as Response
}

const RESULT = {
  group: '示例分组',
  action: 'start',
  total: 2,
  ok: ['demo-console'],
  skipped: [{ service_id: 'demo-web', reason: '示例服务 正在运行（PID 1234）' }],
  failed: [],
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('api/services：整组起停', () => {
  it('动作进路径、中文分组名进 body，并给足 120 秒而不是默认 8 秒', async () => {
    const fetchMock = vi.fn(async (_url: string, _init: { method: string; body: string; headers: Record<string, string> }) =>
      respond(RESULT),
    )
    vi.stubGlobal('fetch', fetchMock)
    // request() 用 setTimeout(abort, timeoutMs)：抓延迟就知道给了多久，不必真等。
    const timerSpy = vi.spyOn(globalThis, 'setTimeout')

    const result = await groupAction('示例分组', 'start')

    const [path, init] = fetchMock.mock.calls[0]
    // 分组名不放进路径：只允许三个动作动词占路径段
    expect(path).toBe('/api/groups/start')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({ group: '示例分组' })
    expect(init.headers['Content-Type']).toBe('application/json')

    expect(GROUP_ACTION_TIMEOUT_MS).toBe(120_000)
    expect(timerSpy).toHaveBeenCalledWith(expect.any(Function), 120_000)

    // 回包三分类原样交给界面，不在这里合并或改名
    expect(result).toEqual(RESULT)
  })

  it('未知分组（6001）按业务错误抛出，message 原样给界面', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => respond(null, 6001, '没有分组 \'不存在组\'（可用：示例分组、任务分组）')),
    )

    const error = await groupAction('不存在组', 'stop').catch((e: unknown) => e)

    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).code).toBe(6001)
    expect((error as ApiError).message).toContain('没有分组')
  })
})
