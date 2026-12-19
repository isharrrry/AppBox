import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox } from 'element-plus'
import { PLUGIN_CTX_KEY, request } from '@apphub/sdk'
import type { RepositorySettings } from '../web-src/api/repositories'
import {
  exportRepoConfig,
  getRepositorySettings,
  importRepoConfig,
  previewRepoConfig,
  refreshRepositories,
  restoreRepoConfig,
  updateRepositorySettings,
} from '../web-src/api/repositories'
import type { PublishingView } from '../web-src/api/publishing'
import {
  createPublishedItem,
  createShare,
  deletePublishedItem,
  getPublishing,
  pushInstall,
  revokeShare,
  updatePublishingSettings,
} from '../web-src/api/publishing'
import { listApps } from '../web-src/api/apps'
import AppsSettings from '../web-src/AppsSettings.vue'

/**
 * 「应用和仓库」设置 Tab（原 `web/tests/settings-repo.spec.ts` 表单主体，12 条）。
 *
 * 原文件测的是旧 `Settings.vue` 里与仓库有关的四块卡片；迁入后组件改为插件内
 * 二级子 Tab（资源源 / 资源服务 / 发布与分享 / 配置备份 / 插件包处理），
 * 用例主体不变，只在交互前补一次子 Tab 切换，并把旧 store 的 `repositoryState.unlocked`
 * 断言换成组件内的解锁态展示（刷新目录按钮可用）与 `getRepositorySettings` 重读次数。
 * 另外补充「插件包处理」两条用例（默认勾选 + PUT body/fingerprint、失败提示）。
 */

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

// 插件包处理偏好走 `request('/api/plugins/apphub-apps/settings')`；只替换 request，
// Card / Icon / PageHead 等 SDK 组件仍用真实实现。
vi.mock('@apphub/sdk', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@apphub/sdk')>()
  return { ...actual, request: vi.fn() }
})

function makeRepo(overrides: Partial<RepositorySettings> = {}): RepositorySettings {
  return {
    unlocked: false,
    sources: [
      {
        id: 'src-1',
        name: '内网源',
        url: 'http://127.0.0.1:5090',
        protocol: 'native',
        enabled: true,
        token_mask: 'tk****',
        write_token_mask: 'wr****',
      },
      {
        id: 'src-2',
        name: '公开源',
        url: 'http://127.0.0.1:5091',
        protocol: 'appbox',
        enabled: false,
        is_public: true,
      },
    ],
    resource_server: { enabled: false, bind_host: '127.0.0.1', bind_port: 5092, allow_upload: false },
    has_token: true,
    token_mask: 'dp****',
    ...overrides,
  }
}

function makePublishing(overrides: Partial<PublishingView> = {}): PublishingView {
  return {
    settings: { enabled: false, bind_host: '127.0.0.1', bind_port: 5092, allow_upload: false, public_url: '' },
    server: { running: false, host: '', port: 0, error: '' },
    items: [],
    shares: [],
    ...overrides,
  }
}

function toasts(kind: 'error' | 'warning' | 'success' | 'info'): string[] {
  return vi.mocked(ElMessage[kind]).mock.calls.map((call) => String(call[0]))
}

const emitted = vi.fn()

beforeEach(() => {
  vi.clearAllMocks()
  emitted.mockClear()
  window.localStorage.clear()
  window.history.replaceState({}, '', '/')
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
  vi.mocked(getRepositorySettings).mockResolvedValue(makeRepo())
  vi.mocked(getPublishing).mockResolvedValue(makePublishing())
  vi.mocked(listApps).mockResolvedValue({ apps: [], categories: [] })
  vi.mocked(refreshRepositories).mockResolvedValue({
    refreshed: [{ source_id: 'src-1', ok: true, count: 3, error: '' }],
  })
  vi.mocked(request).mockReset()
  vi.mocked(request).mockResolvedValue({
    values: { auto_deploy_plugins: true, auto_enable_plugins: true },
    secrets: {},
    fingerprint: 'fp-default',
  })
})

async function mountSettings() {
  const wrapper = mount(AppsSettings, {
    global: {
      provide: {
        // 只需要事件出口；与 PluginView 注入的 PluginCtx 契约一致。
        [PLUGIN_CTX_KEY as symbol]: { events: { emit: emitted } },
      },
    },
  })
  await flushPromises()
  await flushPromises()
  return wrapper
}

async function selectTab(
  wrapper: Awaited<ReturnType<typeof mountSettings>>,
  tab: 'sources' | 'service' | 'publishing' | 'backup' | 'packages',
): Promise<void> {
  await wrapper.find(`[data-subtab="${tab}"]`).trigger('click')
  await flushPromises()
}

describe('应用和仓库：资源源', () => {
  it('加载后显示令牌掩码且不预填明文；保存提交多源与令牌，并刷新解锁状态', async () => {
    const updated = makeRepo({ unlocked: true, sources: [makeRepo().sources[0]] })
    vi.mocked(updateRepositorySettings).mockResolvedValue(updated)
    vi.mocked(getRepositorySettings)
      .mockResolvedValueOnce(makeRepo())
      .mockResolvedValue(updated)

    const wrapper = await mountSettings()

    const text = wrapper.text()
    expect(text).toContain('tk****')
    expect(text).toContain('wr****')
    expect(text).toContain('dp****')

    const rows = wrapper.findAll('.repo-source-row')
    expect(rows).toHaveLength(2)
    const readToken = rows[0].find('.repo-source-token').element as HTMLInputElement
    expect(readToken.type).toBe('password')
    expect(readToken.value).toBe('')
    const writeToken = rows[0].find('.repo-source-write-token').element as HTMLInputElement
    expect(writeToken.value).toBe('')

    // 删除一行、再添加一行并填写第一个源的新读令牌
    await rows[1].find('.repo-source-remove').trigger('click')
    expect(wrapper.findAll('.repo-source-row')).toHaveLength(1)
    await wrapper.find('.repo-source-add').trigger('click')
    expect(wrapper.findAll('.repo-source-row')).toHaveLength(2)

    const first = wrapper.findAll('.repo-source-row')[0]
    await first.find('.repo-source-token').setValue('new-read-token')
    const added = wrapper.findAll('.repo-source-row')[1]
    await added.find('.repo-source-name').setValue('新源')
    await added.find('.repo-source-url').setValue('http://192.0.2.5:9000')
    await added.find('.repo-source-protocol').setValue('native')
    await added.find('.repo-source-write-token').setValue('new-write-token')

    await wrapper.find('.repo-save').trigger('click')
    await flushPromises()

    expect(updateRepositorySettings).toHaveBeenCalledTimes(1)
    const body = vi.mocked(updateRepositorySettings).mock.calls[0][0]
    expect(body.sources).toHaveLength(2)
    // 已有源保留 id；未输入的令牌不出现在 body 里（省略 = 不改）
    expect(body.sources[0]).toMatchObject({ id: 'src-1', name: '内网源', url: 'http://127.0.0.1:5090' })
    expect(body.sources[0].token).toBe('new-read-token')
    expect(body.sources[0].write_token).toBeUndefined()
    expect(body.sources[1]).toMatchObject({
      name: '新源',
      url: 'http://192.0.2.5:9000',
      protocol: 'native',
      write_token: 'new-write-token',
    })
    expect(body.sources[1].token).toBeUndefined()
    expect(body.token).toBeUndefined()
    expect(toasts('success').join()).toContain('已保存仓库设置')
    // 保存后主动重读解锁状态（外壳导航由 repo.unlocked capability 重算）
    expect(getRepositorySettings).toHaveBeenCalledTimes(2)
    expect((wrapper.find('.repo-refresh-catalog').element as HTMLButtonElement).disabled).toBe(false)
    expect(emitted).toHaveBeenCalledWith('apps:settings-changed')

    wrapper.unmount()
  })
})

describe('应用和仓库：添加仓库入口与公开源匿名', () => {
  it('顶部「添加仓库」直接新增并定位空白行；从仓库页带 addRepo=1 跳转时自动加行', async () => {
    const wrapper = await mountSettings()
    const before = wrapper.findAll('.repo-source-row').length
    const quickAdd = wrapper.find('[data-testid="settings-add-repo"]')
    expect(quickAdd.exists()).toBe(true)
    expect(quickAdd.text()).toContain('添加仓库')
    await quickAdd.trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.repo-source-row')).toHaveLength(before + 1)
    // 已有空白新行时再次点击只定位，不再堆一行空行
    await quickAdd.trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.repo-source-row')).toHaveLength(before + 1)
    wrapper.unmount()

    vi.mocked(getRepositorySettings).mockResolvedValue(makeRepo({ sources: [] }))
    window.history.replaceState({}, '', '/#/settings?tab=apphub-apps&addRepo=1')
    const second = await mountSettings()
    await flushPromises()
    expect(second.findAll('.repo-source-row')).toHaveLength(1)
    // 只摘掉 addRepo，保留 tab=apphub-apps
    expect(window.location.hash).not.toContain('addRepo=1')
    expect(window.location.hash).toContain('tab=apphub-apps')
    second.unmount()
  })

  it('中文 URL 直接填、名称可默认；公开源令牌禁用且不提交、隐藏写令牌；保存后刷新并反馈条数', async () => {
    const created = makeRepo({
      unlocked: true,
      has_token: false,
      token_mask: '',
      sources: [
        {
          id: 'src-cn',
          name: '192.0.2.5:9000',
          url: 'http://192.0.2.5:9000/测试仓库',
          protocol: 'appbox',
          enabled: true,
          is_public: true,
        },
      ],
    })
    vi.mocked(getRepositorySettings)
      .mockResolvedValueOnce(makeRepo({ unlocked: false, has_token: false, token_mask: '', sources: [] }))
      .mockResolvedValueOnce(created)
    vi.mocked(updateRepositorySettings).mockResolvedValue(created)
    vi.mocked(refreshRepositories).mockResolvedValue({
      refreshed: [{ source_id: 'src-cn', ok: true, count: 135, error: '' }],
    })

    const wrapper = await mountSettings()
    await wrapper.find('.repo-source-add').trigger('click')
    const row = wrapper.find('.repo-source-row')
    await row.find('.repo-source-url').setValue('http://192.0.2.5:9000/测试仓库')
    await row.find('.repo-source-token').setValue('should-not-submit')
    await row.find('.repo-source-write-token').setValue('should-not-push')
    await row.find('.repo-source-public').setValue(true)
    await flushPromises()

    expect((row.find('.repo-source-token').element as HTMLInputElement).disabled).toBe(true)
    expect(row.find('.repo-source-write-token').exists()).toBe(false)

    await wrapper.find('.repo-save').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(updateRepositorySettings).toHaveBeenCalledTimes(1)
    const body = vi.mocked(updateRepositorySettings).mock.calls[0][0]
    expect(body.sources).toHaveLength(1)
    expect(body.sources[0]).toMatchObject({
      name: '192.0.2.5:9000',
      url: 'http://192.0.2.5:9000/测试仓库',
      protocol: 'appbox',
      enabled: true,
      is_public: true,
    })
    expect(body.sources[0].token).toBeUndefined()
    expect(body.sources[0].write_token).toBeUndefined()
    expect(body.token).toBeUndefined()

    expect(refreshRepositories).toHaveBeenCalledWith()
    const feedback = wrapper.find('[data-testid="repo-save-feedback"]')
    expect(feedback.text()).toContain('仓库设置已保存')
    expect(feedback.text()).toContain('成功 1 个源')
    expect(feedback.text()).toContain('共 135 条')
    expect(toasts('success').join()).toContain('目录刷新：成功 1 个源，共 135 条')
    expect(wrapper.find('.repo-refresh-catalog').exists()).toBe(true)
    wrapper.unmount()
  })

  it('已有公开源行隐藏写令牌并禁用读令牌（公开源只读，不参与推送）', async () => {
    const wrapper = await mountSettings()
    const rows = wrapper.findAll('.repo-source-row')
    expect(rows).toHaveLength(2)
    expect((rows[1].find('.repo-source-token').element as HTMLInputElement).disabled).toBe(true)
    expect(rows[1].find('.repo-source-write-token').exists()).toBe(false)
    wrapper.unmount()
  })

  it('私有源仍需令牌：没有默认令牌时拦下保存，填读令牌后才提交', async () => {
    const created = makeRepo({
      unlocked: true,
      has_token: false,
      token_mask: '',
      sources: [
        {
          id: 'src-p',
          name: '私有源',
          url: 'http://192.0.2.9:8000',
          protocol: 'appbox',
          enabled: true,
          is_public: false,
          token_mask: 'se****',
        },
      ],
    })
    vi.mocked(getRepositorySettings)
      .mockResolvedValueOnce(makeRepo({ unlocked: false, has_token: false, token_mask: '', sources: [] }))
      .mockResolvedValueOnce(created)
    vi.mocked(updateRepositorySettings).mockResolvedValue(created)

    const wrapper = await mountSettings()
    await wrapper.find('.repo-source-add').trigger('click')
    const row = wrapper.find('.repo-source-row')
    await row.find('.repo-source-name').setValue('私有源')
    await row.find('.repo-source-url').setValue('http://192.0.2.9:8000')

    await wrapper.find('.repo-save').trigger('click')
    await flushPromises()
    expect(updateRepositorySettings).not.toHaveBeenCalled()
    expect(toasts('warning').join()).toContain('私有源')
    expect(toasts('warning').join()).toContain('读令牌')

    await row.find('.repo-source-token').setValue('secret-read')
    await wrapper.find('.repo-save').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(updateRepositorySettings).toHaveBeenCalledTimes(1)
    const body = vi.mocked(updateRepositorySettings).mock.calls[0][0]
    expect(body.sources[0]).toMatchObject({
      name: '私有源',
      url: 'http://192.0.2.9:8000',
      is_public: false,
      token: 'secret-read',
    })
    wrapper.unmount()
  })

  it('保存后刷新失败时显示失败源数与错误，并保留「立即刷新目录」重试入口', async () => {
    const created = makeRepo({
      unlocked: true,
      sources: [
        {
          id: 'src-1',
          name: '内网源',
          url: 'http://127.0.0.1:5090',
          protocol: 'native',
          enabled: true,
          is_public: false,
        },
      ],
    })
    vi.mocked(getRepositorySettings)
      .mockResolvedValueOnce(makeRepo({ unlocked: false }))
      .mockResolvedValueOnce(created)
    vi.mocked(updateRepositorySettings).mockResolvedValue(created)
    vi.mocked(refreshRepositories).mockResolvedValue({
      refreshed: [{ source_id: 'src-1', ok: false, count: 0, error: '连接超时' }],
    })

    const wrapper = await mountSettings()
    await wrapper.find('.repo-save').trigger('click')
    await flushPromises()
    await flushPromises()

    const feedback = wrapper.find('[data-testid="repo-save-feedback"]')
    expect(feedback.text()).toContain('成功 0 个源')
    expect(feedback.text()).toContain('失败 1 个源')
    expect(feedback.text()).toContain('连接超时')
    expect(feedback.find('.repo-refresh-summary').classes()).toContain('is-bad')
    expect(wrapper.find('.repo-source-status').text()).toContain('连接失败：连接超时')

    await wrapper.find('.repo-refresh-after-save').trigger('click')
    await flushPromises()
    expect(refreshRepositories).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })
})

describe('应用和仓库：资源服务', () => {
  it('保存开关/地址/端口/允许上传，并展示运行状态', async () => {
    vi.mocked(updatePublishingSettings).mockResolvedValue(
      makePublishing({
        settings: { enabled: true, bind_host: '0.0.0.0', bind_port: 5093, allow_upload: true },
        server: { running: true, host: '0.0.0.0', port: 5093, error: '' },
      }),
    )
    const wrapper = await mountSettings()
    await selectTab(wrapper, 'service')

    expect(wrapper.text()).toContain('未运行')
    await wrapper.find('input[aria-label="资源服务监听地址"]').setValue('0.0.0.0')
    await wrapper.find('input[aria-label="资源服务端口"]').setValue('5093')
    await wrapper.find('.pub-enabled').setValue(true)
    await wrapper.find('.pub-allow-upload').setValue(true)
    await wrapper.find('.pub-save').trigger('click')
    await flushPromises()

    expect(updatePublishingSettings).toHaveBeenCalledWith({
      enabled: true,
      bind_host: '0.0.0.0',
      bind_port: 5093,
      allow_upload: true,
      public_url: '',
    })
    expect(wrapper.text()).toContain('已监听 0.0.0.0:5093')
    expect(toasts('success').join()).toContain('已保存资源服务设置')

    wrapper.unmount()
  })

  it('保存失败时显示错误提示', async () => {
    vi.mocked(updatePublishingSettings).mockRejectedValue(new Error('端口已被占用'))
    const wrapper = await mountSettings()
    await selectTab(wrapper, 'service')
    await wrapper.find('.pub-save').trigger('click')
    await flushPromises()
    expect(toasts('error').join()).toContain('端口已被占用')
    wrapper.unmount()
  })
})

describe('应用和仓库：发布与分享', () => {
  it('保存对外地址、下架发布项、创建/复制/撤销分享，并可用发布与推送端点', async () => {
    const item = {
      id: 'pub-1',
      install_id: 'inst-1',
      name: '演示应用',
      version: '1.0',
      category: '',
      description: '',
      entry: 'run.py',
      digest: 'abcdef1234567890',
      size_bytes: 10,
      filename: 'demo.zip',
      visible: true,
      created_at: 1,
      deleted_at: null,
    }
    const share = {
      id: 'sh-1',
      label: '给测试机',
      permission: 'read',
      scopes: [],
      token_prefix: 'tok12345',
      created_at: 1,
      expires_at: null,
      revoked_at: null,
    }
    const withItems = makePublishing({
      settings: { enabled: true, bind_host: '127.0.0.1', bind_port: 5092, allow_upload: false, public_url: 'http://192.0.2.10:5092' },
      server: { running: true, host: '127.0.0.1', port: 5092, error: '' },
      items: [item],
      shares: [],
    })
    const withShares = makePublishing({ ...withItems, shares: [share] })
    vi.mocked(getPublishing).mockResolvedValueOnce(withItems).mockResolvedValue(withShares)
    vi.mocked(updatePublishingSettings).mockResolvedValue(withItems)
    vi.mocked(deletePublishedItem).mockResolvedValue(item)
    vi.mocked(createShare).mockResolvedValue({
      share,
      config_text: '{"format":"apphub-config-v1","sources":[]}',
      token: 'tok123456789',
    })
    vi.mocked(revokeShare).mockResolvedValue({ ...share, revoked_at: 2 })
    vi.mocked(listApps).mockResolvedValue({
      apps: [
        {
          id: 'demo',
          name: '演示应用',
          category: '',
          description: '',
          icon: '',
          active_install_id: 'inst-1',
          has_bundle: false,
          bundle_services: [],
          installs: [
            {
              id: 'inst-1',
              app_id: 'demo',
              version: '1.0',
              name: '演示应用',
              kind: 'copy',
              install_path: 'D:/apps/demo',
              entry: 'run.py',
              args: [],
              category: '',
              description: '',
              icon: '',
              source_id: '',
              source_url: '',
              digest: '',
              size_bytes: 10,
              risk: '',
              active: true,
              has_bundle: false,
              bundle_services: [],
            },
          ],
        },
      ],
      categories: [],
    })
    vi.mocked(createPublishedItem).mockResolvedValue(item)
    vi.mocked(pushInstall).mockResolvedValue({ digest: 'abcdef1234567890', source_id: 'src-1' })
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    })

    const wrapper = await mountSettings()

    await selectTab(wrapper, 'service')
    await wrapper.find('input[aria-label="资源服务对外访问地址"]').setValue('http://192.0.2.10:5092')
    await wrapper.find('.pub-save').trigger('click')
    await flushPromises()
    expect(updatePublishingSettings).toHaveBeenCalledWith(
      expect.objectContaining({ public_url: 'http://192.0.2.10:5092' }),
    )

    await selectTab(wrapper, 'publishing')
    expect(wrapper.text()).toContain('演示应用')

    await wrapper.find('.pub-create-item').trigger('click')
    await flushPromises()
    expect(ElMessageBox.confirm).toHaveBeenCalled()
    expect(createPublishedItem).toHaveBeenCalledWith(
      expect.objectContaining({ install_id: 'inst-1', version: '1.0' }),
    )
    await wrapper.find('.pub-push').trigger('click')
    await flushPromises()
    expect(pushInstall).toHaveBeenCalledWith({ install_id: 'inst-1', source_id: 'src-1' })
    expect(toasts('success').join()).toContain('已推送')

    await wrapper.find('.pub-delete-item').trigger('click')
    await flushPromises()
    expect(deletePublishedItem).toHaveBeenCalledWith('pub-1')

    await wrapper.find('.share-label').setValue('给测试机')
    await wrapper.find('.pub-create-share').trigger('click')
    await flushPromises()
    expect(createShare).toHaveBeenCalledWith(expect.objectContaining({ label: '给测试机', permission: 'read' }))
    expect((wrapper.find('.share-config-text').element as HTMLTextAreaElement).value).toContain('apphub-config-v1')
    await wrapper.find('.copy-share-config').trigger('click')
    await flushPromises()
    expect(toasts('success').join()).toContain('已复制分享配置')

    await wrapper.find('.revoke-share').trigger('click')
    await flushPromises()
    expect(revokeShare).toHaveBeenCalledWith('sh-1')
    wrapper.unmount()
  })
})

describe('应用和仓库：复制配置与粘贴替换', () => {
  it('复制配置：可选包含密钥，生成文本并写入剪贴板', async () => {
    const writeText = vi.fn(async () => undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })
    vi.mocked(exportRepoConfig).mockResolvedValue({
      text: '{"format":"apphub-config-v1","sources":[]}',
    })

    const wrapper = await mountSettings()
    await selectTab(wrapper, 'backup')
    await wrapper.find('.config-include-secrets').setValue(true)
    await wrapper.find('.config-export-btn').trigger('click')
    await flushPromises()

    expect(exportRepoConfig).toHaveBeenCalledWith(true)
    expect(writeText).toHaveBeenCalledWith('{"format":"apphub-config-v1","sources":[]}')
    const area = wrapper.find('textarea[aria-label="导出的配置文本"]').element as HTMLTextAreaElement
    expect(area.value).toContain('apphub-config-v1')
    expect(toasts('success').join()).toContain('已复制配置')

    wrapper.unmount()
  })

  it('粘贴替换：必须预览当前文本后才能确认；确认后整体替换', async () => {
    const pasted = '{"format":"apphub-config-v1","sources":[{"name":"新源"}]}'
    vi.mocked(previewRepoConfig).mockResolvedValue({
      added: [{ name: '新源', url: 'http://new' }],
      updated: [{ name: '改源' }],
      removed: [{ name: '旧源' }],
      token_changes: ['源「内网源」读令牌将更新'],
      warnings: ['公开源不支持写令牌'],
    })
    const imported = makeRepo({
      unlocked: true,
      sources: [{ id: 'src-new', name: '新源', url: 'http://new', protocol: 'native', enabled: true }],
    })
    vi.mocked(importRepoConfig).mockResolvedValue(imported)
    vi.mocked(getRepositorySettings)
      .mockResolvedValueOnce(makeRepo())
      .mockResolvedValue(imported)

    const wrapper = await mountSettings()
    await selectTab(wrapper, 'backup')
    await wrapper.find('textarea[aria-label="粘贴仓库配置文本"]').setValue(pasted)

    // 未预览直接确认：拦下并不发请求
    await wrapper.find('.config-import-btn').trigger('click')
    await flushPromises()
    expect(importRepoConfig).not.toHaveBeenCalled()
    expect(toasts('warning').join()).toContain('请先预览')

    await wrapper.find('.config-preview-btn').trigger('click')
    await flushPromises()
    expect(previewRepoConfig).toHaveBeenCalledWith(pasted)
    const preview = wrapper.find('[data-testid="config-preview"]')
    expect(preview.text()).toContain('新源')
    expect(preview.text()).toContain('改源')
    expect(preview.text()).toContain('旧源')
    expect(preview.text()).toContain('读令牌将更新')
    expect(preview.text()).toContain('公开源不支持写令牌')

    await wrapper.find('.config-import-btn').trigger('click')
    await flushPromises()
    expect(importRepoConfig).toHaveBeenCalledWith(pasted)
    expect(toasts('success').join()).toContain('已替换仓库配置')
    expect(getRepositorySettings).toHaveBeenCalledTimes(2)
    // 替换后表单按返回的 settings 回填（切回资源源子 Tab 查看）
    await selectTab(wrapper, 'sources')
    expect((wrapper.find('.repo-source-name').element as HTMLInputElement).value).toBe('新源')
    expect((wrapper.find('.repo-refresh-catalog').element as HTMLButtonElement).disabled).toBe(false)

    wrapper.unmount()
  })

  it('恢复上次配置：确认后调用 restore 并回填', async () => {
    const restored = makeRepo({
      unlocked: true,
      sources: [{ id: 'src-old', name: '恢复的源', url: 'http://old', protocol: 'appbox', enabled: true }],
    })
    vi.mocked(restoreRepoConfig).mockResolvedValue(restored)
    const wrapper = await mountSettings()
    await selectTab(wrapper, 'backup')

    await wrapper.find('.config-restore-btn').trigger('click')
    await flushPromises()

    expect(ElMessageBox.confirm).toHaveBeenCalled()
    expect(restoreRepoConfig).toHaveBeenCalled()
    expect(toasts('success').join()).toContain('已恢复上次配置')
    await selectTab(wrapper, 'sources')
    expect((wrapper.find('.repo-source-name').element as HTMLInputElement).value).toBe('恢复的源')

    wrapper.unmount()
  })
})

describe('应用和仓库：插件包处理', () => {
  it('默认勾选两项偏好；保存时按 GET 返回的 fingerprint 发 PUT', async () => {
    vi.mocked(request)
      .mockResolvedValueOnce({ values: {}, secrets: {}, fingerprint: 'fp-1' })
      .mockResolvedValueOnce({
        values: { auto_deploy_plugins: true, auto_enable_plugins: false },
        secrets: {},
        fingerprint: 'fp-2',
      })
    const wrapper = await mountSettings()
    await selectTab(wrapper, 'packages')

    const deploy = wrapper.find('.plugin-pref-auto-deploy').element as HTMLInputElement
    const enable = wrapper.find('.plugin-pref-auto-enable').element as HTMLInputElement
    expect(deploy.checked).toBe(true)
    expect(enable.checked).toBe(true)
    expect(wrapper.text()).toContain('apphub.yaml')
    expect(wrapper.text()).toContain('format: apphub-plugin')
    expect(wrapper.text()).toContain('单次下载确认弹窗仍可覆盖')

    await wrapper.find('.plugin-pref-auto-enable').setValue(false)
    await wrapper.find('.plugin-pref-save').trigger('click')
    await flushPromises()

    expect(request).toHaveBeenCalledWith('/api/plugins/apphub-apps/settings')
    expect(request).toHaveBeenLastCalledWith('/api/plugins/apphub-apps/settings', {
      method: 'PUT',
      body: {
        patch: { auto_deploy_plugins: true, auto_enable_plugins: false },
        fingerprint: 'fp-1',
      },
    })
    expect(toasts('success').join()).toContain('已保存插件包处理偏好')
    wrapper.unmount()
  })

  it('读取或保存失败时给出错误提示', async () => {
    vi.mocked(request).mockRejectedValueOnce(new Error('插件设置读取失败'))
    const wrapper = await mountSettings()
    await selectTab(wrapper, 'packages')
    expect(wrapper.text()).toContain('插件设置读取失败')
    wrapper.unmount()

    // 重新挂载：GET 成功拿到 fingerprint，PUT 时后端回指纹冲突
    vi.mocked(request).mockResolvedValueOnce({ values: {}, fingerprint: 'fp-1' })
    vi.mocked(request).mockRejectedValueOnce(new Error('设置文件已被外部修改'))
    const second = await mountSettings()
    await selectTab(second, 'packages')
    await second.find('.plugin-pref-save').trigger('click')
    await flushPromises()
    expect(toasts('error').join()).toContain('设置文件已被外部修改')
    second.unmount()
  })
})
