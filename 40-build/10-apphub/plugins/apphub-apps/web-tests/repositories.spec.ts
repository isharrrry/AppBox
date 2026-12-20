import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox } from 'element-plus'
import Repositories from '../web-src/Repositories.vue'
import type { CatalogItem, CatalogResult, RepositorySettings } from '../web-src/api/repositories'
import {
  addRepositoryItem,
  getRepositorySettings,
  listRepositories,
  refreshRepositories,
  removeRepositoryItem,
} from '../web-src/api/repositories'
import type { TransferView } from '../web-src/api/transfers'
import {
  cancelTransfer,
  cleanupTransfer,
  clearTransferHistory,
  listTransfers,
  pauseTransfer,
  resumeTransfer,
  startDownload,
} from '../web-src/api/transfers'
import { listApps, openApp } from '../web-src/api/apps'

/**
 * 仓库一屏：
 * - 未解锁时直接访问给「仓库未解锁」引导；
 * - 解锁后目录能分页、筛选、下载、暂停、继续、取消、清理失败、打开；
 * - 顶部与设置页都有醒目的「添加仓库」入口；
 * - 手动条目只允许同源 ZIP、只移除 manual 条目，任务区在目录上方。
 *
 * 迁入说明（原 `web/tests/repositories.spec.ts` 共 12 条）：
 * - 迁入 10 条仓库屏用例；
 * - 原文件另有 2 条「外壳导航：仓库按解锁状态显示/隐藏」用例，测的是壳 `App.vue` +
 *   `Shell.vue` + `router` 的导航/搜索联动（由壳 `dynamic-nav.spec.ts` 覆盖通用过滤规则，
 *   仓库的 `visibleWhen: repo.unlocked` 由后端求值下发 `visible`）；它不属于插件组件，
 *   按 §4.8 不跨插件/跨壳 import，因此不迁入本文件。
 */

vi.mock('../web-src/api/repositories', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/repositories')>()
  return {
    ...actual,
    getRepositorySettings: vi.fn(),
    listRepositories: vi.fn(),
    refreshRepositories: vi.fn(),
    addRepositoryItem: vi.fn(),
    removeRepositoryItem: vi.fn(),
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
    kind: 'app',
    state: 'downloading',
    total_bytes: 1024 * 1024,
    received_bytes: 512 * 1024,
    speed_bps: 256 * 1024,
    error: '',
    install_id: '',
    digest_expected: 'abc123',
    digest_actual: '',
    created_at: 1_800_000_000,
    updated_at: 1_800_000_010,
    ...patch,
  }
}

async function mountRepositories() {
  const wrapper = mount(Repositories)
  await flushPromises()
  return wrapper
}

function toasts(kind: 'error' | 'warning' | 'success' | 'info'): string[] {
  return vi.mocked(ElMessage[kind]).mock.calls.map((call) => String(call[0]))
}

function jsonResponse(data: unknown, code = 0, message = 'ok'): Response {
  return {
    status: 200,
    json: async () => ({ code, message, data, trace_id: 'test' }),
  } as unknown as Response
}

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.clear()
  // 下载确认弹窗会读 `/api/plugins/apphub-apps/settings` 决定默认勾选；
  // 仓库用例不测插件设置，统一给默认 auto_deploy_plugins=true。
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      jsonResponse({ values: { auto_deploy_plugins: true, auto_enable_plugins: true } }),
    ),
  )
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
  vi.mocked(listTransfers).mockResolvedValue({ tasks: [] })
  vi.mocked(listRepositories).mockResolvedValue(makeCatalog())
  vi.mocked(getRepositorySettings).mockResolvedValue(makeSettings())
  vi.mocked(refreshRepositories).mockResolvedValue({
    refreshed: [{ source_id: 'src-1', ok: true, count: 3, error: '' }],
  })
})

describe('仓库：未解锁引导与添加仓库入口', () => {
  it('settings.unlocked=false 时直接访问 /repositories 显示「仓库未解锁」并引导去设置；顶部仍有添加仓库入口', async () => {
    vi.mocked(getRepositorySettings).mockResolvedValue(makeSettings({ unlocked: false }))
    const wrapper = await mountRepositories()

    const text = wrapper.text()
    expect(text).toContain('仓库未解锁')
    expect(text).toContain('去设置')
    expect(wrapper.find('.repo-add-repo').text()).toContain('添加仓库')
    expect(wrapper.find('.repo-add-repo').attributes('href')).toContain('/settings')
    expect(wrapper.find('.repo-add-repo').attributes('href')).toContain('addRepo=1')
    // 未解锁不该白打目录/传输接口
    expect(listRepositories).not.toHaveBeenCalled()
    expect(listTransfers).not.toHaveBeenCalled()

    wrapper.unmount()
  })
})

describe('仓库：目录、筛选、分页与下载动作', () => {
  it('解锁后显示醒目的「添加仓库」、来源筛选、目录行与下载按钮；任务区排在目录上面', async () => {
    const wrapper = await mountRepositories()

    const text = wrapper.text()
    expect(text).toContain('示例应用')
    expect(text).toContain('内网源')
    expect(text).toContain('未下载')
    expect(wrapper.find('.repo-add-repo').text()).toContain('添加仓库')
    expect(wrapper.find('select[aria-label="按资源源筛选"]').exists()).toBe(true)
    expect(wrapper.find('select[aria-label="按分类筛选"]').text()).toContain('工具')
    expect(wrapper.find('.repo-download').exists()).toBe(true)
    const html = wrapper.html()
    expect(html.indexOf('repo-tasks-card')).toBeGreaterThan(-1)
    expect(html.indexOf('repo-tasks-card')).toBeLessThan(html.indexOf('repo-catalog-card'))

    wrapper.unmount()
  })

  it('清单超过一页时可翻页；分类下拉补齐后面页的分类；筛选回到第一页', async () => {
    const firstPage = Array.from({ length: 50 }, (_, index) =>
      makeItem({ app_key: `app-${index}`, name: `应用${index}`, category: '第一页分类' }),
    )
    const secondPage = [
      makeItem({ app_key: 'app-100', name: '第二页应用', category: '第二页分类' }),
    ]
    vi.mocked(listRepositories).mockImplementation(async (query = {}) => {
      return makeCatalog(query.page === 2 ? secondPage : firstPage, {
        total: 135, categories: ['第一页分类', '第二页分类'],
      })
    })

    const wrapper = await mountRepositories()

    // 后端返回整个目录的分类，第二页才出现的分类也能选
    expect(wrapper.find('select[aria-label="按分类筛选"]').text()).toContain('第二页分类')
    expect(wrapper.find('[data-testid="repo-pager"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('共 135 项')
    expect(wrapper.find('.repo-page-info').text()).toContain('第 1 / 3 页')
    expect(wrapper.find('.repo-prev-page').attributes('disabled')).toBeDefined()
    expect(listRepositories).toHaveBeenCalledWith(expect.objectContaining({ page: 1, page_size: 50 }))
    expect(listRepositories).not.toHaveBeenCalledWith(expect.objectContaining({ page_size: 500 }))

    await wrapper.find('.repo-next-page').trigger('click')
    await flushPromises()
    expect(listRepositories).toHaveBeenCalledWith(expect.objectContaining({ page: 2, page_size: 50 }))
    expect(wrapper.find('[data-app-key="app-100"]').exists()).toBe(true)
    expect(wrapper.find('.repo-page-info').text()).toContain('第 2 / 3 页')

    // 改筛选条件自动回到第一页
    await wrapper.find('select[aria-label="按资源源筛选"]').setValue('src-1')
    await flushPromises()
    const lastQuery = vi.mocked(listRepositories).mock.calls.at(-1)?.[0]
    expect(lastQuery).toMatchObject({ page: 1, source_id: 'src-1' })

    wrapper.unmount()
  })

  it('下载→暂停→继续→取消→清理失败，依次调用传输端点并更新任务区状态', async () => {
    let tasks: TransferView[] = []
    vi.mocked(listTransfers).mockImplementation(async () => ({ tasks }))
    vi.mocked(startDownload).mockImplementation(async () => {
      tasks = [makeTask({ state: 'downloading' })]
      return tasks[0]
    })
    vi.mocked(pauseTransfer).mockImplementation(async () => {
      tasks = [makeTask({ state: 'paused' })]
      return tasks[0]
    })
    vi.mocked(resumeTransfer).mockImplementation(async () => {
      tasks = [makeTask({ state: 'downloading' })]
      return tasks[0]
    })
    vi.mocked(cancelTransfer).mockImplementation(async () => {
      tasks = [makeTask({ state: 'canceled', error: '清理失败：文件占用' })]
      return tasks[0]
    })
    vi.mocked(cleanupTransfer).mockImplementation(async () => {
      tasks = [makeTask({ state: 'canceled', error: '' })]
      return tasks[0]
    })

    const wrapper = await mountRepositories()

    await wrapper.find('.repo-download').trigger('click')
    await flushPromises()
    expect(wrapper.find('.repo-download-confirm').exists()).toBe(true)
    await wrapper.find('.repo-download-confirm').trigger('click')
    await flushPromises()
    expect(startDownload).toHaveBeenCalledWith(
      expect.objectContaining({ source_id: 'src-1', app_key: 'demo', version: '1.0.0' }),
    )
    const taskCard = () => wrapper.find('.repo-tasks-card .repo-task')
    expect(taskCard().exists()).toBe(true)
    expect(wrapper.find('.repo-tasks-card').text()).toContain('下载中')
    expect(taskCard().text()).toContain('512.0 KB')
    expect(taskCard().text()).toContain('256.0 KB/s')

    await wrapper.find('.repo-tasks-card .repo-task-pause').trigger('click')
    await flushPromises()
    expect(pauseTransfer).toHaveBeenCalledWith('task-1')
    expect(wrapper.find('.repo-tasks-card').text()).toContain('已暂停')

    await wrapper.find('.repo-tasks-card .repo-task-resume').trigger('click')
    await flushPromises()
    expect(resumeTransfer).toHaveBeenCalledWith('task-1')
    expect(wrapper.find('.repo-tasks-card').text()).toContain('下载中')

    await wrapper.find('.repo-tasks-card .repo-task-cancel').trigger('click')
    await flushPromises()
    expect(cancelTransfer).toHaveBeenCalledWith('task-1')
    expect(wrapper.find('.repo-tasks-card').text()).toContain('已取消')
    expect(wrapper.find('.repo-tasks-card .repo-task-cleanup').exists()).toBe(true)
    expect(taskCard().text()).toContain('清理失败：文件占用')

    await wrapper.find('.repo-tasks-card .repo-task-cleanup').trigger('click')
    await flushPromises()
    expect(cleanupTransfer).toHaveBeenCalledWith('task-1')
    expect(toasts('success').join()).toContain('已清理失败任务')

    wrapper.unmount()
  })

  it('已安装条目显示「打开」，按 install_id 找到应用后调用 openApp', async () => {
    vi.mocked(listRepositories).mockResolvedValue(
      makeCatalog([makeItem({ installed: true, install_id: 'inst-1', app_key: 'demo' })]),
    )
    vi.mocked(listApps).mockResolvedValue({
      apps: [
        {
          id: 'demo-app',
          name: '示例应用',
          category: '工具',
          description: '',
          icon: '',
          active_install_id: 'inst-1',
          installs: [],
          has_bundle: false,
          bundle_services: [],
        },
      ],
      categories: [],
    })
    vi.mocked(openApp).mockResolvedValue({ opened: true, method: 'process', path: 'D:/apps/demo/demo.exe' })

    const wrapper = await mountRepositories()
    expect(wrapper.text()).toContain('已安装，可打开')
    expect(wrapper.find('.repo-download').exists()).toBe(false)

    await wrapper.find('.repo-open').trigger('click')
    await flushPromises()

    expect(listApps).toHaveBeenCalled()
    expect(openApp).toHaveBeenCalledWith('demo-app', { install_id: 'inst-1' })
    expect(toasts('success').join()).toContain('已打开')

    wrapper.unmount()
  })

  it('刷新目录调用 refresh 端点并汇报成功源数与成功条数', async () => {
    vi.mocked(refreshRepositories).mockResolvedValue({
      refreshed: [{ source_id: 'src-1', ok: true, count: 3, error: '' }],
    })
    const wrapper = await mountRepositories()

    await wrapper.find('.repo-refresh-directory').trigger('click')
    await flushPromises()

    expect(refreshRepositories).toHaveBeenCalledWith(undefined)
    const successText = toasts('success').join()
    expect(successText).toContain('已刷新 1 个资源源')
    expect(successText).toContain('成功 1 个源')
    expect(successText).toContain('共 3 条')
    expect(wrapper.find('[data-testid="repo-refresh-summary"]').text()).toContain('成功 1 个源')
    expect(wrapper.find('[data-testid="repo-refresh-summary"]').text()).toContain('共 3 条')
    expect(listRepositories).toHaveBeenCalledWith(expect.objectContaining({ page: 1, page_size: 50 }))

    wrapper.unmount()
  })

  it('刷新目录部分失败时显示失败源数与错误原因', async () => {
    vi.mocked(refreshRepositories).mockResolvedValue({
      refreshed: [
        { source_id: 'src-1', ok: true, count: 5, error: '' },
        { source_id: 'src-2', ok: false, count: 0, error: '401 未授权' },
      ],
    })
    const wrapper = await mountRepositories()

    await wrapper.find('.repo-refresh-directory').trigger('click')
    await flushPromises()

    const warningText = toasts('warning').join()
    expect(warningText).toContain('成功 1 个源')
    expect(warningText).toContain('失败 1 个源')
    expect(warningText).toContain('401 未授权')
    const banner = wrapper.find('[data-testid="repo-refresh-summary"]')
    expect(banner.classes()).toContain('bad')
    expect(banner.text()).toContain('失败 1 个源')
    expect(banner.text()).toContain('401 未授权')

    wrapper.unmount()
  })
})

describe('仓库：手动直链条目', () => {
  it('只接受同源 ZIP；不能覆盖远端；手动条目可移除且远端条目没有移除按钮', async () => {
    const remote = makeItem({ app_key: 'remote', version: '1.0.0', name: '远端应用', manual: false })
    const manual = makeItem({
      app_key: 'manual-one',
      version: '1.0',
      name: '手动演示',
      category: '手动添加',
      manual: true,
    })
    vi.mocked(listRepositories).mockResolvedValue(makeCatalog([remote, manual]))
    vi.mocked(addRepositoryItem).mockResolvedValue({
      source_id: 'src-1',
      app_key: 'manual-demo',
      version: '1.2',
      name: '手动演示',
    })
    vi.mocked(removeRepositoryItem).mockResolvedValue({
      source_id: 'src-1',
      app_key: 'manual-one',
      version: '1.0',
      removed: true,
    })

    const wrapper = await mountRepositories()

    expect(wrapper.find('[data-app-key="remote"] .repo-remove-manual').exists()).toBe(false)
    expect(wrapper.find('[data-app-key="manual-one"] .repo-manual-tag').exists()).toBe(true)
    expect(wrapper.find('[data-app-key="manual-one"] .repo-remove-manual').exists()).toBe(true)

    await wrapper.find('.repo-manual-toggle').trigger('click')
    await flushPromises()
    // 打开表单时默认选中第一个源
    expect((wrapper.find('[aria-label="手动条目资源源"]').element as HTMLSelectElement).value).toBe('src-1')
    await wrapper.find('[aria-label="手动条目应用标识"]').setValue('manual-demo')
    await wrapper.find('[aria-label="手动条目名称"]').setValue('手动演示')
    await wrapper.find('[aria-label="手动条目版本"]').setValue('1.2')

    // 跨源端口：拒绝
    await wrapper.find('[aria-label="手动条目下载地址"]').setValue('http://127.0.0.1:9999/demo.zip')
    await wrapper.find('.repo-manual-save').trigger('click')
    await flushPromises()
    expect(addRepositoryItem).not.toHaveBeenCalled()
    expect(toasts('warning').join()).toContain('同源')

    // 同源但不是 ZIP：拒绝
    await wrapper.find('[aria-label="手动条目下载地址"]').setValue('http://127.0.0.1:5090/demo.txt')
    await wrapper.find('.repo-manual-save').trigger('click')
    await flushPromises()
    expect(addRepositoryItem).not.toHaveBeenCalled()
    expect(toasts('warning').join()).toContain('ZIP')

    // 与远端条目同标识同版本：不允许覆盖远端
    await wrapper.find('[aria-label="手动条目应用标识"]').setValue('remote')
    await wrapper.find('[aria-label="手动条目版本"]').setValue('1.0.0')
    await wrapper.find('[aria-label="手动条目下载地址"]').setValue('http://127.0.0.1:5090/remote.zip')
    await wrapper.find('.repo-manual-save').trigger('click')
    await flushPromises()
    expect(addRepositoryItem).not.toHaveBeenCalled()
    expect(toasts('warning').join()).toContain('不能覆盖远端')

    // 中文路径的同源 ZIP 直链可以保存
    await wrapper.find('[aria-label="手动条目应用标识"]').setValue('manual-demo')
    await wrapper.find('[aria-label="手动条目版本"]').setValue('1.2')
    await wrapper.find('[aria-label="手动条目下载地址"]').setValue('http://127.0.0.1:5090/中文/演示.zip')
    await wrapper.find('.repo-manual-save').trigger('click')
    await flushPromises()
    expect(addRepositoryItem).toHaveBeenCalledWith(
      expect.objectContaining({
        source_id: 'src-1',
        app_key: 'manual-demo',
        name: '手动演示',
        version: '1.2',
        download_url: 'http://127.0.0.1:5090/中文/演示.zip',
      }),
    )
    expect(toasts('success').join()).toContain('已添加仓库条目')
    expect(wrapper.find('.repo-manual-form').exists()).toBe(false)

    // 移除手动条目：先确认，再按 source_id/app_key/version 提交
    await wrapper.find('[data-app-key="manual-one"] .repo-remove-manual').trigger('click')
    await flushPromises()
    expect(ElMessageBox.confirm).toHaveBeenCalled()
    expect(removeRepositoryItem).toHaveBeenCalledWith({
      source_id: 'src-1',
      app_key: 'manual-one',
      version: '1.0',
    })
    expect(toasts('success').join()).toContain('已移除手动条目')

    wrapper.unmount()
  })
})

describe('版本分组和历史任务', () => {
  it('同 key 多来源按数字倒序展开，操作命中原来源及版本', async () => {
    const entries = [makeItem({ version: '1.9' }), makeItem({ version: '1.10', source_id: 'src-2' }),
      makeItem({ version: '1.9', source_id: 'src-2' })]
    vi.mocked(listRepositories).mockResolvedValue(makeCatalog(entries, { total: 1, version_total: 3 }))
    vi.mocked(startDownload).mockResolvedValue(makeTask({ version: '1.10', source_id: 'src-2' }))
    const wrapper = await mountRepositories()
    expect(listRepositories).toHaveBeenCalledWith(expect.objectContaining({ grouped: true }))
    expect(wrapper.findAll('tbody tr')).toHaveLength(1)
    expect(wrapper.text()).toContain('1 个应用 · 3 条资源')
    expect(wrapper.find('.repo-group').text()).toContain('2 个版本')
    await wrapper.get('.repo-toggle-versions').trigger('click')
    const rows = wrapper.findAll('.repo-child')
    expect(rows.map(row => row.attributes('data-version'))).toEqual(['1.10', '1.9', '1.9'])
    await rows[0].get('.repo-download').trigger('click')
    await flushPromises()
    await wrapper.get('.repo-download-confirm').trigger('click')
    await flushPromises()
    expect(startDownload).toHaveBeenCalledWith(expect.objectContaining({ source_id: 'src-2', version: '1.10' }))
    expect(wrapper.findAll('.repo-child')).toHaveLength(3)
    await wrapper.get('.repo-group-action').trigger('click')
    expect(wrapper.findAll('.repo-child')).toHaveLength(0)
    wrapper.unmount()
  })

  it('完成及已清理取消项默认折叠，单条与批量清理都不会动活动、失败和待清理任务', async () => {
    let tasks = ['completed', 'canceled', 'paused', 'downloading', 'failed', 'queued'].map(state => makeTask({ id: state, state }))
    tasks.push(makeTask({ id: 'busy', state: 'canceled', cleanup_pending: true }))
    vi.mocked(listTransfers).mockImplementation(async () => ({ tasks }))
    vi.mocked(clearTransferHistory).mockImplementation(async ids => {
      tasks = tasks.filter(task => !ids.includes(task.id))
      return { removed: ids.length }
    })
    const wrapper = await mountRepositories()
    expect(wrapper.find('[data-task-id="busy"] .repo-task-cleanup').exists()).toBe(true)
    expect(wrapper.findAll('.repo-task')).toHaveLength(5)
    expect(wrapper.get('.repo-history-toggle').text()).toContain('已完成 1')
    await wrapper.get('.repo-history-toggle').trigger('click')
    expect(wrapper.findAll('.repo-task')).toHaveLength(7)
    vi.mocked(ElMessageBox.confirm).mockRejectedValueOnce('cancel')
    await wrapper.get('.repo-history-clear').trigger('click')
    await flushPromises()
    expect(clearTransferHistory).not.toHaveBeenCalled()
    await wrapper.get('[data-task-id="completed"] .repo-history-remove').trigger('click')
    await flushPromises()
    expect(clearTransferHistory).toHaveBeenCalledWith(['completed'])
    await wrapper.get('.repo-history-clear').trigger('click')
    await flushPromises()
    expect(clearTransferHistory).toHaveBeenLastCalledWith(['canceled'])
    expect(wrapper.find('.repo-history-toggle').exists()).toBe(false)
    expect(wrapper.findAll('.repo-task')).toHaveLength(5)
    wrapper.unmount()
  })

  it('钉盘条目展示完整路径、目录、包文件与 AppItem 描述，下载确认里同样可见', async () => {
    const item = makeItem({
      source_id: 'dd-src',
      source_name: '示例软件空间',
      app_key: 'DemoApp',
      version: '1.2.3',
      name: 'DemoApp',
      description: '钉盘应用包：旧兜底路径',
      init_file: 'DemoApp.exe',
      item_type: 3,
      rel_path: '示例子目录/DemoApp_1.2.3.zip',
      protocol: 'dingtalk',
      space_name: '示例软件空间',
      folder_path: '示例应用目录/示例子目录',
      zip_name: 'DemoApp_1.2.3.zip',
      full_path: '示例软件空间/示例应用目录/示例子目录/DemoApp_1.2.3.zip',
      yml_name: 'DemoApp_1.2.3.yml',
      source_kind: 'appitem',
    })
    vi.mocked(listRepositories).mockResolvedValue(
      makeCatalog([item], {
        sources: [
          {
            id: 'dd-src',
            name: '示例软件空间',
            protocol: 'dingtalk',
            enabled: true,
            is_public: false,
            last_ok_at: 1_800_000_000,
            last_error: '',
            stale: false,
            entry_count: 1,
          },
        ],
      }),
    )
    const wrapper = await mountRepositories()
    const path = wrapper.get('.repo-path').text()
    expect(path).toContain('钉盘路径')
    expect(path).toContain('示例软件空间')
    expect(path).toContain('示例应用目录/示例子目录')
    expect(path).toContain('DemoApp_1.2.3.zip')
    expect(wrapper.get('.repo-path-meta').text()).toContain('DemoApp_1.2.3.yml')
    // 旧缓存的默认“钉盘应用包：…”描述不再与独立路径行重复。
    expect(wrapper.find('.repo-desc').exists()).toBe(false)

    await wrapper.get('.repo-download').trigger('click')
    await flushPromises()
    const modalPath = wrapper.get('.repo-download-path').text()
    expect(modalPath).toContain('示例软件空间/示例应用目录/示例子目录/DemoApp_1.2.3.zip')
    expect(wrapper.text()).toContain('DemoApp_1.2.3.yml')
    wrapper.unmount()
  })
})
