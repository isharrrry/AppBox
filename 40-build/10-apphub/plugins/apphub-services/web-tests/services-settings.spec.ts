import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage } from 'element-plus'
import ServicesSettings from '../web-src/ServicesSettings.vue'
import { pollIntervalMs, resetConsoleState } from '../web-src/store/console'

/**
 * 服务和进程设置 Tab：从旧 `web/tests/settings.spec.ts` 拆出的服务设置块
 * （端口来源标签 / 进程名标签 / 巡检与日志 / 界面刷新 / 路径与自检）。
 *
 * 读写走插件纯偏好端点 `/api/plugins/apphub-services/settings`；
 * 「恢复内置默认」送 `null`，前端不复刻默认表。
 */

function envelope(data: unknown, code = 0, message = 'ok') {
  return { status: 200, json: async () => ({ code, message, data, trace_id: 't' }) } as unknown as Response
}

interface MockState {
  values: Record<string, unknown>
  fingerprint: string
  revision: number
}

function installMock(initial: Record<string, unknown>, options: { putCode?: number; putMessage?: string; config?: unknown } = {}) {
  const state: MockState = { values: { ...initial }, fingerprint: 'fp-1', revision: 1 }
  const puts: Array<{ patch: Record<string, unknown>; fingerprint?: string }> = []
  const fetchMock = vi.fn(async (url: string, init?: { method?: string; body?: string }) => {
    const path = String(url)
    if (path.startsWith('/api/config')) {
      return envelope(
        options.config ?? {
          repo_root: 'D:/repo/demo-app',
          tick_interval_s: 3,
          warnings: ['api-server: 端口 8008 与清单不符'],
        },
      )
    }
    if (path.startsWith('/api/plugins/apphub-services/settings')) {
      if ((init?.method ?? 'GET').toUpperCase() === 'PUT') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { patch?: Record<string, unknown>; fingerprint?: string }
        const patch = body.patch ?? {}
        puts.push({ patch, fingerprint: body.fingerprint })
        if (options.putCode) {
          return envelope(null, options.putCode, options.putMessage ?? '失败')
        }
        for (const [key, value] of Object.entries(patch)) {
          if (value === null) delete state.values[key]
          else state.values[key] = value
        }
        state.revision += 1
        state.fingerprint = `fp-${state.revision}`
      }
      return envelope({
        values: { ...state.values },
        fingerprint: state.fingerprint,
        revision: state.revision,
      })
    }
    return envelope({})
  })
  vi.stubGlobal('fetch', fetchMock)
  return { state, puts, fetchMock }
}

function mountSettings() {
  return mount(ServicesSettings)
}

beforeEach(() => {
  resetConsoleState()
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('设置 Tab：读取与展示', () => {
  it('挂载即读插件设置与 /api/config，逐行铺开标签并展示只读路径信息', async () => {
    installMock({
      tick_interval_s: 5,
      log_keep_days: 7,
      ui_poll_s: 2,
      port_labels: [{ match: '3389', name: '远程桌面' }],
      process_labels: [{ match: 'node.exe', name: 'Node.js' }],
    })
    const wrapper = mountSettings()
    await flushPromises()

    expect((wrapper.find('input[aria-label="后端巡检周期"]').element as HTMLInputElement).value).toBe('5')
    expect((wrapper.find('input[aria-label="日志保留天数"]').element as HTMLInputElement).value).toBe('7')
    expect((wrapper.find('input[aria-label="第 1 条的端口或范围"]').element as HTMLInputElement).value).toBe('3389')
    expect((wrapper.find('input[aria-label="第 1 条的进程名"]').element as HTMLInputElement).value).toBe('node.exe')

    const text = wrapper.text()
    expect(text).toContain('D:/repo/demo-app')
    expect(text).toContain('api-server: 端口 8008 与清单不符')
    wrapper.unmount()
  })

  it('后端没有自定义标签（未写入键）时提示「内置默认」，不凭空造一份默认表', async () => {
    installMock({})
    const wrapper = mountSettings()
    await flushPromises()

    expect(wrapper.find('input[aria-label="第 1 条的端口或范围"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('当前使用内置默认规则')
    wrapper.unmount()
  })
})

describe('设置 Tab：保存只提交改动', () => {
  it('改端口标签名称后保存：PUT 带整份 port_labels 与指纹，不夹带没动的字段', async () => {
    const { puts } = installMock({
      tick_interval_s: 5,
      log_keep_days: 7,
      ui_poll_s: 2,
      port_labels: [{ match: '3389', name: '远程桌面' }],
    })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('input[aria-label="第 1 条的名称"]').setValue('我的远程桌面')
    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(puts).toHaveLength(1)
    expect(puts[0].fingerprint).toBe('fp-1')
    expect(puts[0].patch).toEqual({ port_labels: [{ match: '3389', name: '我的远程桌面' }] })
    expect(ElMessage.success).toHaveBeenCalledWith('服务和进程设置已保存')
    wrapper.unmount()
  })

  it('两列都空的标签行在保存时被丢掉（不是一条规则）', async () => {
    const { puts } = installMock({ port_labels: [] })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('button[aria-label="添加一条端口来源标签"]').trigger('click')
    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(puts).toHaveLength(1)
    expect(puts[0].patch.port_labels).toEqual([])
    wrapper.unmount()
  })

  it('内置默认状态下加了空行又没填：不算改动，绝不能误发空数组把默认规则清空', async () => {
    const { puts } = installMock({})
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('button[aria-label="添加一条端口来源标签"]').trigger('click')
    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(puts).toHaveLength(0)
    expect(ElMessage.info).toHaveBeenCalledWith('没有需要保存的改动')
    wrapper.unmount()
  })

  it('端口写法非法时前端先挡：不发 PUT，只给 warning', async () => {
    const { puts } = installMock({ port_labels: [{ match: '3389', name: '远程桌面' }] })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('input[aria-label="第 1 条的端口或范围"]').setValue('70000')
    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(puts).toHaveLength(0)
    expect(ElMessage.warning).toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.warning).mock.calls[0][0])).toContain('端口写法不对')
    wrapper.unmount()
  })

  it('巡检周期留空 = 回清单默认值：送显式 null', async () => {
    const { puts } = installMock({ tick_interval_s: 5 })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('input[aria-label="后端巡检周期"]').setValue('')
    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(puts[0].patch).toEqual({ tick_interval_s: null })
    wrapper.unmount()
  })

  it('保存 ui_poll_s 后立即作用于本页轮询周期', async () => {
    const { puts } = installMock({ ui_poll_s: 2 })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('input[aria-label="界面刷新周期"]').setValue('5')
    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(puts[0].patch).toEqual({ ui_poll_s: 5 })
    expect(pollIntervalMs()).toBe(5000)
    wrapper.unmount()
  })

  it('没有改动时点保存：一个请求都不发，只提示一句', async () => {
    const { puts } = installMock({ tick_interval_s: 5, log_keep_days: 7, ui_poll_s: 2 })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(puts).toHaveLength(0)
    expect(ElMessage.info).toHaveBeenCalledWith('没有需要保存的改动')
    wrapper.unmount()
  })

  it('保存时指纹冲突（6035）：给出「已被外部修改，请先刷新」的明确提示', async () => {
    installMock({ port_labels: [{ match: '3389', name: '远程桌面' }] }, {
      putCode: 6035,
      putMessage: '设置文件已被外部修改（指纹不符）',
    })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('input[aria-label="第 1 条的名称"]').setValue('改了')
    await wrapper.find('.set-actions .btn-primary').trigger('click')
    await flushPromises()

    expect(ElMessage.error).toHaveBeenCalled()
    expect(String(vi.mocked(ElMessage.error).mock.calls[0][0])).toContain('外部修改')
    expect(wrapper.text()).toContain('外部修改')
    wrapper.unmount()
  })
})

describe('设置 Tab：恢复内置默认', () => {
  it('恢复端口来源标签默认：送 port_labels: null，回包后回到「内置默认」提示', async () => {
    const { puts } = installMock({ port_labels: [{ match: '3389', name: '远程桌面' }] })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('button[aria-label="恢复端口来源标签的默认规则"]').trigger('click')
    await flushPromises()

    expect(puts).toHaveLength(1)
    expect(puts[0].patch).toEqual({ port_labels: null })
    expect(wrapper.find('input[aria-label="第 1 条的端口或范围"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('当前使用内置默认规则')
    wrapper.unmount()
  })

  it('恢复进程名标签默认：只发 process_labels: null，不动端口标签', async () => {
    const { puts } = installMock({
      port_labels: [{ match: '3389', name: '远程桌面' }],
      process_labels: [{ match: 'node.exe', name: 'Node.js' }],
    })
    const wrapper = mountSettings()
    await flushPromises()

    await wrapper.find('button[aria-label="恢复进程名标签的默认规则"]').trigger('click')
    await flushPromises()

    expect(puts[0].patch).toEqual({ process_labels: null })
    expect(wrapper.find('input[aria-label="第 1 条的进程名"]').exists()).toBe(false)
    // 端口标签保持不变
    expect((wrapper.find('input[aria-label="第 1 条的端口或范围"]').element as HTMLInputElement).value).toBe('3389')
    wrapper.unmount()
  })
})
