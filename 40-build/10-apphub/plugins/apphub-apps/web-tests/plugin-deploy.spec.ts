import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox } from 'element-plus'
import Repositories from '../web-src/Repositories.vue'
import Apps from '../web-src/Apps.vue'
import type { CatalogItem, CatalogResult, RepositorySettings } from '../web-src/api/repositories'
import {
  getRepositorySettings,
  listRepositories,
  refreshRepositories,
} from '../web-src/api/repositories'
import type { TransferView } from '../web-src/api/transfers'
import { listTransfers, startDownload } from '../web-src/api/transfers'
import type { AppView, InstallView } from '../web-src/api/apps'
import { listApps, openApp } from '../web-src/api/apps'

/**
 * P7 前端交互闭环：
 * - 目录卡片「含插件」徽标；
 * - 下载确认弹窗默认勾选来自插件设置，确认后把 deploy_plugins 传给 startDownload；
 * - 传输行 / 安装卡片上的 plugin_deploy 状态摘要与「重试部署 / 确认并启用」按钮。
 */

vi.mock('../web-src/api/repositories', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/repositories')>()
  return {
    ...actual,
    getRepositorySettings: vi.fn(),
    listRepositories: vi.fn(),
    refreshRepositories: vi.fn(),
  }
})

vi.mock('../web-src/api/transfers', () => ({
  listTransfers: vi.fn(),
  startDownload: vi.fn(),
  pauseTransfer: vi.fn(),
  resumeTransfer: vi.fn(),
  cancelTransfer: vi.fn(),
  cleanupTransfer: vi.fn(),
  clearTransferHistory: vi.fn(),
}))

vi.mock('../web-src/api/apps', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/apps')>()
  return { ...actual, listApps: vi.fn(), openApp: vi.fn() }
})

function jsonResponse(data: unknown, code = 0, message = 'ok'): Response {
  return {
    status: 200,
    json: async () => ({ code, message, data, trace_id: 'test' }),
  } as unknown as Response
}

function makeSettings(patch: Partial<RepositorySettings> = {}): RepositorySettings {
  return {
    unlocked: true,
    sources: [
      {
        id: 'src-1',
        name: '内网源',
        url: 'http://127.0.0.1:5090',
        protocol: 'native',
        enabled: true,
        is_public: false,
        token_mask: 'tk****',
      },
    ],
    resource_server: { enabled: false, bind_host: '127.0.0.1', bind_port: 5090, allow_upload: false },
    has_token: true,
    ...patch,
  }
}

function makeItem(patch: Partial<CatalogItem> = {}): CatalogItem {
  return {
    source_id: 'src-1',
    source_name: '内网源',
    app_key: 'demo',
    version: '1.0.0',
    name: '示例应用',
    category: '工具',
    description: '演示用',
    init_file: 'demo.exe',
    item_type: 0,
    size_text: '12 MB',
    digest: 'abc123',
    installed: false,
    install_id: '',
    transfer_id: '',
    ...patch,
  }
}

function makeCatalog(items: CatalogItem[] = [makeItem()], patch: Partial<CatalogResult> = {}): CatalogResult {
  return {
    unlocked: true,
    sources: [
      {
        id: 'src-1',
        name: '内网源',
        protocol: 'native',
        enabled: true,
        is_public: false,
        last_ok_at: 1_800_000_000,
        last_error: '',
        stale: false,
        entry_count: items.length,
      },
    ],
    items,
    total: items.length,
    ...patch,
  }
}

function makeTask(patch: Partial<TransferView> = {}): TransferView {
  return {
    id: 'task-1',
    source_id: 'src-1',
    app_key: 'demo',
    version: '1.0.0',
    name: '示例应用',
    kind: 'download',
    state: 'completed',
    total_bytes: 1024,
    received_bytes: 1024,
    speed_bps: 0,
    error: '',
    install_id: 'inst-1',
    digest_expected: 'abc123',
    digest_actual: 'abc123',
    created_at: 1_800_000_000,
    updated_at: 1_800_000_010,
    ...patch,
  }
}

function makeInstall(patch: Partial<InstallView> = {}): InstallView {
  return {
    id: 'inst-1',
    app_id: 'demo',
    version: '1.0.0',
    name: '示例应用',
    kind: 'managed',
    install_path: 'D:/apphub/data/apps/demo/1.0.0',
    entry: 'demo.exe',
    args: [],
    category: '工具',
    description: '',
    icon: '',
    source_id: 'src-1',
    source_url: '',
    digest: '',
    size_bytes: 1024,
    risk: '',
    active: true,
    has_bundle: false,
    bundle_services: [],
    ...patch,
  }
}

function makeApp(patch: Partial<AppView> = {}): AppView {
  return {
    id: 'demo',
    name: '示例应用',
    category: '工具',
    description: '',
    icon: '',
    active_install_id: 'inst-1',
    installs: [makeInstall()],
    has_bundle: false,
    bundle_services: [],
    ...patch,
  }
}

interface FetchCall {
  url: string
  method: string
  body: Record<string, unknown> | undefined
}

/** 记录每次 fetch 的 URL/方法/JSON body，方便断言请求顺序。 */
function recordFetch(
  handler: (call: FetchCall) => Response | Promise<Response>,
): FetchCall[] {
  const calls: FetchCall[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: unknown, init: RequestInit = {}) => {
      const call: FetchCall = {
        url: String(input),
        method: String(init.method ?? 'GET').toUpperCase(),
        body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
      }
      calls.push(call)
      return handler(call)
    }),
  )
  return calls
}

async function mountRepositories() {
  const wrapper = mount(Repositories)
  await flushPromises()
  return wrapper
}

async function mountApps() {
  const wrapper = mount(Apps)
  await flushPromises()
  await flushPromises()
  return wrapper
}

function toasts(kind: 'error' | 'warning' | 'success' | 'info'): string[] {
  return vi.mocked(ElMessage[kind]).mock.calls.map((call) => String(call[0]))
}

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.clear()
  window.location.hash = ''
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
  vi.mocked(getRepositorySettings).mockResolvedValue(makeSettings())
  vi.mocked(listRepositories).mockResolvedValue(makeCatalog())
  vi.mocked(refreshRepositories).mockResolvedValue({ refreshed: [] })
  vi.mocked(listTransfers).mockResolvedValue({ tasks: [] })
  vi.mocked(startDownload).mockResolvedValue(makeTask({ state: 'queued' }))
  vi.mocked(listApps).mockResolvedValue({ apps: [makeApp()], categories: ['工具'] })
  // 默认让插件设置接口返回 auto_deploy_plugins=true。
  recordFetch((call) => {
    if (call.url.endsWith('/api/plugins/apphub-apps/settings')) {
      return jsonResponse({ values: { auto_deploy_plugins: true, auto_enable_plugins: true } })
    }
    return jsonResponse({})
  })
})

describe('仓库目录：含插件徽标与下载确认', () => {
  it('catalog 项 plugin_hint=true 时渲染「含插件」徽标，普通项不渲染', async () => {
    vi.mocked(listRepositories).mockResolvedValue(
      makeCatalog([
        makeItem({ app_key: 'plugin-app', name: '插件应用', plugin_hint: true }),
        makeItem({ app_key: 'plain-app', name: '普通应用' }),
      ]),
    )
    const wrapper = await mountRepositories()

    const hinted = wrapper.find('[data-app-key="plugin-app"] .repo-plugin-hint')
    expect(hinted.exists()).toBe(true)
    expect(hinted.text()).toContain('含插件')
    expect(wrapper.find('[data-app-key="plain-app"] .repo-plugin-hint').exists()).toBe(false)

    wrapper.unmount()
  })

  it('下载确认弹窗默认勾选来自插件设置（auto_deploy_plugins=false 时默认不勾），确认后传 deploy_plugins=false', async () => {
    const calls = recordFetch((call) => {
      if (call.url.endsWith('/api/plugins/apphub-apps/settings')) {
        return jsonResponse({ values: { auto_deploy_plugins: false } })
      }
      return jsonResponse({})
    })
    vi.mocked(listRepositories).mockResolvedValue(
      makeCatalog([makeItem({ plugin_hint: true })]),
    )
    const wrapper = await mountRepositories()

    await wrapper.find('.repo-download').trigger('click')
    await flushPromises()

    expect(calls.some((call) => call.url.endsWith('/api/plugins/apphub-apps/settings'))).toBe(true)
    expect(wrapper.find('.repo-download-modal').exists()).toBe(true)
    expect(wrapper.find('.repo-download-plugin-hint').exists()).toBe(true)
    const checkbox = wrapper.find('.repo-download-deploy-check')
    expect((checkbox.element as HTMLInputElement).checked).toBe(false)
    expect(wrapper.text()).toContain('仅当包内显式声明 apphub.yaml plugins 或根 manifest.json 带 format: apphub-plugin 时生效')

    await wrapper.find('.repo-download-confirm').trigger('click')
    await flushPromises()
    expect(startDownload).toHaveBeenCalledWith(
      expect.objectContaining({ source_id: 'src-1', app_key: 'demo', deploy_plugins: false }),
    )
    expect(wrapper.find('.repo-download-modal').exists()).toBe(false)

    wrapper.unmount()
  })

  it('插件设置读取失败时回退默认 auto_deploy_plugins=true，确认后传 deploy_plugins=true', async () => {
    recordFetch(() => {
      throw new TypeError('Failed to fetch')
    })
    const wrapper = await mountRepositories()

    await wrapper.find('.repo-download').trigger('click')
    await flushPromises()
    expect((wrapper.find('.repo-download-deploy-check').element as HTMLInputElement).checked).toBe(true)

    await wrapper.find('.repo-download-confirm').trigger('click')
    await flushPromises()
    expect(startDownload).toHaveBeenCalledWith(expect.objectContaining({ deploy_plugins: true }))

    wrapper.unmount()
  })
})

describe('传输行：plugin_deploy 状态与按钮', () => {
  it('failed + retryable 显示失败文案与「重试部署」，点击后调用 deploy-bundled-plugins 能力', async () => {
    vi.mocked(listTransfers).mockResolvedValue({
      tasks: [
        makeTask({
          id: 'task-fail',
          plugin_deploy: {
            install_id: 'inst-1',
            app_id: 'demo',
            state: 'failed',
            code: 6033,
            message: '插件部署失败',
            retryable: true,
            plugins: [
              { id: 'demo-plugin', state: 'error', code: 6033, message: '缺少 manifest 字段', retryable: true },
            ],
          },
        }),
      ],
    })
    const calls = recordFetch(() => jsonResponse({}))
    const wrapper = await mountRepositories()

    // 已完成任务默认折叠在历史里；展开后才能看到结果行。
    await wrapper.get('.repo-history-toggle').trigger('click')
    const row = wrapper.find('[data-task-id="task-fail"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('应用已安装，插件部署失败')
    expect(row.text()).toContain('6033')
    expect(row.text()).toContain('缺少 manifest 字段')
    expect(row.find('.plugin-deploy-retry').exists()).toBe(true)
    expect(row.find('.plugin-deploy-confirm').exists()).toBe(false)

    await row.find('.plugin-deploy-retry').trigger('click')
    await flushPromises()

    const invoke = calls.find((call) => call.url.endsWith('/api/capabilities/invoke'))
    expect(invoke).toBeTruthy()
    expect(invoke?.method).toBe('POST')
    expect(invoke?.body).toMatchObject({
      fqn: 'apphub:apphub-apps:app.deploy-bundled-plugins',
      args: { install_id: 'inst-1' },
      confirm: false,
    })
    expect(toasts('success').join()).toContain('重试部署')

    wrapper.unmount()
  })

  it('pending_consent 显示「确认并启用」，顺序为 GET /api/plugins → POST consent → POST 能力', async () => {
    vi.mocked(listTransfers).mockResolvedValue({
      tasks: [
        makeTask({
          id: 'task-pending',
          plugin_deploy: {
            install_id: 'inst-1',
            app_id: 'demo',
            state: 'pending_consent',
            code: 6031,
            message: '需要确认',
            retryable: false,
            plugins: [{ id: 'demo-plugin', state: 'pending_consent', retryable: false }],
          },
        }),
      ],
    })
    const calls = recordFetch((call) => {
      if (call.method === 'GET' && call.url.endsWith('/api/plugins')) {
        return jsonResponse({
          plugins: [
            {
              id: 'demo-plugin',
              status: 'pending_consent',
              consent: { digest: 'digest-123', permissions: [{ id: 'process.manage', label: '管理进程' }] },
            },
          ],
        })
      }
      if (call.method === 'POST' && call.url.endsWith('/api/plugins/demo-plugin/consent')) {
        return jsonResponse({ id: 'demo-plugin', status: 'inactive' })
      }
      if (call.method === 'POST' && call.url.endsWith('/api/capabilities/invoke')) {
        return jsonResponse({ state: 'ok', plugins: [{ id: 'demo-plugin', state: 'active' }] })
      }
      return jsonResponse({})
    })
    const wrapper = await mountRepositories()

    await wrapper.get('.repo-history-toggle').trigger('click')
    const row = wrapper.find('[data-task-id="task-pending"]')
    expect(row.text()).toContain('应用已安装，插件待信任确认')
    const confirmBtn = row.find('.plugin-deploy-confirm')
    expect(confirmBtn.exists()).toBe(true)
    expect(confirmBtn.text()).toContain('确认并启用')
    expect(row.find('.plugin-deploy-retry').exists()).toBe(false)

    await confirmBtn.trigger('click')
    await flushPromises()

    const pluginsIndex = calls.findIndex(
      (call) => call.method === 'GET' && call.url.endsWith('/api/plugins'),
    )
    const consentIndex = calls.findIndex(
      (call) => call.method === 'POST' && call.url.endsWith('/api/plugins/demo-plugin/consent'),
    )
    const invokeIndex = calls.findIndex(
      (call) => call.method === 'POST' && call.url.endsWith('/api/capabilities/invoke'),
    )
    expect(pluginsIndex).toBeGreaterThanOrEqual(0)
    expect(consentIndex).toBeGreaterThan(pluginsIndex)
    expect(invokeIndex).toBeGreaterThan(consentIndex)
    expect(calls[consentIndex].body).toEqual({ digest: 'digest-123', confirm: true })
    expect(calls[invokeIndex].body).toMatchObject({
      fqn: 'apphub:apphub-apps:app.deploy-bundled-plugins',
      args: { install_id: 'inst-1' },
      confirm: false,
    })
    expect(toasts('success').join()).toContain('确认并启用')

    wrapper.unmount()
  })

  it('pending_consent 拿不到 consent.digest 时不调能力，跳转插件管理页', async () => {
    vi.mocked(listTransfers).mockResolvedValue({
      tasks: [
        makeTask({
          id: 'task-pending',
          plugin_deploy: {
            install_id: 'inst-1',
            app_id: 'demo',
            state: 'pending_consent',
            plugins: [{ id: 'demo-plugin', state: 'pending_consent' }],
          },
        }),
      ],
    })
    const calls = recordFetch((call) => {
      if (call.method === 'GET' && call.url.endsWith('/api/plugins')) {
        return jsonResponse({ plugins: [{ id: 'demo-plugin', status: 'pending_consent' }] })
      }
      return jsonResponse({})
    })
    const wrapper = await mountRepositories()
    await wrapper.get('.repo-history-toggle').trigger('click')
    await wrapper.find('[data-task-id="task-pending"] .plugin-deploy-confirm').trigger('click')
    await flushPromises()

    expect(calls.some((call) => call.url.endsWith('/api/capabilities/invoke'))).toBe(false)
    expect(window.location.hash).toBe('#/settings?tab=plugin-manager')

    wrapper.unmount()
  })

  it('none / skipped 不显示任何插件状态 UI', async () => {
    vi.mocked(listTransfers).mockResolvedValue({
      tasks: [
        makeTask({
          id: 'task-none',
          plugin_deploy: { install_id: 'inst-1', state: 'none', plugins: [], retryable: false },
        }),
        makeTask({
          id: 'task-skipped',
          plugin_deploy: { install_id: 'inst-2', state: 'skipped', plugins: [], retryable: false },
        }),
      ],
    })
    const wrapper = await mountRepositories()
    await wrapper.get('.repo-history-toggle').trigger('click')

    expect(wrapper.find('.plugin-deploy-status').exists()).toBe(false)
    expect(wrapper.find('.plugin-deploy-retry').exists()).toBe(false)
    expect(wrapper.find('.plugin-deploy-confirm').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('插件已部署并启用')
    expect(wrapper.text()).not.toContain('插件部署失败')

    wrapper.unmount()
  })
})

describe('应用卡片：plugin_deploy 状态复用', () => {
  it('安装视图带 plugin_deploy 时在应用卡片显示状态，并可重试部署', async () => {
    vi.mocked(getRepositorySettings).mockResolvedValue(makeSettings({ unlocked: false, sources: [] }))
    vi.mocked(listApps).mockResolvedValue({
      apps: [
        makeApp({
          installs: [
            makeInstall({
              plugin_deploy: {
                install_id: 'inst-1',
                app_id: 'demo',
                state: 'failed',
                code: 6031,
                message: '插件部署失败',
                retryable: true,
                plugins: [{ id: 'demo-plugin', state: 'error', code: 6031, message: '需要重新部署' }],
              },
            }),
          ],
        }),
      ],
      categories: ['工具'],
    })
    const calls = recordFetch(() => jsonResponse({}))
    const wrapper = await mountApps()

    const row = wrapper.find('[data-app-id="demo"]')
    expect(row.find('.plugin-deploy-status').exists()).toBe(true)
    expect(row.text()).toContain('应用已安装，插件部署失败')
    expect(row.text()).toContain('需要重新部署')
    await row.find('.plugin-deploy-retry').trigger('click')
    await flushPromises()

    const invoke = calls.find((call) => call.url.endsWith('/api/capabilities/invoke'))
    expect(invoke?.method).toBe('POST')
    expect(invoke?.body).toMatchObject({
      fqn: 'apphub:apphub-apps:app.deploy-bundled-plugins',
      args: { install_id: 'inst-1' },
      confirm: false,
    })

    wrapper.unmount()
  })
})
