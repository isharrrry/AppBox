import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox } from 'element-plus'
import { PLUGIN_CTX_KEY, request } from '@apphub/sdk'
import type { RepositorySettings } from '../web-src/api/repositories'
import {
  getRepositorySettings,
  refreshRepositories,
  updateRepositorySettings,
} from '../web-src/api/repositories'
import type { PublishingView } from '../web-src/api/publishing'
import { getPublishing } from '../web-src/api/publishing'
import { listApps } from '../web-src/api/apps'
import type { DingTalkAccountsResult, DingTalkSpace } from '../web-src/api/dingtalk'
import {
  addDingTalkSources,
  cancelDingTalkLogin,
  deleteDingTalkAccount,
  getDingTalkAccounts,
  getDingTalkFolders,
  getDingTalkLogin,
  getDingTalkSpaces,
  startDingTalkLogin,
  updateDingTalkSettings,
} from '../web-src/api/dingtalk'
import AppsSettings from '../web-src/AppsSettings.vue'

vi.mock('../web-src/api/dingtalk', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/dingtalk')>()
  return {
    ...actual,
    getDingTalkAccounts: vi.fn(),
    updateDingTalkSettings: vi.fn(),
    startDingTalkLogin: vi.fn(),
    getDingTalkLogin: vi.fn(),
    cancelDingTalkLogin: vi.fn(),
    getDingTalkSpaces: vi.fn(),
    getDingTalkFolders: vi.fn(),
    addDingTalkSources: vi.fn(),
    deleteDingTalkAccount: vi.fn(),
  }
})

vi.mock('../web-src/api/repositories', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/repositories')>()
  return {
    ...actual,
    getRepositorySettings: vi.fn(),
    updateRepositorySettings: vi.fn(),
    exportRepoConfig: vi.fn(),
    previewRepoConfig: vi.fn(),
    importRepoConfig: vi.fn(),
    restoreRepoConfig: vi.fn(),
    refreshRepositories: vi.fn(),
  }
})

vi.mock('../web-src/api/publishing', () => ({
  getPublishing: vi.fn(),
  updatePublishingSettings: vi.fn(),
  pushInstall: vi.fn(),
  createPublishedItem: vi.fn(),
  deletePublishedItem: vi.fn(),
  createShare: vi.fn(),
  revokeShare: vi.fn(),
}))

vi.mock('../web-src/api/apps', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/apps')>()
  return { ...actual, listApps: vi.fn() }
})

vi.mock('@apphub/sdk', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@apphub/sdk')>()
  return { ...actual, request: vi.fn() }
})

function makeRepo(overrides: Partial<RepositorySettings> = {}): RepositorySettings {
  return {
    unlocked: false,
    sources: [],
    resource_server: { enabled: false, bind_host: '127.0.0.1', bind_port: 5092, allow_upload: false },
    has_token: false,
    token_mask: '',
    ...overrides,
  }
}

function makePublishing(): PublishingView {
  return {
    settings: { enabled: false, bind_host: '127.0.0.1', bind_port: 5092, allow_upload: false, public_url: '' },
    server: { running: false, host: '', port: 0, error: '' },
    items: [],
    shares: [],
  }
}

function makeAccounts(overrides: Partial<DingTalkAccountsResult> = {}): DingTalkAccountsResult {
  return {
    settings: {
      dws_path: '',
      dws_available: true,
      dws_resolved_path: 'C:/tools/dws.exe',
      dws_error: '',
    },
    accounts: [
      {
        id: 'dd-1',
        display_name: '张三',
        corp_id: 'corp-1',
        corp_name: '测试公司',
        user_id: 'u1',
        user_name: '张三',
        status: 'active',
        last_error: '',
        last_checked_at: 100,
        created_at: 1,
        updated_at: 1,
        source_count: 2,
      },
    ],
    ...overrides,
  }
}

function makeSpaces(): DingTalkSpace[] {
  return [
    {
      space_id: 's1',
      space_name: '示例软件空间',
      space_type: 'orgSpace',
      root_folder_id: 'root-1',
      readable: true,
      error: '',
      source_count: 0,
      root_source_id: '',
    },
    {
      space_id: 's2',
      space_name: '流程专属反馈通道',
      space_type: 'orgSpace',
      root_folder_id: 'root-2',
      readable: false,
      error: '您没有权限访问该文件',
      source_count: 0,
      root_source_id: '',
    },
    {
      space_id: 's3',
      space_name: '全员文件夹',
      space_type: 'orgSpace',
      root_folder_id: 'root-3',
      readable: true,
      error: '',
      source_count: 1,
      root_source_id: 'src-existing',
    },
  ]
}

function toasts(kind: 'error' | 'warning' | 'success' | 'info'): string[] {
  return vi.mocked(ElMessage[kind]).mock.calls.map((call) => String(call[0]))
}

const emitted = vi.fn()

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.clear()
  window.history.replaceState({}, '', '/')
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
  vi.mocked(getDingTalkAccounts).mockResolvedValue(makeAccounts())
  vi.mocked(getRepositorySettings).mockResolvedValue(makeRepo())
  vi.mocked(getPublishing).mockResolvedValue(makePublishing())
  vi.mocked(listApps).mockResolvedValue({ apps: [], categories: [] })
  vi.mocked(refreshRepositories).mockResolvedValue({
    refreshed: [{ source_id: 'dd-src', ok: true, count: 2, error: '', warnings: ['提示A'] }],
  })
  vi.mocked(request).mockReset()
  vi.mocked(request).mockResolvedValue({
    values: { auto_deploy_plugins: true, auto_enable_plugins: true },
    secrets: {},
    fingerprint: 'fp-default',
  })
})

async function mountSettings(ctxPatch: Record<string, unknown> = {}) {
  const wrapper = mount(AppsSettings, {
    global: {
      provide: {
        [PLUGIN_CTX_KEY as symbol]: { events: { emit: emitted }, ...ctxPatch },
      },
    },
  })
  await flushPromises()
  await flushPromises()
  return wrapper
}

async function openDingTalkTab(wrapper: Awaited<ReturnType<typeof mountSettings>>) {
  await wrapper.find('[data-subtab="dingtalk"]').trigger('click')
  await flushPromises()
  await flushPromises()
}

describe('应用和仓库：钉钉授权与钉盘空间仓库', () => {
  it('加载并展示钉钉授权列表、dws 状态与关联源数量', async () => {
    vi.mocked(getDingTalkAccounts).mockResolvedValue(
      makeAccounts({
        accounts: [
          makeAccounts().accounts[0],
          {
            ...makeAccounts().accounts[0],
            id: 'dd-2',
            display_name: '李四',
            user_name: '李四',
            corp_name: '另一家公司',
            status: 'expired',
            last_error: '钉钉授权已失效，请重新授权',
            source_count: 0,
          },
        ],
      }),
    )
    const wrapper = await mountSettings()
    expect(getDingTalkAccounts).not.toHaveBeenCalled()
    await openDingTalkTab(wrapper)
    expect(getDingTalkAccounts).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('.dt-account-row')).toHaveLength(2)
    const text = wrapper.find('.dt-settings').text()
    expect(text).toContain('张三')
    expect(text).toContain('测试公司')
    expect(text).toContain('关联仓库源 2 个')
    expect(text).toContain('李四')
    expect(text).toContain('需重新授权')
    expect(text).toContain('钉钉授权已失效')
    expect((wrapper.find('.dt-dws-path').element as HTMLInputElement).value).toBe('')
    expect(text).toContain('C:/tools/dws.exe')
    wrapper.unmount()
  })

  it('保存 dws 路径；dws 不可用时禁用添加授权并显示原因', async () => {
    vi.mocked(getDingTalkAccounts).mockResolvedValue(
      makeAccounts({
        settings: {
          dws_path: '',
          dws_available: false,
          dws_resolved_path: '',
          dws_error: '未检测到钉钉 dws CLI',
        },
        accounts: [],
      }),
    )
    vi.mocked(updateDingTalkSettings).mockResolvedValue(
      makeAccounts({
        settings: {
          dws_path: '/opt/dws',
          dws_available: true,
          dws_resolved_path: '/opt/dws',
          dws_error: '',
        },
      }),
    )
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    expect((wrapper.find('.dt-add-account').element as HTMLButtonElement).disabled).toBe(true)
    expect(wrapper.text()).toContain('未检测到钉钉 dws CLI')
    await wrapper.find('.dt-dws-path').setValue('/opt/dws')
    await wrapper.find('.dt-dws-save').trigger('click')
    await flushPromises()
    expect(updateDingTalkSettings).toHaveBeenCalledWith({ dws_path: '/opt/dws' })
    expect((wrapper.find('.dt-add-account').element as HTMLButtonElement).disabled).toBe(false)
    expect(toasts('success').join()).toContain('已保存 dws 路径')
    wrapper.unmount()
  })

  it('添加钉钉授权：弹出授权弹窗、展示授权链接、刷新状态后成功并重载', async () => {
    vi.mocked(startDingTalkLogin).mockResolvedValue({
      session_id: 'sess-1',
      status: 'pending',
      auth_url: 'https://login.dingtalk.com/oauth2/auth?client_id=abc',
      error: '',
      account_id: '',
    })
    const success = {
      session_id: 'sess-1',
      status: 'success',
      auth_url: '',
      error: '',
      account_id: 'dd-1',
      account: makeAccounts().accounts[0],
    }
    vi.mocked(getDingTalkLogin).mockResolvedValue(success)
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-add-account').trigger('click')
    await flushPromises()
    expect(startDingTalkLogin).toHaveBeenCalledWith(undefined)
    const link = wrapper.find('.dt-login-open')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('https://login.dingtalk.com/oauth2/auth?client_id=abc')
    expect(link.attributes('target')).toBe('_blank')
    expect(wrapper.text()).toContain('等待授权中')

    await wrapper.find('.dt-login-refresh').trigger('click')
    await flushPromises()
    await flushPromises()
    expect(getDingTalkLogin).toHaveBeenCalledWith('sess-1')
    expect(wrapper.find('.dt-login-success').exists()).toBe(true)
    expect(wrapper.text()).toContain('授权成功：张三')
    expect(toasts('success').join()).toContain('钉钉授权成功')
    expect(vi.mocked(getDingTalkAccounts).mock.calls.length).toBeGreaterThanOrEqual(2)
    await wrapper.find('.dt-login-done').trigger('click')
    await flushPromises()
    expect(wrapper.find('.dt-login-modal').exists()).toBe(false)
    wrapper.unmount()
  })

  it('取消钉钉授权会通知后端取消会话', async () => {
    vi.mocked(startDingTalkLogin).mockResolvedValue({
      session_id: 'sess-2',
      status: 'pending',
      auth_url: 'https://login.dingtalk.com/oauth2/auth?x=2',
      error: '',
      account_id: '',
    })
    vi.mocked(getDingTalkLogin).mockResolvedValue({
      session_id: 'sess-2',
      status: 'pending',
      auth_url: '',
      error: '',
      account_id: '',
    })
    vi.mocked(cancelDingTalkLogin).mockResolvedValue({
      session_id: 'sess-2',
      status: 'canceled',
      auth_url: '',
      error: '',
      account_id: '',
    })
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-add-account').trigger('click')
    await flushPromises()
    await wrapper.find('.dt-login-cancel').trigger('click')
    await flushPromises()
    expect(cancelDingTalkLogin).toHaveBeenCalledWith('sess-2')
    expect(wrapper.find('.dt-login-modal').exists()).toBe(false)
    wrapper.unmount()
  })

  it('取消后才返回的轮询结果不会把成功后写入界面或触发重载', async () => {
    vi.mocked(startDingTalkLogin).mockResolvedValue({
      session_id: 'sess-late',
      status: 'pending',
      auth_url: 'https://login.dingtalk.com/oauth2/auth?x=late',
      error: '',
      account_id: '',
    })
    let resolvePoll: ((value: Awaited<ReturnType<typeof getDingTalkLogin>>) => void) | undefined
    vi.mocked(getDingTalkLogin).mockReturnValue(
      new Promise((resolve) => {
        resolvePoll = resolve
      }),
    )
    vi.mocked(cancelDingTalkLogin).mockResolvedValue({
      session_id: 'sess-late',
      status: 'canceled',
      auth_url: '',
      error: '',
      account_id: '',
    })
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-add-account').trigger('click')
    await flushPromises()
    await wrapper.find('.dt-login-refresh').trigger('click')
    await wrapper.find('.dt-login-cancel').trigger('click')
    await flushPromises()
    expect(cancelDingTalkLogin).toHaveBeenCalledWith('sess-late')
    const callsBeforeResolve = vi.mocked(getDingTalkAccounts).mock.calls.length
    resolvePoll?.({
      session_id: 'sess-late',
      status: 'success',
      auth_url: '',
      error: '',
      account_id: 'dd-1',
      account: makeAccounts().accounts[0],
    })
    await flushPromises()
    await flushPromises()
    expect(wrapper.find('.dt-login-success').exists()).toBe(false)
    expect(toasts('success').join()).not.toContain('钉钉授权成功')
    expect(vi.mocked(getDingTalkAccounts).mock.calls.length).toBe(callsBeforeResolve)
    wrapper.unmount()
  })

  it('删除/离开页面时会取消仍在等待的钉钉登录会话', async () => {
    vi.mocked(startDingTalkLogin).mockResolvedValue({
      session_id: 'sess-unmount',
      status: 'pending',
      auth_url: 'https://login.dingtalk.com/oauth2/auth?x=unmount',
      error: '',
      account_id: '',
    })
    vi.mocked(getDingTalkLogin).mockResolvedValue({
      session_id: 'sess-unmount',
      status: 'pending',
      auth_url: '',
      error: '',
      account_id: '',
    })
    vi.mocked(cancelDingTalkLogin).mockResolvedValue({
      session_id: 'sess-unmount',
      status: 'canceled',
      auth_url: '',
      error: '',
      account_id: '',
    })
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-add-account').trigger('click')
    await flushPromises()
    wrapper.unmount()
    await flushPromises()
    expect(cancelDingTalkLogin).toHaveBeenCalledWith('sess-unmount')
  })

  it('选择空间加入仓库：无权空间禁选、已加入的根目录禁选，勾选后提交并触发目录刷新', async () => {
    vi.mocked(getDingTalkSpaces).mockResolvedValue({
      account_id: 'dd-1',
      spaces: makeSpaces(),
      warnings: [],
    })
    vi.mocked(addDingTalkSources).mockResolvedValue({
      added: [{ id: 'src-new' }],
      duplicates: [],
      settings: { unlocked: true, sources: [] },
    })
    const unlockedRepo = makeRepo({
      unlocked: true,
      sources: [
        {
          id: 'src-new',
          name: '示例软件空间',
          url: 'dingtalk://s1/root-1',
          protocol: 'dingtalk',
          enabled: true,
          auth_id: 'dd-1',
          space_id: 's1',
          space_name: '示例软件空间',
          root_folder_id: 'root-1',
          folder_id: 'root-1',
          folder_path: '',
          scan_depth: 3,
        },
      ],
    })
    vi.mocked(getRepositorySettings).mockResolvedValue(unlockedRepo)
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-select-spaces').trigger('click')
    await flushPromises()
    expect(getDingTalkSpaces).toHaveBeenCalledWith('dd-1')
    const items = wrapper.findAll('.dt-space-item')
    expect(items).toHaveLength(3)
    expect((items[1].find('.dt-space-check').element as HTMLInputElement).disabled).toBe(true)
    expect(items[1].text()).toContain('无权访问')
    expect((items[2].find('.dt-space-check').element as HTMLInputElement).checked).toBe(true)
    expect((items[2].find('.dt-space-check').element as HTMLInputElement).disabled).toBe(true)
    expect(items[2].text()).toContain('已在仓库源中')

    await items[0].find('.dt-space-check').trigger('change')
    expect(wrapper.find('.dt-selected-count').text()).toContain('已选 1 个空间')
    await wrapper.find('.dt-space-add').trigger('click')
    await flushPromises()
    await flushPromises()
    expect(addDingTalkSources).toHaveBeenCalledWith('dd-1', [{ space_id: 's1', scan_depth: 3 }])
    expect(wrapper.find('.dt-space-modal').exists()).toBe(false)
    expect(wrapper.find('.dt-feedback').text()).toContain('已加入 1 个钉盘仓库源')
    expect(refreshRepositories).toHaveBeenCalled()
    expect(toasts('success').join()).toContain('已加入 1 个钉盘仓库源')
    wrapper.unmount()
  })

  it('加入钉盘空间时透传 ctx.api.request，让壳及时重算「仓库」导航', async () => {
    const ctxRequest = vi.fn()
    vi.mocked(getDingTalkSpaces).mockResolvedValue({
      account_id: 'dd-1',
      spaces: makeSpaces(),
      warnings: [],
    })
    vi.mocked(addDingTalkSources).mockResolvedValue({
      added: [{ id: 'src-new' }],
      duplicates: [],
      settings: { unlocked: true, sources: [] },
    })
    vi.mocked(getRepositorySettings).mockResolvedValue(makeRepo({ unlocked: true }))
    const wrapper = await mountSettings({ api: { request: ctxRequest } })
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-select-spaces').trigger('click')
    await flushPromises()
    await wrapper.findAll('.dt-space-item')[0].find('.dt-space-check').trigger('change')
    await wrapper.find('.dt-space-add').trigger('click')
    await flushPromises()
    expect(addDingTalkSources).toHaveBeenCalledWith(
      'dd-1',
      [{ space_id: 's1', scan_depth: 3 }],
      ctxRequest,
    )
    wrapper.unmount()
  })

  it('浏览子目录并只添加所选目录（含扫描深度）', async () => {
    vi.mocked(getDingTalkSpaces).mockResolvedValue({
      account_id: 'dd-1',
      spaces: makeSpaces(),
      warnings: [],
    })
    vi.mocked(getDingTalkFolders)
      .mockResolvedValueOnce({
        account_id: 'dd-1',
        folder_id: 'root-1',
        folders: [{ folder_id: 'sub-1', name: '示例应用目录' }],
        truncated: false,
      })
      .mockResolvedValueOnce({
        account_id: 'dd-1',
        folder_id: 'sub-1',
        folders: [],
        truncated: false,
      })
    vi.mocked(addDingTalkSources).mockResolvedValue({
      added: [{ id: 'src-sub' }],
      duplicates: [],
      settings: { unlocked: true, sources: [] },
    })
    vi.mocked(getRepositorySettings).mockResolvedValue(
      makeRepo({
        unlocked: true,
        sources: [
          {
            id: 'src-sub',
            name: '示例软件空间/示例应用目录',
            url: 'dingtalk://s1/sub-1',
            protocol: 'dingtalk',
            enabled: true,
            auth_id: 'dd-1',
            space_id: 's1',
            space_name: '示例软件空间',
            root_folder_id: 'root-1',
            folder_id: 'sub-1',
            folder_path: '示例应用目录',
            scan_depth: 2,
          },
        ],
      }),
    )
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-select-spaces').trigger('click')
    await flushPromises()
    const first = wrapper.findAll('.dt-space-item')[0]
    await first.find('.dt-space-browse').trigger('click')
    await flushPromises()
    expect(getDingTalkFolders).toHaveBeenCalledWith('dd-1', 'root-1', {
      spaceId: 's1',
      spaceType: 'orgSpace',
    })
    expect(wrapper.find('.dt-folder-row').text()).toContain('示例应用目录')
    await wrapper.find('.dt-folder-enter').trigger('click')
    await flushPromises()
    expect(getDingTalkFolders).toHaveBeenCalledWith('dd-1', 'sub-1', {
      spaceId: 's1',
      spaceType: 'orgSpace',
    })
    await wrapper.find('.dt-folder-pick-current').trigger('click')
    await flushPromises()
    expect(wrapper.find('.dt-space-picked').text()).toContain('示例应用目录')
    await wrapper.find('.dt-scan-depth').setValue('2')
    await wrapper.find('.dt-space-add').trigger('click')
    await flushPromises()
    expect(addDingTalkSources).toHaveBeenCalledWith('dd-1', [
      {
        space_id: 's1',
        folder_id: 'sub-1',
        folder_path: '示例应用目录',
        folder_name: '示例应用目录',
        scan_depth: 2,
      },
    ])
    wrapper.unmount()
  })

  it('子目录列表被截断时仍展示已有目录并提示只显示前一部分', async () => {
    vi.mocked(getDingTalkSpaces).mockResolvedValue({
      account_id: 'dd-1',
      spaces: makeSpaces(),
      warnings: [],
    })
    vi.mocked(getDingTalkFolders).mockResolvedValue({
      account_id: 'dd-1',
      folder_id: 'root-1',
      folders: [{ folder_id: 'sub-1', name: '示例应用目录' }],
      truncated: true,
    })
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-select-spaces').trigger('click')
    await flushPromises()
    await wrapper.findAll('.dt-space-item')[0].find('.dt-space-browse').trigger('click')
    await flushPromises()
    expect(wrapper.find('.dt-browser-truncated').exists()).toBe(true)
    expect(wrapper.findAll('.dt-folder-row')).toHaveLength(1)
    expect(wrapper.find('.dt-folder-row').text()).toContain('示例应用目录')
    wrapper.unmount()
  })

  it('展示知识库空间并从库根浏览子目录后添加', async () => {
    const wikiSpaces: DingTalkSpace[] = [
      {
        space_id: 'ws-1',
        space_name: '示例知识库',
        space_type: 'orgWikiSpace',
        root_folder_id: '',
        readable: true,
        error: '',
        source_count: 0,
        root_source_id: '',
      },
    ]
    vi.mocked(getDingTalkSpaces).mockResolvedValue({
      account_id: 'dd-1',
      spaces: wikiSpaces,
      warnings: [],
    })
    vi.mocked(getDingTalkFolders)
      .mockResolvedValueOnce({
        account_id: 'dd-1',
        folder_id: '',
        space_id: 'ws-1',
        space_type: 'orgWikiSpace',
        folders: [{ folder_id: 'wiki-dir', name: '项目管理' }],
        truncated: false,
      })
      .mockResolvedValueOnce({
        account_id: 'dd-1',
        folder_id: 'wiki-dir',
        space_id: 'ws-1',
        space_type: 'orgWikiSpace',
        folders: [],
        truncated: false,
      })
    vi.mocked(addDingTalkSources).mockResolvedValue({
      added: [{ id: 'src-wiki' }],
      duplicates: [],
      settings: { unlocked: true, sources: [] },
    })
    vi.mocked(getRepositorySettings).mockResolvedValue(makeRepo({ unlocked: true }))
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-select-spaces').trigger('click')
    await flushPromises()
    const item = wrapper.find('.dt-space-item')
    expect(item.text()).toContain('示例知识库')
    expect(item.text()).toContain('知识库')
    await item.find('.dt-space-browse').trigger('click')
    await flushPromises()
    // 知识库根节点没有 rootFolderId：空 folder_id 仍要请求后端列库根。
    expect(getDingTalkFolders).toHaveBeenCalledWith('dd-1', '', {
      spaceId: 'ws-1',
      spaceType: 'orgWikiSpace',
    })
    expect(wrapper.find('.dt-folder-row').text()).toContain('项目管理')
    await wrapper.find('.dt-folder-enter').trigger('click')
    await flushPromises()
    expect(getDingTalkFolders).toHaveBeenCalledWith('dd-1', 'wiki-dir', {
      spaceId: 'ws-1',
      spaceType: 'orgWikiSpace',
    })
    await wrapper.find('.dt-folder-pick-current').trigger('click')
    await flushPromises()
    expect(wrapper.find('.dt-space-picked').text()).toContain('项目管理')
    await wrapper.find('.dt-space-add').trigger('click')
    await flushPromises()
    await flushPromises()
    expect(addDingTalkSources).toHaveBeenCalledWith('dd-1', [
      {
        space_id: 'ws-1',
        folder_id: 'wiki-dir',
        folder_path: '项目管理',
        folder_name: '项目管理',
        scan_depth: 3,
      },
    ])
    wrapper.unmount()
  })

  it('删除授权：后端提示被仓库源引用时展示错误；无引用时删除成功', async () => {
    vi.mocked(deleteDingTalkAccount).mockRejectedValueOnce(
      new Error('该钉钉授权仍被 2 个仓库源引用，请先删除关联仓库源'),
    )
    const wrapper = await mountSettings()
    await openDingTalkTab(wrapper)
    await wrapper.find('.dt-delete-account').trigger('click')
    await flushPromises()
    expect(deleteDingTalkAccount).toHaveBeenCalledWith('dd-1')
    expect(toasts('error').join()).toContain('仍被 2 个仓库源引用')

    vi.mocked(deleteDingTalkAccount).mockResolvedValueOnce({ deleted: true, id: 'dd-1' })
    await wrapper.find('.dt-delete-account').trigger('click')
    await flushPromises()
    expect(toasts('success').join()).toContain('已删除钉钉授权')
    wrapper.unmount()
  })

  it('资源源页展示钉盘源摘要，保存时保留钉钉字段且不要求 URL/令牌', async () => {
    const dingtalkSource = {
      id: 'dd-src',
      name: '示例软件空间',
      url: 'dingtalk://s1/root-1',
      protocol: 'dingtalk',
      enabled: true,
      is_public: false,
      auth_id: 'dd-1',
      space_id: 's1',
      space_type: 'orgSpace',
      space_name: '示例软件空间',
      root_folder_id: 'root-1',
      folder_id: 'root-1',
      folder_path: '',
      scan_depth: 3,
      entry_count: 5,
    }
    const appboxSource = {
      id: 'src-1',
      name: '内网源',
      url: 'http://127.0.0.1:5090',
      protocol: 'appbox',
      enabled: true,
      is_public: false,
      token_mask: 'tk****',
    }
    vi.mocked(getRepositorySettings)
      .mockResolvedValueOnce(makeRepo({ unlocked: true, sources: [dingtalkSource, appboxSource] }))
      .mockResolvedValueOnce(makeRepo({ unlocked: false, sources: [dingtalkSource, appboxSource] }))
    vi.mocked(updateRepositorySettings).mockResolvedValue(
      makeRepo({ unlocked: false, sources: [dingtalkSource, appboxSource] }),
    )
    const wrapper = await mountSettings()
    const rows = wrapper.findAll('.repo-source-row')
    expect(rows).toHaveLength(2)
    const dingtalkRow = wrapper.find('.repo-source-row-dingtalk')
    expect(dingtalkRow.exists()).toBe(true)
    expect(dingtalkRow.text()).toContain('示例软件空间')
    expect(dingtalkRow.text()).toContain('张三')
    expect(dingtalkRow.find('.repo-source-url').exists()).toBe(false)
    expect(dingtalkRow.find('.repo-source-depth').exists()).toBe(true)

    await dingtalkRow.find('.repo-source-name').setValue('软件教程空间')
    await dingtalkRow.find('.repo-source-depth').setValue('2')
    await wrapper.find('.repo-save').trigger('click')
    await flushPromises()
    expect(updateRepositorySettings).toHaveBeenCalledTimes(1)
    const body = vi.mocked(updateRepositorySettings).mock.calls[0][0]
    expect(body.sources[0]).toMatchObject({
      id: 'dd-src',
      name: '软件教程空间',
      url: 'dingtalk://s1/root-1',
      protocol: 'dingtalk',
      is_public: false,
      auth_id: 'dd-1',
      space_id: 's1',
      space_type: 'orgSpace',
      space_name: '示例软件空间',
      root_folder_id: 'root-1',
      folder_id: 'root-1',
      scan_depth: 2,
    })
    expect((body.sources[0] as Record<string, unknown>).token).toBeUndefined()
    expect(body.sources[1]).toMatchObject({ id: 'src-1', url: 'http://127.0.0.1:5090' })
    wrapper.unmount()
  })

  it('从仓库页带 sub=dingtalk 跳转时直接打开钉钉授权并清理查询串', async () => {
    window.history.replaceState({}, '', '/#/settings?tab=apphub-apps&sub=dingtalk')
    const wrapper = await mountSettings()
    await flushPromises()
    expect(wrapper.find('.dt-settings').exists()).toBe(true)
    expect(getDingTalkAccounts).toHaveBeenCalled()
    expect(window.location.hash).not.toContain('sub=')
    expect(window.location.hash).toContain('tab=apphub-apps')
    wrapper.unmount()
  })
})
