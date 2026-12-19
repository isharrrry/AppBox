import { mount, flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import Settings from '@/screens/Settings.vue'
import { router } from '@/router'
import { __resetShellStoreForTests, refreshPlugins } from '@/store/shell'
import { apiStatus } from '@/api/http'
import type { ConsoleSettings, ConsoleSettingsSaved } from '@/api/settings'
import type { PluginContributions, PluginInfo, PluginsPayload } from '@/plugin-sdk/types'

/**
 * 壳设置页测试：
 * - Settings.vue Tab 容器（?tab= 同步、非法回退、v-show 保活、插件 Tab 消失提示）；
 * - GeneralTab（读取回填、只提交改动、令牌三态、非回环提示、restart_required）；
 * - 插件设置 Tab（PluginView 渲染、on-demand 先 ensure-active、失败去插件管理）
 *   与只有 schema 时的 SchemaSettingsForm（保存/fingerprint/6035/恢复默认）。
 */

function envelopeResponse(data: unknown, code = 0, message = 'ok'): Response {
  return {
    status: 200,
    json: async () => ({ code, message, data, trace_id: 't' }),
  } as unknown as Response
}

function makeConsoleSettings(patch: Partial<ConsoleSettings> = {}): ConsoleSettings {
  return {
    token_set: true,
    token_hint: 'li****',
    bind_host: '127.0.0.1',
    bind_port: 5100,
    tick_interval_s: null,
    app_title: '部署中枢',
    app_subtitle: 'apphub',
    logo: '',
    log_keep_days: 7,
    port_labels: [],
    port_labels_default: true,
    process_labels: [],
    process_labels_default: true,
    loopback_only: true,
    ...patch,
  }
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
    revision: 1,
    root_claimed: false,
    profile: 'bare',
    safe_mode: false,
    route_overrides: {},
    preferred_providers: {},
    diagnostics: [],
    plugins,
    ...extra,
  }
}

function demoPlugin(): PluginInfo {
  return makePlugin(
    'demo',
    {
      settingsTabs: [
        {
          pluginId: 'demo',
          id: 'demo',
          title: '演示设置',
          icon: 'gear',
          order: 20,
          mode: 'component',
          componentExport: 'Settings',
          entryUrl: '/plugin-assets/demo@1.0.0/settings.mjs',
        },
      ],
    },
    { name: '演示插件', version: '1.2.3' },
  )
}

function lazyPlugin(): PluginInfo {
  return makePlugin(
    'lazy',
    {
      settingsTabs: [
        {
          pluginId: 'lazy',
          id: 'lazy',
          title: '按需插件',
          icon: 'clock',
          order: 30,
          mode: 'component',
          componentExport: 'Settings',
          entryUrl: '/plugin-assets/lazy@1.0.0/settings.mjs',
        },
      ],
    },
    { name: '按需插件', status: 'inactive', activation: 'on-demand' },
  )
}

const SCHEMA_FIELDS = {
  name: { type: 'string', label: '名称', default: 'abc', maxLength: 20 },
  count: { type: 'integer', label: '数量', default: 2, min: 1, max: 10 },
  flag: { type: 'boolean', label: '开关', default: true },
  mode: { type: 'select', label: '模式', default: 'b', options: ['a', 'b'] },
  secret_token: { type: 'secret', label: '密钥', default: '' },
  extra: { type: 'object', label: '扩展', default: { a: 1 } },
  tags: { type: 'array', label: '标签', default: ['x'] },
}

function schemaPlugin(): PluginInfo {
  return makePlugin(
    'schemaplug',
    {
      settingsTabs: [
        {
          pluginId: 'schemaplug',
          id: 'schemaplug',
          title: 'Schema 插件',
          icon: 'gear',
          order: 40,
          mode: 'component',
          componentExport: '',
          entryUrl: '',
          schema: { fields: SCHEMA_FIELDS },
        },
      ],
    },
    { name: 'Schema 插件', version: '2.0.0' },
  )
}

interface RecordedCall {
  url: string
  method: string
  body: any
}

const calls: RecordedCall[] = []
let payload: PluginsPayload
let consoleSettingsResponse: ConsoleSettings
let schemaGetData: Record<string, any>
let authStatusCalls = 0

let consolePutOverride: ((patch: any) => Response) | null = null
let ensureHook: ((url: string) => Promise<Response>) | null = null
let schemaPutHook: ((body: any) => Promise<Response>) | null = null
let loader: ReturnType<typeof vi.fn>

function installFetchMock(): void {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: unknown, init: RequestInit = {}) => {
      const url = String(input)
      const method = String(init.method ?? 'GET').toUpperCase()
      let parsedBody: any
      if (typeof init.body === 'string') {
        try {
          parsedBody = JSON.parse(init.body)
        } catch {
          parsedBody = init.body
        }
      }
      calls.push({ url, method, body: parsedBody })

      if (url.startsWith('/api/auth/status')) {
        authStatusCalls += 1
        return envelopeResponse({ required: false })
      }
      if (url.startsWith('/api/auth/login')) return envelopeResponse({ ok: true })
      if (url.startsWith('/api/console/settings')) {
        if (method === 'PUT') {
          const patch = parsedBody ?? {}
          if (consolePutOverride) return consolePutOverride(patch)
          const next: ConsoleSettingsSaved = {
            ...consoleSettingsResponse,
            ...patch,
            restart_required:
              (patch.bind_host !== undefined && patch.bind_host !== consoleSettingsResponse.bind_host) ||
              (patch.bind_port !== undefined && patch.bind_port !== consoleSettingsResponse.bind_port),
          }
          if ('token' in patch) {
            next.token_set = Boolean(patch.token)
            next.token_hint = patch.token ? `${String(patch.token).slice(0, 2)}****` : ''
          }
          next.loopback_only = ['127.0.0.1', 'localhost', '::1'].includes(String(next.bind_host))
          consoleSettingsResponse = next
          return envelopeResponse(next)
        }
        return envelopeResponse(consoleSettingsResponse)
      }
      if (url.startsWith('/api/plugins/available')) return envelopeResponse([])
      if (url.includes('/ensure-active') && method === 'POST') {
        if (ensureHook) return await ensureHook(url)
        payload = makePayload(
          payload.plugins.map((item) => (item.id === 'lazy' ? { ...item, status: 'active' } : item)),
          { ...payload, revision: payload.revision + 1 },
        )
        return envelopeResponse({ id: 'lazy', status: 'active' })
      }
      if (url.startsWith('/api/plugins/') && url.includes('/settings')) {
        if (method === 'GET') return envelopeResponse(schemaGetData)
        if (method === 'PUT') {
          if (schemaPutHook) return await schemaPutHook(parsedBody)
          const patch = parsedBody?.patch ?? {}
          const values = { ...(schemaGetData.values ?? {}), ...patch }
          schemaGetData = {
            ...schemaGetData,
            revision: Number(schemaGetData.revision ?? 0) + 1,
            fingerprint: 'fp-2',
            values,
          }
          return envelopeResponse(schemaGetData)
        }
      }
      if (url.startsWith('/api/plugins')) {
        if (method === 'GET') return envelopeResponse(payload)
        return envelopeResponse({})
      }
      return envelopeResponse({})
    }),
  )
}

function installLoader(): void {
  loader = vi.fn(async (url: string) => {
    if (url.includes('lazy')) {
      return {
        Settings: defineComponent({
          name: 'LazySettingsStub',
          setup: () => () => h('div', { class: 'lazy-settings' }, '按需插件设置面板'),
        }),
      }
    }
    return {
      Settings: defineComponent({
        name: 'DemoSettingsStub',
        setup() {
          const draft = ref('')
          return () =>
            h('div', { class: 'demo-settings' }, [
              h('input', {
                class: 'demo-draft-input',
                value: draft.value,
                onInput: (event: Event) => {
                  draft.value = (event.target as HTMLInputElement).value
                },
              }),
              h('span', { class: 'demo-settings-url' }, url),
            ])
        },
      }),
    }
  })
  vi.stubGlobal('__APPHUB_PLUGIN_LOADER__', loader)
}

async function mountAt(path: string) {
  await router.replace(path)
  await router.isReady()
  const wrapper = mount(Settings, { global: { plugins: [router] } })
  await flushPromises()
  await flushPromises()
  return wrapper
}

function findButton(wrapper: ReturnType<typeof mount>, text: string) {
  return wrapper.findAll('button').find((item) => item.text().includes(text))
}

async function clickButton(wrapper: ReturnType<typeof mount>, text: string): Promise<void> {
  const button = findButton(wrapper, text)
  expect(button, `没有找到「${text}」按钮`).toBeTruthy()
  await button!.trigger('click')
  await flushPromises()
  await flushPromises()
}

function toasts(kind: 'error' | 'warning' | 'success' | 'info'): string[] {
  return vi.mocked(ElMessage[kind]).mock.calls.map((call) => String(call[0]))
}

function putCalls(): RecordedCall[] {
  return calls.filter((call) => call.url.startsWith('/api/console/settings') && call.method === 'PUT')
}

beforeEach(async () => {
  __resetShellStoreForTests()
  apiStatus.backendDown = false
  apiStatus.unauthorized = false
  window.localStorage.clear()
  document.body.className = ''
  calls.length = 0
  authStatusCalls = 0
  consolePutOverride = null
  ensureHook = null
  schemaPutHook = null
  consoleSettingsResponse = makeConsoleSettings()
  schemaGetData = {
    pluginId: 'schemaplug',
    revision: 0,
    fingerprint: 'fp-1',
    values: {
      name: 'abc',
      count: 2,
      flag: true,
      mode: 'b',
      extra: { a: 1 },
      tags: ['x'],
    },
    secrets: { secret_token: true },
  }
  payload = makePayload([demoPlugin(), lazyPlugin(), schemaPlugin()])
  installFetchMock()
  installLoader()
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)

  await refreshPlugins()
  calls.length = 0
  authStatusCalls = 0
})

afterEach(() => {
  __resetShellStoreForTests()
  vi.unstubAllGlobals()
  document.head.querySelectorAll('link[data-plugin-css]').forEach((node) => node.remove())
})

describe('Settings：Tab 容器与 ?tab= 同步', () => {
  it('渲染固定 Tab 与插件 Tab，默认通用 Tab 读取控制台设置并回填', async () => {
    const wrapper = await mountAt('/settings?tab=general')

    const labels = wrapper.findAll('.settings-tab').map((item) => item.text())
    expect(labels).toEqual(['通用与访问', '插件管理', '演示设置', '按需插件', 'Schema 插件'])
    expect(wrapper.find('.page-title').text()).toBe('设置')

    const bindHost = wrapper.find('input[aria-label="绑定地址"]').element as HTMLInputElement
    const bindPort = wrapper.find('input[aria-label="绑定端口"]').element as HTMLInputElement
    const token = wrapper.find('input[aria-label="访问令牌"]').element as HTMLInputElement
    expect(bindHost.value).toBe('127.0.0.1')
    expect(bindPort.value).toBe('5100')
    expect(token.value).toBe('')
    expect(token.type).toBe('password')
    expect(wrapper.text()).toContain('li****')
    expect(wrapper.text()).toContain('127.0.0.1:5100')
    wrapper.unmount()
  })

  it('非法 ?tab= 回退 general 并规范化 query；点击 Tab 同步 ?tab=', async () => {
    const wrapper = await mountAt('/settings?tab=no-such')
    expect(wrapper.find('.settings-tab.is-active').text()).toContain('通用与访问')
    expect(router.currentRoute.value.query.tab).toBe('general')
    expect(wrapper.find('[data-tab-panel="general"]').isVisible()).toBe(true)

    await clickButton(wrapper, '插件管理')
    expect(router.currentRoute.value.query.tab).toBe('plugin-manager')
    expect(wrapper.find('[data-tab-panel="plugin-manager"]').isVisible()).toBe(true)

    await clickButton(wrapper, '通用与访问')
    expect(router.currentRoute.value.query.tab).toBe('general')
    expect(wrapper.find('[data-tab-panel="general"]').isVisible()).toBe(true)
    wrapper.unmount()
  })

  it('切换 Tab 用 v-show 保持挂载，未保存的输入不丢', async () => {
    const wrapper = await mountAt('/settings?tab=general')
    await wrapper.find('input[aria-label="绑定地址"]').setValue('127.0.0.2')

    await clickButton(wrapper, '插件管理')
    expect(wrapper.find('[data-tab-panel="general"]').isVisible()).toBe(false)

    await clickButton(wrapper, '通用与访问')
    const input = wrapper.find('input[aria-label="绑定地址"]').element as HTMLInputElement
    expect(input.value).toBe('127.0.0.2')
    wrapper.unmount()
  })
})

describe('Settings：插件设置 Tab', () => {
  it('渲染 PluginView 并加载插件设置组件；切走再切回保持组件实例', async () => {
    const wrapper = await mountAt('/settings?tab=demo')

    expect(loader).toHaveBeenCalledWith('/plugin-assets/demo@1.0.0/settings.mjs')
    expect(wrapper.find('.demo-settings').exists()).toBe(true)
    expect(wrapper.find('.demo-settings-url').text()).toBe('/plugin-assets/demo@1.0.0/settings.mjs')

    // 未访问过的通用 Tab 不挂载：按需挂载，不提前打 /api/console/settings。
    expect(wrapper.find('input[aria-label="绑定地址"]').exists()).toBe(false)
    const draftInput = wrapper.find('.demo-draft-input')
    await draftInput.setValue('未保存草稿')

    await clickButton(wrapper, '通用与访问')
    await clickButton(wrapper, '演示设置')

    const again = wrapper.find('.demo-draft-input').element as HTMLInputElement
    expect(again.value).toBe('未保存草稿')
    wrapper.unmount()
  })

  it('插件被禁用导致当前 Tab 消失：自动回退 general 并提示配置已保留', async () => {
    const wrapper = await mountAt('/settings?tab=demo')
    expect(wrapper.find('.demo-settings').exists()).toBe(true)

    payload = makePayload(
      [
        { ...demoPlugin(), status: 'disabled', enabled: false, contributes: { ...demoPlugin().contributes, settingsTabs: [] } },
        lazyPlugin(),
        schemaPlugin(),
      ],
      { revision: payload.revision + 1 },
    )
    await refreshPlugins()
    await flushPromises()
    await flushPromises()

    expect(router.currentRoute.value.query.tab).toBe('general')
    expect(wrapper.find('[data-tab-panel="general"]').isVisible()).toBe(true)
    expect(wrapper.text()).toContain('访问与监听')
    expect(toasts('info').some((text) => text.includes('收起') && text.includes('配置已保留'))).toBe(true)
    wrapper.unmount()
  })

  it('on-demand 未激活插件：先显示按需激活中…，POST ensure-active 成功后渲染', async () => {
    let release!: () => void
    const gate = new Promise<void>((resolve) => {
      release = resolve
    })
    ensureHook = async () => {
      await gate
      payload = makePayload(
        payload.plugins.map((item) => (item.id === 'lazy' ? { ...item, status: 'active' } : item)),
        { ...payload, revision: payload.revision + 1 },
      )
      return envelopeResponse({ id: 'lazy', status: 'active' })
    }

    const wrapper = await mountAt('/settings?tab=lazy')
    expect(wrapper.text()).toContain('该插件按需激活中…')
    expect(wrapper.find('.lazy-settings').exists()).toBe(false)
    const ensureCalls = calls.filter((call) => call.url === '/api/plugins/lazy/ensure-active' && call.method === 'POST')
    expect(ensureCalls).toHaveLength(1)

    release()
    await flushPromises()
    await flushPromises()

    expect(wrapper.find('.lazy-settings').exists()).toBe(true)
    expect(wrapper.find('.lazy-settings').text()).toContain('按需插件设置面板')
    wrapper.unmount()
  })

  it('on-demand 激活失败：显示失败原因与「去插件管理处理」，点击切到插件管理 Tab', async () => {
    ensureHook = async () => envelopeResponse(null, 6029, '插件已锁定，请先重载')
    const wrapper = await mountAt('/settings?tab=lazy')

    expect(wrapper.text()).toContain('插件已锁定，请先重载')
    expect(wrapper.text()).toContain('6029')
    const goManager = wrapper.find('.settings-tab-go-manager')
    expect(goManager.exists()).toBe(true)

    await goManager.trigger('click')
    await flushPromises()
    await flushPromises()

    expect(router.currentRoute.value.query.tab).toBe('plugin-manager')
    expect(wrapper.find('[data-tab-panel="plugin-manager"]').isVisible()).toBe(true)
    wrapper.unmount()
  })
})

describe('GeneralTab：访问与监听', () => {
  it('只改绑定端口：只 PUT 改动字段；令牌留空不提交；保存后刷新 auth 状态', async () => {
    const wrapper = await mountAt('/settings?tab=general')
    await wrapper.find('input[aria-label="绑定端口"]').setValue('5101')
    await clickButton(wrapper, '保存')

    expect(putCalls()).toHaveLength(1)
    expect(putCalls()[0].body).toEqual({ bind_port: 5101 })
    expect(toasts('success').some((text) => text.includes('已保存'))).toBe(true)
    expect(authStatusCalls).toBeGreaterThanOrEqual(1)
    wrapper.unmount()
  })

  it('没有改动点保存：不发请求，提示没有需要保存的改动；令牌过短先拦下', async () => {
    const wrapper = await mountAt('/settings?tab=general')
    await clickButton(wrapper, '保存')
    expect(putCalls()).toHaveLength(0)
    expect(toasts('info').some((text) => text.includes('没有需要保存的改动'))).toBe(true)

    await wrapper.find('input[aria-label="访问令牌"]').setValue('abc')
    await clickButton(wrapper, '保存')
    expect(putCalls()).toHaveLength(0)
    expect(toasts('warning').some((text) => text.includes('至少 4 位'))).toBe(true)
    wrapper.unmount()
  })

  it('令牌三态：设置新令牌同步本机；清除令牌二次确认后只 PUT {token:""}', async () => {
    const wrapper = await mountAt('/settings?tab=general')

    await wrapper.find('input[aria-label="访问令牌"]').setValue('newsecret')
    await clickButton(wrapper, '保存')
    expect(putCalls()[0].body).toEqual({ token: 'newsecret' })
    expect(window.localStorage.getItem('as.apphub.token')).toBe('newsecret')

    vi.mocked(ElMessageBox.confirm).mockRejectedValueOnce(new Error('cancel'))
    await clickButton(wrapper, '清除令牌')
    expect(putCalls()).toHaveLength(1)

    await clickButton(wrapper, '清除令牌')
    expect(putCalls()).toHaveLength(2)
    expect(putCalls()[1].body).toEqual({ token: '' })
    expect(window.localStorage.getItem('as.apphub.token')).toBeNull()
    expect(toasts('success').some((text) => text.includes('免鉴权'))).toBe(true)
    wrapper.unmount()
  })

  it('后端没有令牌时不显示清除按钮', async () => {
    consoleSettingsResponse = makeConsoleSettings({ token_set: false, token_hint: '' })
    const wrapper = await mountAt('/settings?tab=general')
    expect(findButton(wrapper, '清除令牌')).toBeFalsy()
    expect(wrapper.text()).toContain('当前没有令牌')
    wrapper.unmount()
  })

  it('非回环且无令牌：界面即时警告会拒绝保存，后端拒绝原因原样 toast', async () => {
    consoleSettingsResponse = makeConsoleSettings({ token_set: false, token_hint: '' })
    consolePutOverride = () =>
      envelopeResponse(null, 6010, '设置非法：绑定到 0.0.0.0 时必须设置访问令牌')
    const wrapper = await mountAt('/settings?tab=general')

    await wrapper.find('input[aria-label="绑定地址"]').setValue('0.0.0.0')
    await flushPromises()
    expect(wrapper.find('.set-warn').classes()).toContain('is-risky')
    expect(wrapper.text()).toContain('后端会拒绝保存')

    await clickButton(wrapper, '保存')
    expect(putCalls()).toHaveLength(1)
    expect(putCalls()[0].body).toEqual({ bind_host: '0.0.0.0' })
    expect(toasts('error').some((text) => text.includes('访问令牌'))).toBe(true)
    wrapper.unmount()
  })

  it('改绑定地址且 restart_required：warning 与内联提示都说明要重启后端', async () => {
    const wrapper = await mountAt('/settings?tab=general')
    await wrapper.find('input[aria-label="绑定地址"]').setValue('0.0.0.0')
    await flushPromises()
    expect(wrapper.find('.set-warn').classes()).not.toContain('is-risky')

    await clickButton(wrapper, '保存')
    expect(putCalls()[0].body).toEqual({ bind_host: '0.0.0.0' })
    expect(toasts('warning').some((text) => text.includes('重启'))).toBe(true)
    expect(wrapper.text()).toContain('需重启后端进程才生效')
    wrapper.unmount()
  })
})

describe('SchemaSettingsForm：只有 schema 的插件 Tab', () => {
  it('按字段类型渲染并按改动提交（带 fingerprint），secret 留空不改', async () => {
    const wrapper = await mountAt('/settings?tab=schemaplug')
    await flushPromises()

    expect(calls.some((call) => call.method === 'GET' && call.url === '/api/plugins/schemaplug/settings')).toBe(true)
    expect((wrapper.find('input[aria-label="名称"]').element as HTMLInputElement).value).toBe('abc')
    expect((wrapper.find('input[aria-label="数量"]').element as HTMLInputElement).value).toBe('2')
    expect((wrapper.find('input[aria-label="开关"]').element as HTMLInputElement).checked).toBe(true)
    expect((wrapper.find('select[aria-label="模式"]').element as HTMLSelectElement).value).toBe('b')
    expect((wrapper.find('input[aria-label="密钥"]').element as HTMLInputElement).value).toBe('')
    expect(wrapper.text()).toContain('已设置，留空表示不改')
    expect((wrapper.find('textarea[aria-label="扩展"]').element as HTMLTextAreaElement).value).toContain('"a": 1')

    await wrapper.find('input[aria-label="名称"]').setValue('xyz')
    await wrapper.find('input[aria-label="数量"]').setValue('5')
    await wrapper.find('input[aria-label="开关"]').setValue(false)
    await clickButton(wrapper, '保存')

    const put = calls.find((call) => call.method === 'PUT' && call.url === '/api/plugins/schemaplug/settings')
    expect(put).toBeTruthy()
    expect(put!.body).toEqual({
      patch: { name: 'xyz', count: 5, flag: false },
      fingerprint: 'fp-1',
    })
    expect(toasts('success').some((text) => text.includes('已保存插件设置'))).toBe(true)
    wrapper.unmount()
  })

  it('保存遇 6035：提示重新载入且不覆盖当前输入；点击重新载入后清除冲突', async () => {
    schemaPutHook = async () => envelopeResponse(null, 6035, '设置文件已被外部修改（指纹不符）')
    const wrapper = await mountAt('/settings?tab=schemaplug')

    await wrapper.find('input[aria-label="名称"]').setValue('local-edit')
    await clickButton(wrapper, '保存')

    expect(toasts('warning').some((text) => text.includes('重新载入') && text.includes('6035'))).toBe(true)
    expect(wrapper.find('.schema-conflict').exists()).toBe(true)
    expect((wrapper.find('input[aria-label="名称"]').element as HTMLInputElement).value).toBe('local-edit')

    await wrapper.find('.schema-conflict-reload').trigger('click')
    await flushPromises()
    await flushPromises()
    expect(wrapper.find('.schema-conflict').exists()).toBe(false)
    expect((wrapper.find('input[aria-label="名称"]').element as HTMLInputElement).value).toBe('abc')
    wrapper.unmount()
  })

  it('恢复默认：发送 schema 默认值（secret 字段不动）', async () => {
    const wrapper = await mountAt('/settings?tab=schemaplug')
    await wrapper.find('input[aria-label="名称"]').setValue('changed')
    await clickButton(wrapper, '恢复默认')

    const put = calls.find((call) => call.method === 'PUT' && call.url === '/api/plugins/schemaplug/settings')
    expect(put).toBeTruthy()
    expect(put!.body.patch).toEqual({
      name: 'abc',
      count: 2,
      flag: true,
      mode: 'b',
      extra: { a: 1 },
      tags: ['x'],
    })
    expect(put!.body.patch).not.toHaveProperty('secret_token')
    expect(put!.body.fingerprint).toBe('fp-1')
    expect(toasts('success').some((text) => text.includes('已恢复默认设置'))).toBe(true)
    wrapper.unmount()
  })

  it('对象字段 JSON 非法时前端先拦下，不发 PUT', async () => {
    const wrapper = await mountAt('/settings?tab=schemaplug')
    await wrapper.find('textarea[aria-label="扩展"]').setValue('{bad')
    await clickButton(wrapper, '保存')

    expect(calls.some((call) => call.method === 'PUT')).toBe(false)
    expect(toasts('warning').some((text) => text.includes('合法 JSON'))).toBe(true)
    wrapper.unmount()
  })
})
