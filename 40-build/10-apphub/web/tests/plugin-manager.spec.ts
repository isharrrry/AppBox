import { mount, flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox } from 'element-plus'
import PluginManagerTab from '@/shell-settings/PluginManagerTab.vue'
import { apiStatus } from '@/api/http'
import { __resetShellStoreForTests } from '@/store/shell'
import type { PluginContributions, PluginInfo, PluginsPayload } from '@/plugin-sdk/types'

/**
 * 插件管理 Tab 测试：列表/状态/错误/consent、生命周期动作、pinned、卸载二次确认与 purge_data、
 * 提供方/路由主用 PATCH、zip 原始字节上传（含请求头与 6013）、目录安装、官方包一键安装。
 * 全部 mock fetch，并断言请求方法、URL、body/headers。
 */

const FULL_DIGEST = 'abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890'

function envelopeResponse(data: unknown, code = 0, message = 'ok', status = 200): Response {
  return {
    status,
    json: async () => ({ code, message, data, trace_id: 't' }),
  } as unknown as Response
}

function makePlugin(
  id: string,
  contributes: Partial<PluginContributions> = {},
  extra: Partial<PluginInfo> = {},
): PluginInfo {
  return {
    id,
    name: id,
    version: '1.0.0',
    apiVersion: '1',
    status: 'active',
    enabled: true,
    activation: 'startup',
    origin: 'seed',
    pinned: false,
    consent_digest: null,
    consent: null,
    error: null,
    diagnostics: [],
    permissions: [],
    permission_labels: {},
    webBaseUrl: `/plugin-assets/${id}@1.0.0/`,
    entryUrl: `/plugin-assets/${id}@1.0.0/index.mjs`,
    webCssUrl: '',
    contributes: {
      nav: [],
      routes: [],
      settingsTabs: [],
      slots: [],
      capabilities: [],
      ...contributes,
    },
    ...extra,
  }
}

function makePayload(plugins: PluginInfo[], extra: Partial<PluginsPayload> = {}): PluginsPayload {
  return {
    revision: 3,
    root_claimed: false,
    profile: 'ops',
    safe_mode: false,
    route_overrides: {},
    preferred_providers: {},
    diagnostics: [],
    plugins,
    ...extra,
  }
}

function makePlugins(): PluginInfo[] {
  return [
    makePlugin(
      'apphub-services',
      {},
      {
        name: '服务和进程',
        version: '1.0.0',
        origin: 'seed',
        permissions: ['process.manage', 'fs.host-write'],
        permission_labels: {
          'process.manage': '可拉起/停止本机被管服务进程',
          'fs.host-write': '可写本机文件（插件私有目录）',
        },
      },
    ),
    makePlugin(
      'third-party',
      {},
      {
        name: '第三方演示',
        version: '0.2.0',
        status: 'pending_consent',
        enabled: true,
        origin: 'manual',
        permissions: ['fs.host-write'],
        permission_labels: { 'fs.host-write': '可写本机文件（插件私有目录）' },
        consent: {
          digest: FULL_DIGEST,
          id: 'third-party',
          version: '0.2.0',
          permissions: [
            { id: 'fs.host-write', label: '可写本机文件与插件私有目录' },
            { id: 'net.outbound', label: '可发起外部网络连接' },
          ],
          file_count: 12,
          has_python: true,
          source: 'manual',
          unverified: true,
        },
      },
    ),
    makePlugin(
      'broken',
      {},
      {
        name: '故障插件',
        version: '0.3.0',
        status: 'error',
        error: { code: 6032, message: 'register 超时', phase: 'register', locked: true },
      },
    ),
    makePlugin(
      'disabled-one',
      {},
      { name: '停用插件', version: '1.0.0', status: 'disabled', enabled: false },
    ),
    makePlugin(
      'inactive-one',
      {},
      { name: '按需插件', version: '1.0.0', status: 'inactive', activation: 'on-demand' },
    ),
    makePlugin(
      'apphub-events',
      {
        routes: [
          {
            pluginId: 'apphub-events',
            path: '/events',
            mountPath: '/events',
            title: '事件',
            mode: 'component',
            componentExport: 'default',
            effective: false,
            entryUrl: '/plugin-assets/apphub-events@1.0.0/index.mjs',
          },
        ],
      },
      { name: '事件日志' },
    ),
    makePlugin(
      'alt-events',
      {
        routes: [
          {
            pluginId: 'alt-events',
            path: '/events',
            mountPath: '/events',
            title: '替代事件页',
            mode: 'component',
            componentExport: 'AltEvents',
            replaces: '/events',
            effective: true,
            entryUrl: '/plugin-assets/alt-events@1.0.0/index.mjs',
          },
        ],
      },
      { name: '替代事件' },
    ),
  ]
}

interface RecordedCall {
  url: string
  method: string
  headers: Record<string, string>
  body: any
  rawBody: BodyInit | null | undefined
}

const calls: RecordedCall[] = []
let payload: PluginsPayload
let available: any[]
let actionError: { url: string; code: number; message: string } | null = null
let uploadError: { status?: number; code?: number; message?: string } | null = null

function installFetchMock(): void {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: unknown, init: RequestInit = {}) => {
      const url = String(input)
      const method = String(init.method ?? 'GET').toUpperCase()
      const headers = Object.fromEntries(
        Object.entries((init.headers ?? {}) as Record<string, string>),
      ) as Record<string, string>
      let parsedBody: any
      if (typeof init.body === 'string') {
        try {
          parsedBody = JSON.parse(init.body)
        } catch {
          parsedBody = init.body
        }
      }
      calls.push({ url, method, headers, body: parsedBody, rawBody: init.body as BodyInit | null | undefined })

      if (actionError && url === actionError.url) {
        return envelopeResponse(null, actionError.code, actionError.message)
      }

      if (url.startsWith('/api/plugins/available')) {
        return envelopeResponse(available)
      }

      if (url.startsWith('/api/plugins/install')) {
        const contentType = String(headers['Content-Type'] ?? headers['content-type'] ?? '')
        if (contentType.includes('application/octet-stream')) {
          if (uploadError) {
            return envelopeResponse(
              null,
              uploadError.code ?? 0,
              uploadError.message ?? 'error',
              uploadError.status ?? 200,
            )
          }
          return envelopeResponse({ installed: true, pluginId: 'uploaded-plugin' })
        }
        return envelopeResponse({ installed: true })
      }

      if (url.startsWith('/api/plugins/') && method === 'PATCH') {
        const pluginId = decodeURIComponent(url.split('/')[3] ?? '')
        const body = parsedBody ?? {}
        if ('pinned' in body) {
          payload = {
            ...payload,
            plugins: payload.plugins.map((item) =>
              item.id === pluginId ? { ...item, pinned: Boolean(body.pinned) } : item,
            ),
          }
        }
        if ('preferred_providers' in body && body.preferred_providers) {
          payload = { ...payload, preferred_providers: body.preferred_providers }
        }
        if ('route_overrides' in body && body.route_overrides) {
          payload = { ...payload, route_overrides: body.route_overrides }
        }
        return envelopeResponse(payload)
      }

      if (url.startsWith('/api/plugins/') && method === 'DELETE') {
        return envelopeResponse({ uninstalled: true })
      }

      if (url.startsWith('/api/plugins/') && method === 'POST') {
        return envelopeResponse({ ok: true })
      }

      if (url.startsWith('/api/plugins') && method === 'GET') {
        return envelopeResponse(payload)
      }

      return envelopeResponse({})
    }),
  )
}

async function mountTab() {
  const wrapper = mount(PluginManagerTab)
  await flushPromises()
  await flushPromises()
  return wrapper
}

function row(wrapper: ReturnType<typeof mount>, pluginId: string) {
  const found = wrapper.find(`.pm-plugin[data-plugin-id="${pluginId}"]`)
  expect(found.exists(), `没有找到插件行 ${pluginId}`).toBe(true)
  return found
}

function findButton(root: ReturnType<typeof mount> | ReturnType<typeof row>, text: string) {
  return root.findAll('button').find((item) => item.text().includes(text))
}

async function clickButton(
  root: ReturnType<typeof mount> | ReturnType<typeof row>,
  text: string,
): Promise<void> {
  const button = findButton(root, text)
  expect(button, `没有找到「${text}」按钮`).toBeTruthy()
  await button!.trigger('click')
  await flushPromises()
  await flushPromises()
}

function toasts(kind: 'error' | 'warning' | 'success' | 'info'): string[] {
  return vi.mocked(ElMessage[kind]).mock.calls.map((call) => String(call[0]))
}

beforeEach(() => {
  __resetShellStoreForTests()
  apiStatus.backendDown = false
  apiStatus.unauthorized = false
  window.localStorage.clear()
  calls.length = 0
  actionError = null
  uploadError = null
  payload = makePayload(makePlugins(), {
    diagnostics: [
      { code: 6030, message: '路由 /events 由 alt-events 主用', plugin_id: 'apphub-events', path: '/events' },
      { code: 6033, message: '插件清单有一条警告', plugin_id: 'broken' },
    ],
    preferred_providers: { 'apphub.event-log': 'alt-events' },
    route_overrides: { '/events': 'alt-events' },
  })
  available = []
  installFetchMock()
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
})

afterEach(() => {
  __resetShellStoreForTests()
  vi.unstubAllGlobals()
})

describe('PluginManagerTab：列表、状态与诊断', () => {
  it('展示顶栏说明、profile/safe_mode/revision、壳诊断与每个插件的状态/错误/consent/权限', async () => {
    const wrapper = await mountTab()
    const text = wrapper.text()

    expect(text).toContain('插件管理')
    expect(text).toContain('同进程')
    expect(text).toContain('安全模式')
    expect(text).toContain('Profile：ops')
    expect(text).toContain('安全模式：关闭')
    expect(text).toContain('插件修订：r3')
    expect(text).toContain('壳诊断日志（2 条）')
    expect(text).toContain('路由 /events 由 alt-events 主用')
    expect(text).toContain('6030')
    expect(text).toContain('插件清单有一条警告')

    const services = row(wrapper, 'apphub-services').text()
    expect(services).toContain('服务和进程')
    expect(services).toContain('apphub-services')
    expect(services).toContain('v1.0.0')
    expect(services).toContain('运行中')
    expect(services).toContain('来源：seed')
    expect(services).toContain('可拉起/停止本机被管服务进程')

    const third = row(wrapper, 'third-party')
    expect(third.text()).toContain('待确认')
    expect(third.text()).toContain(FULL_DIGEST.slice(0, 12))
    expect(third.text()).toContain('文件数 12')
    expect(third.text()).toContain('含 Python：是')
    expect(third.text()).toContain('来源：manual')
    expect(third.text()).toContain('未经官方校验')
    expect(third.text()).toContain('可写本机文件与插件私有目录')
    expect(third.text()).toContain('可发起外部网络连接')
    expect(findButton(third, '确认并启用')).toBeTruthy()

    const broken = row(wrapper, 'broken').text()
    expect(broken).toContain('错误')
    expect(broken).toContain('register 超时')
    expect(broken).toContain('code 6032')
    expect(broken).toContain('阶段 register')
    expect(broken).toContain('已锁定')

    const disabled = row(wrapper, 'disabled-one')
    expect(disabled.text()).toContain('已禁用')
    expect(findButton(disabled, '启用')).toBeTruthy()
    expect(findButton(disabled, '禁用')).toBeFalsy()

    const inactive = row(wrapper, 'inactive-one')
    expect(inactive.text()).toContain('未激活')
    expect(findButton(inactive, '立即激活')).toBeTruthy()

    const providerSelect = wrapper.find('select[aria-label="主用提供方 apphub.event-log"]')
    expect((providerSelect.element as HTMLSelectElement).value).toBe('alt-events')
    const routeSelect = wrapper.find('select[aria-label="路由主用 /events"]')
    expect((routeSelect.element as HTMLSelectElement).value).toBe('alt-events')
    wrapper.unmount()
  })

  it('安全模式开启时给出醒目提示，仍显示诊断', async () => {
    payload = makePayload(makePlugins(), {
      safe_mode: true,
      diagnostics: [{ code: 6031, message: '安全模式跳过了 5 个插件' }],
    })
    const wrapper = await mountTab()
    expect(wrapper.find('.pm-safe-mode').exists()).toBe(true)
    expect(wrapper.text()).toContain('安全模式已开启')
    expect(wrapper.text()).toContain('6031')
    wrapper.unmount()
  })
})

describe('PluginManagerTab：consent 与生命周期动作', () => {
  it('确认并启用：POST /api/plugins/{id}/consent 带完整 digest 与 confirm:true', async () => {
    const wrapper = await mountTab()
    await clickButton(row(wrapper, 'third-party'), '确认并启用')

    const call = calls.find((item) => item.url === '/api/plugins/third-party/consent')
    expect(call).toBeTruthy()
    expect(call!.method).toBe('POST')
    expect(call!.body).toEqual({ digest: FULL_DIGEST, confirm: true })
    expect(toasts('success').some((text) => text.includes('已确认并启用'))).toBe(true)
    expect(
      calls.filter((item) => item.method === 'GET' && item.url === '/api/plugins').length,
    ).toBeGreaterThanOrEqual(2)
    wrapper.unmount()
  })

  it('启用/禁用/重载/立即激活分别调用对应 POST 端点', async () => {
    const wrapper = await mountTab()

    await clickButton(row(wrapper, 'disabled-one'), '启用')
    expect(calls.some((item) => item.method === 'POST' && item.url === '/api/plugins/disabled-one/enable')).toBe(true)

    await clickButton(row(wrapper, 'apphub-services'), '禁用')
    expect(calls.some((item) => item.method === 'POST' && item.url === '/api/plugins/apphub-services/disable')).toBe(true)

    await clickButton(row(wrapper, 'apphub-services'), '重载')
    expect(calls.some((item) => item.method === 'POST' && item.url === '/api/plugins/apphub-services/reload')).toBe(true)

    await clickButton(row(wrapper, 'inactive-one'), '立即激活')
    expect(
      calls.some((item) => item.method === 'POST' && item.url === '/api/plugins/inactive-one/ensure-active'),
    ).toBe(true)
    wrapper.unmount()
  })

  it('禁用失败 6034：toast 原样显示占用原因与错误码', async () => {
    actionError = {
      url: '/api/plugins/apphub-services/disable',
      code: 6034,
      message: '插件 apphub-services 仍有活跃租约或被其他已启用插件依赖',
    }
    const wrapper = await mountTab()
    await clickButton(row(wrapper, 'apphub-services'), '禁用')

    const errors = toasts('error').join('\n')
    expect(errors).toContain('活跃租约')
    expect(errors).toContain('6034')
    wrapper.unmount()
  })

  it('固定/取消固定：PATCH /api/plugins/{id} {pinned}，成功后状态与按钮同步', async () => {
    const wrapper = await mountTab()
    await clickButton(row(wrapper, 'apphub-services'), '固定')

    let patch = calls.find((item) => item.method === 'PATCH' && item.url === '/api/plugins/apphub-services')
    expect(patch).toBeTruthy()
    expect(patch!.body).toEqual({ pinned: true })
    expect(row(wrapper, 'apphub-services').text()).toContain('已固定')
    expect(findButton(row(wrapper, 'apphub-services'), '取消固定')).toBeTruthy()

    await clickButton(row(wrapper, 'apphub-services'), '取消固定')
    patch = calls.filter((item) => item.method === 'PATCH' && item.url === '/api/plugins/apphub-services').pop()
    expect(patch!.body).toEqual({ pinned: false })
    wrapper.unmount()
  })

  it('卸载：二次确认后 DELETE ?confirm=true&purge_data=true；第二问取消则保留数据', async () => {
    const wrapper = await mountTab()

    await clickButton(row(wrapper, 'apphub-services'), '卸载')
    const deleted = calls.find((item) => item.method === 'DELETE' && item.url.startsWith('/api/plugins/apphub-services'))
    expect(deleted).toBeTruthy()
    expect(deleted!.url).toBe('/api/plugins/apphub-services?confirm=true&purge_data=true')
    expect(ElMessageBox.confirm).toHaveBeenCalledTimes(2)

    calls.length = 0
    vi.mocked(ElMessageBox.confirm)
      .mockResolvedValueOnce(undefined as never)
      .mockRejectedValueOnce(new Error('保留数据'))
    await clickButton(row(wrapper, 'apphub-services'), '卸载')
    const kept = calls.find((item) => item.method === 'DELETE' && item.url.startsWith('/api/plugins/apphub-services'))
    expect(kept).toBeTruthy()
    expect(kept!.url).toBe('/api/plugins/apphub-services?confirm=true&purge_data=false')
    wrapper.unmount()
  })

  it('卸载第一个确认取消：不发 DELETE 请求', async () => {
    vi.mocked(ElMessageBox.confirm).mockRejectedValueOnce(new Error('cancel'))
    const wrapper = await mountTab()
    await clickButton(row(wrapper, 'apphub-services'), '卸载')
    expect(calls.some((item) => item.method === 'DELETE')).toBe(false)
    wrapper.unmount()
  })
})

describe('PluginManagerTab：提供方与路由主用', () => {
  it('保存 preferred_providers 对首个 active 插件 PATCH 完整映射', async () => {
    const wrapper = await mountTab()
    const select = wrapper.find('select[aria-label="主用提供方 apphub.event-log"]')
    await select.setValue('apphub-services')
    await clickButton(wrapper, '保存提供方选择')

    const patch = calls.find((item) => item.method === 'PATCH' && item.url === '/api/plugins/apphub-services')
    expect(patch).toBeTruthy()
    expect(patch!.body).toEqual({
      preferred_providers: { 'apphub.event-log': 'apphub-services' },
    })
    expect(toasts('success').some((text) => text.includes('主用提供方'))).toBe(true)
    wrapper.unmount()
  })

  it('保存 route_overrides 下拉为「默认」时发送空映射（完整覆盖）', async () => {
    const wrapper = await mountTab()
    const select = wrapper.find('select[aria-label="路由主用 /events"]')
    await select.setValue('')
    await clickButton(wrapper, '保存路由主用')

    // 最后一个 PATCH 是路由保存（前一个可能是 provider 或其他）。
    const patches = calls.filter(
      (item) => item.method === 'PATCH' && item.url === '/api/plugins/apphub-services',
    )
    expect(patches.length).toBeGreaterThanOrEqual(1)
    const last = patches[patches.length - 1]
    expect(last.body).toEqual({ route_overrides: {} })
    expect(toasts('success').some((text) => text.includes('路由主用'))).toBe(true)
    wrapper.unmount()
  })
})

describe('PluginManagerTab：安装插件', () => {
  it('zip 原始字节上传：POST /api/plugins/install?enable=true，带 Content-Type/X-Filename/Token，body 为文件', async () => {
    window.localStorage.setItem('as.apphub.token', 'tok-123')
    const wrapper = await mountTab()
    const file = new File([new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x01])], '演示 插件.zip', {
      type: 'application/zip',
    })
    const input = wrapper.find('input[type="file"]')
    expect(input.attributes('accept')).toBe('.zip')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await flushPromises()

    await clickButton(wrapper, '上传并安装')

    const upload = calls.find(
      (item) => item.method === 'POST' && item.url === '/api/plugins/install?enable=true',
    )
    expect(upload).toBeTruthy()
    expect(upload!.headers['Content-Type']).toBe('application/octet-stream')
    expect(upload!.headers['X-Filename']).toBe(encodeURIComponent('演示 插件.zip'))
    expect(upload!.headers['X-Package-Filename']).toBe(encodeURIComponent('演示 插件.zip'))
    expect(upload!.headers['X-AppHub-Token']).toBe('tok-123')
    expect(upload!.rawBody).toBe(file)
    expect(toasts('success').some((text) => text.includes('已安装插件包'))).toBe(true)
    expect(
      calls.filter((item) => item.method === 'GET' && item.url === '/api/plugins').length,
    ).toBeGreaterThanOrEqual(2)
    wrapper.unmount()
  })

  it('zip 上传返回 6013：提示未授权并置 apiStatus.unauthorized', async () => {
    uploadError = { status: 200, code: 6013, message: '未授权：缺少访问令牌' }
    const wrapper = await mountTab()
    const file = new File([new Uint8Array([1, 2, 3])], 'bad.zip', { type: 'application/zip' })
    const input = wrapper.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await flushPromises()

    await clickButton(wrapper, '上传并安装')
    expect(toasts('error').some((text) => text.includes('未授权'))).toBe(true)
    expect(apiStatus.unauthorized).toBe(true)
    wrapper.unmount()
  })

  it('从本地目录安装：query 与 body 都带 enable 开关', async () => {
    const wrapper = await mountTab()
    await wrapper.find('input[aria-label="插件目录绝对路径"]').setValue('/abs/plugins/demo@1.0.0')
    await wrapper.find('.pm-dir-enable').setValue(false)
    await clickButton(wrapper, '从目录安装')

    const call = calls.find((item) => item.method === 'POST' && item.url.startsWith('/api/plugins/install?'))
    expect(call).toBeTruthy()
    expect(call!.url).toBe('/api/plugins/install?enable=false')
    expect(call!.body).toEqual({ dir_path: '/abs/plugins/demo@1.0.0', enable: false })
    expect(toasts('success').some((text) => text.includes('已从本地目录安装插件'))).toBe(true)
    wrapper.unmount()
  })

  it('官方本地包：渲染列表与已安装状态，一键安装 POST {package_id} 并刷新', async () => {
    available = [
      {
        id: 'apphub-notes',
        name: '笔记',
        version: '1.0.0',
        packageId: 'apphub-notes@1.0.0',
        description: '本地笔记本与附件',
        installed: false,
      },
      {
        id: 'apphub-events',
        name: '事件日志',
        version: '1.0.0',
        packageId: 'apphub-events@1.0.0',
        installed: true,
      },
    ]
    const wrapper = await mountTab()

    const cards = wrapper.findAll('.pm-available-card')
    expect(cards).toHaveLength(2)
    expect(cards[0].text()).toContain('笔记')
    expect(cards[0].text()).toContain('v1.0.0')
    expect(cards[1].text()).toContain('事件日志')
    expect(findButton(cards[1], '已安装')).toBeTruthy()
    expect(findButton(cards[1], '已安装')!.attributes('disabled')).toBeDefined()

    const beforeAvailable = calls.filter((item) => item.url.startsWith('/api/plugins/available')).length
    await clickButton(cards[0], '一键安装')

    const call = calls.find((item) => item.method === 'POST' && item.url === '/api/plugins/install')
    expect(call).toBeTruthy()
    expect(call!.body).toEqual({ package_id: 'apphub-notes@1.0.0' })
    expect(toasts('success').some((text) => text.includes('已安装 笔记'))).toBe(true)
    expect(
      calls.filter((item) => item.url.startsWith('/api/plugins/available')).length,
    ).toBeGreaterThan(beforeAvailable)
    wrapper.unmount()
  })
})
