import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElMessageBox } from 'element-plus'
import Apps from '../web-src/Apps.vue'
import type { AppView, InstallView } from '../web-src/api/apps'
import {
  activateVersion,
  copyPackage,
  importApp,
  importAppBox,
  listApps,
  openApp,
  patchApp,
  previewImportAppBox,
  uploadApp,
} from '../web-src/api/apps'
import {
  addDeployments,
  getDeployments,
  previewUninstall,
  removeDeployment,
  uninstallInstall,
} from '../web-src/api/deployments'
import { createPublishedItem, pushInstall } from '../web-src/api/publishing'
import { getRepositorySettings, listRepositories } from '../web-src/api/repositories'

/**
 * 应用一屏：列表/版本/打开、添加（上传/拖放/路径）、旧 AppBox 导入、
 * 卸载预览确认、部署服务加入/解绑、推送入口。
 *
 * 迁入说明（原 `web/tests/apps.spec.ts` 共 17 条）：
 * - 迁入 15 条应用屏用例；
 * - 原文件末尾另有 2 条「服务屏：应用托管服务标记与解绑」用例，被测组件是
 *   `Services.vue`（属 `apphub-services` 插件），不属于本插件；按 §4.8 禁止跨插件
 *   目录 import，因此不迁入本文件，改由 `apphub-services/web-tests/` 承接。
 */

vi.mock('../web-src/api/apps', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/apps')>()
  return {
    ...actual,
    listApps: vi.fn(),
    openApp: vi.fn(),
    copyPackage: vi.fn(),
    patchApp: vi.fn(),
    activateVersion: vi.fn(),
    uploadApp: vi.fn(),
    importApp: vi.fn(),
    previewImportAppBox: vi.fn(),
    importAppBox: vi.fn(),
  }
})

vi.mock('../web-src/api/deployments', () => ({
  getDeployments: vi.fn(),
  addDeployments: vi.fn(),
  removeDeployment: vi.fn(),
  previewUninstall: vi.fn(),
  uninstallInstall: vi.fn(),
}))

vi.mock('../web-src/api/publishing', () => ({
  pushInstall: vi.fn(),
  createPublishedItem: vi.fn(),
}))

vi.mock('../web-src/api/repositories', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../web-src/api/repositories')>()
  return {
    ...actual,
    getRepositorySettings: vi.fn(),
    listRepositories: vi.fn(),
  }
})

function makeInstall(patch: Partial<InstallView> = {}): InstallView {
  return {
    id: 'inst-1',
    app_id: 'demo',
    version: '1.0.0',
    name: '示例应用',
    kind: 'copy',
    install_path: 'D:/apphub/data/apps/demo/1.0.0',
    entry: 'demo.exe',
    args: [],
    category: '工具',
    description: '演示应用',
    icon: '',
    source_id: '',
    source_url: '',
    digest: '',
    size_bytes: 1024,
    risk: '',
    active: true,
    has_bundle: false,
    bundle_services: [],
    created_at: 1_800_000_000,
    updated_at: 1_800_000_100,
    ...patch,
  }
}

function makeApp(patch: Partial<AppView> = {}): AppView {
  return {
    id: 'demo',
    name: '示例应用',
    category: '工具',
    description: '演示应用',
    icon: '',
    active_install_id: 'inst-1',
    installs: [makeInstall()],
    has_bundle: false,
    bundle_services: [],
    ...patch,
  }
}

function toasts(kind: 'error' | 'warning' | 'success' | 'info'): string[] {
  return vi.mocked(ElMessage[kind]).mock.calls.map((call) => String(call[0]))
}

function menuEl(): HTMLElement | null {
  return document.querySelector<HTMLElement>('.app-options-menu')
}

function menuItems(): string[] {
  return Array.from(document.querySelectorAll<HTMLElement>('.app-options-menu .app-options-item'))
    .map((node) => node.textContent?.trim() ?? '')
}

async function clickMenuItem(selector: string): Promise<void> {
  const node = document.querySelector<HTMLElement>(`.app-options-menu ${selector}`)
  if (!node) throw new Error(`未找到菜单项：${selector}`)
  node.click()
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  document.querySelectorAll('.app-options-menu').forEach((node) => node.remove())
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'info').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue(undefined as never)
  vi.mocked(listApps).mockResolvedValue({ apps: [makeApp()], categories: ['工具'] })
  vi.mocked(getRepositorySettings).mockResolvedValue({
    unlocked: false,
    sources: [],
    resource_server: { enabled: false, bind_host: '127.0.0.1', bind_port: 5090, allow_upload: false },
    has_token: false,
  })
  vi.mocked(listRepositories).mockResolvedValue({
    unlocked: true,
    sources: [
      {
        id: 'src-1',
        name: '内网源',
        protocol: 'native',
        enabled: true,
        last_ok_at: 1,
        last_error: '',
        stale: false,
        entry_count: 1,
      },
    ],
    items: [],
    total: 0,
  })
})

async function mountApps() {
  const wrapper = mount(Apps)
  await flushPromises()
  await flushPromises()
  return wrapper
}

describe('应用：列表、打开与版本切换', () => {
  it('显示当前激活版本；打开调用 openApp；版本切换调用 activate 并更新当前版本', async () => {
    const twoInstalls = makeApp({
      installs: [
        makeInstall({ id: 'inst-1', version: '1.0.0', active: true }),
        makeInstall({ id: 'inst-2', version: '2.0.0', active: false }),
      ],
    })
    vi.mocked(listApps).mockResolvedValue({ apps: [twoInstalls], categories: ['工具'] })
    vi.mocked(openApp).mockResolvedValue({ opened: true, method: 'process', path: 'D:/apphub/demo.exe' })

    const wrapper = await mountApps()
    const row = wrapper.find('[data-app-id="demo"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('当前版本 1.0.0')
    // 未解锁仓库时不显示推送入口
    expect(row.find('.app-push').exists()).toBe(false)

    await row.find('.app-open').trigger('click')
    await flushPromises()
    expect(openApp).toHaveBeenCalledWith('demo', { install_id: 'inst-1' })
    expect(toasts('success').join()).toContain('已打开')

    const nextApp = makeApp({
      active_install_id: 'inst-2',
      installs: [
        makeInstall({ id: 'inst-1', version: '1.0.0', active: false }),
        makeInstall({ id: 'inst-2', version: '2.0.0', active: true }),
      ],
    })
    vi.mocked(activateVersion).mockResolvedValue(nextApp)
    const select = row.find('select[aria-label="切换应用版本"]')
    await select.setValue('inst-2')
    await select.trigger('change')
    await flushPromises()

    expect(activateVersion).toHaveBeenCalledWith('demo', 'inst-2')
    expect(wrapper.find('[data-app-id="demo"]').text()).toContain('当前版本 2.0.0')

    wrapper.unmount()
  })

  it('点击发布：确认后调用 createPublishedItem 并提示成功', async () => {
    vi.mocked(createPublishedItem).mockResolvedValue({
      id: 'pub-1',
      install_id: 'inst-1',
      name: '示例应用',
      version: '1.0.0',
      category: '',
      description: '',
      entry: 'demo.exe',
      digest: 'abcdef1234567890',
      size_bytes: 10,
      filename: 'demo.zip',
      visible: true,
      created_at: 1,
      deleted_at: null,
    })
    const wrapper = await mountApps()
    const btn = wrapper.find('.app-publish')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flushPromises()
    expect(ElMessageBox.confirm).toHaveBeenCalled()
    expect(createPublishedItem).toHaveBeenCalledWith(
      expect.objectContaining({ install_id: 'inst-1', version: '1.0.0' }),
    )
    expect(toasts('success').join()).toContain('已发布')
    wrapper.unmount()
  })

  it('仓库解锁后显示推送入口，选择目标源后调用 push 端点', async () => {
    vi.mocked(getRepositorySettings).mockResolvedValue({
      unlocked: true,
      sources: [],
      resource_server: { enabled: false, bind_host: '127.0.0.1', bind_port: 5090, allow_upload: false },
      has_token: true,
    })
    vi.mocked(pushInstall).mockResolvedValue({ digest: 'abcdef1234567890', source_id: 'src-1' })

    const wrapper = await mountApps()
    const pushBtn = wrapper.find('.app-push')
    expect(pushBtn.exists()).toBe(true)

    await pushBtn.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('内网源')
    await wrapper.find('.app-push-confirm').trigger('click')
    await flushPromises()

    expect(pushInstall).toHaveBeenCalledWith({ install_id: 'inst-1', source_id: 'src-1' })
    expect(toasts('success').join()).toContain('已推送')

    wrapper.unmount()
  })
})

describe('应用：选项菜单、复制包与修改属性', () => {
  it('条目菜单：打开所在目录/包所在目录透传 target，点外部关闭菜单', async () => {
    vi.mocked(openApp).mockResolvedValue({
      opened: true,
      method: 'folder',
      path: 'D:/apphub/data/apps/demo/1.0.0',
    })
    const wrapper = await mountApps()
    const row = wrapper.find('[data-app-id="demo"]')

    await row.find('.app-options').trigger('click')
    expect(menuEl()).toBeTruthy()
    expect(menuItems()).toEqual([
      '打开所在目录',
      '打开包所在目录',
      '复制包路径',
      '复制包到…',
      '修改属性',
    ])
    await clickMenuItem('.app-opt-open-dir')
    expect(openApp).toHaveBeenCalledWith('demo', { install_id: 'inst-1', target: 'install_dir' })
    expect(toasts('success').join()).toContain('已打开所在目录')
    expect(menuEl()).toBeNull()

    await row.find('.app-options').trigger('click')
    await clickMenuItem('.app-opt-package-dir')
    expect(openApp).toHaveBeenLastCalledWith('demo', {
      install_id: 'inst-1',
      target: 'package_dir',
    })
    expect(toasts('success').join()).toContain('已打开包所在目录')

    await row.find('.app-options').trigger('click')
    document.body.click()
    await flushPromises()
    expect(menuEl()).toBeNull()
    wrapper.unmount()
  })

  it('复制包路径写入剪贴板；复制包到指定目录调用 copyPackage 并关闭弹窗', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })
    vi.mocked(copyPackage).mockResolvedValue({
      copied: true,
      path: 'D:\\Backup\\示例应用_1.0.0.zip',
      filename: '示例应用_1.0.0.zip',
      size_bytes: 123,
      kind: 'zip',
    })
    const wrapper = await mountApps()
    const row = wrapper.find('[data-app-id="demo"]')

    await row.find('.app-options').trigger('click')
    await clickMenuItem('.app-opt-copy-path')
    expect(writeText).toHaveBeenCalledWith('D:/apphub/data/apps/demo/1.0.0')
    expect(toasts('success').join()).toContain('已复制包路径')

    await row.find('.app-options').trigger('click')
    await clickMenuItem('.app-opt-copy')
    await flushPromises()
    expect(wrapper.find('.app-copy-dest').exists()).toBe(true)
    await wrapper.find('.app-copy-dest').setValue('D:\\Backup')
    await wrapper.find('.app-copy-confirm').trigger('click')
    await flushPromises()
    expect(copyPackage).toHaveBeenCalledWith('demo', {
      install_id: 'inst-1',
      dest_dir: 'D:\\Backup',
    })
    expect(toasts('success').join()).toContain('已复制包')
    expect(wrapper.find('.app-copy-dest').exists()).toBe(false)
    Reflect.deleteProperty(navigator, 'clipboard')
    wrapper.unmount()
  })

  it('修改属性：保存后调用 patchApp 并更新卡片名称/分类/描述', async () => {
    vi.mocked(patchApp).mockResolvedValue(
      makeApp({ name: '新名称', category: '运维', description: '新描述' }),
    )
    const wrapper = await mountApps()
    const row = wrapper.find('[data-app-id="demo"]')
    await row.find('.app-options').trigger('click')
    await clickMenuItem('.app-opt-edit')
    await flushPromises()
    await wrapper.find('.app-edit-name').setValue('新名称')
    await wrapper.find('.app-edit-category').setValue('运维')
    await wrapper.find('.app-edit-description').setValue('新描述')
    await wrapper.find('.app-edit-save').trigger('click')
    await flushPromises()
    expect(patchApp).toHaveBeenCalledWith('demo', {
      name: '新名称',
      category: '运维',
      description: '新描述',
    })
    expect(toasts('success').join()).toContain('已保存应用属性')
    const updated = wrapper.find('[data-app-id="demo"]')
    expect(updated.text()).toContain('新名称')
    expect(updated.text()).toContain('新描述')
    expect(wrapper.text()).toContain('运维')
    expect(wrapper.find('.app-edit-save').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('应用：列表排序', () => {
  it('默认最近使用优先，可切换安装时间先后/分类名称/名称排序', async () => {
    const appA = makeApp({
      id: 'a',
      name: 'Alpha',
      category: 'beta',
      installed_at: 300,
      last_used_at: 0,
      created_at: 300,
      active_install_id: 'a1',
      installs: [makeInstall({ id: 'a1', app_id: 'a', created_at: 300, updated_at: 300 })],
    })
    const appB = makeApp({
      id: 'b',
      name: 'Beta',
      category: 'zeta',
      installed_at: 100,
      last_used_at: 0,
      created_at: 100,
      active_install_id: 'b1',
      installs: [makeInstall({ id: 'b1', app_id: 'b', created_at: 100, updated_at: 100 })],
    })
    const appC = makeApp({
      id: 'c',
      name: 'Gamma',
      category: '',
      installed_at: 200,
      last_used_at: 500,
      created_at: 200,
      active_install_id: 'c1',
      installs: [makeInstall({ id: 'c1', app_id: 'c', created_at: 200, updated_at: 200 })],
    })
    vi.mocked(listApps).mockResolvedValue({
      apps: [appB, appA, appC],
      categories: ['beta', 'zeta'],
    })
    const wrapper = await mountApps()
    const titles = () => wrapper.findAll('.app-name').map((node) => node.text())

    expect(titles()).toEqual(['Gamma', 'Alpha', 'Beta'])
    await wrapper.find('.app-sort').setValue('installed_desc')
    await flushPromises()
    expect(titles()).toEqual(['Alpha', 'Gamma', 'Beta'])
    await wrapper.find('.app-sort').setValue('installed_asc')
    await flushPromises()
    expect(titles()).toEqual(['Beta', 'Gamma', 'Alpha'])
    await wrapper.find('.app-sort').setValue('category')
    await flushPromises()
    expect(titles()).toEqual(['Alpha', 'Beta', 'Gamma'])
    await wrapper.find('.app-sort').setValue('name')
    await flushPromises()
    expect(titles()).toEqual(['Alpha', 'Beta', 'Gamma'])
    wrapper.unmount()
  })
})

describe('应用：按 key 折叠版本', () => {
  it('单版保持简洁：不出现展开入口与版本明细，原有操作仍在', async () => {
    vi.mocked(listApps).mockResolvedValue({
      apps: [
        makeApp({
          has_bundle: true,
          bundle_services: ['api'],
          installs: [makeInstall({ has_bundle: true, bundle_services: ['api'] })],
        }),
      ],
      categories: ['工具'],
    })
    const wrapper = await mountApps()

    expect(wrapper.findAll('.app-row')).toHaveLength(1)
    expect(wrapper.find('.app-versions-toggle').exists()).toBe(false)
    expect(wrapper.find('.app-versions').exists()).toBe(false)
    expect(wrapper.find('.app-version-row').exists()).toBe(false)
    expect(wrapper.find('.app-version-single').text()).toContain('版本 1.0.0')
    expect(wrapper.find('.app-open').exists()).toBe(true)
    expect(wrapper.find('.app-deploy').exists()).toBe(true)
    expect(wrapper.find('.app-publish').exists()).toBe(true)
    expect(wrapper.find('.app-uninstall').exists()).toBe(true)

    wrapper.unmount()
  })

  it('同时多版本默认折叠为一行，展开后显示各版路径/来源/当前标记并可精确操作', async () => {
    const multi = makeApp({
      id: 'multi',
      name: '多版本应用',
      active_install_id: 'm-1',
      installs: [
        makeInstall({
          id: 'm-1',
          app_id: 'multi',
          version: '1.0.0',
          active: true,
          install_path: 'D:/apps/multi/1.0.0',
          source_id: '',
        }),
        makeInstall({
          id: 'm-2',
          app_id: 'multi',
          version: '2.0.0',
          active: false,
          install_path: 'D:/apps/multi/2.0.0',
          source_id: 'src-private',
        }),
      ],
    })
    vi.mocked(listApps).mockResolvedValue({ apps: [multi], categories: ['工具'] })
    vi.mocked(openApp).mockResolvedValue({
      opened: true,
      method: 'process',
      path: 'D:/apps/multi/2.0.0/multi.exe',
    })
    vi.mocked(previewUninstall).mockResolvedValue({
      kind: 'managed',
      install_id: 'm-2',
      services: [],
      files: [],
      kept_user_data: [],
    })

    const wrapper = await mountApps()
    const row = wrapper.find('[data-app-id="multi"]')
    expect(wrapper.findAll('.app-row')).toHaveLength(1)
    expect(row.text()).toContain('当前版本 1.0.0')
    expect(row.text()).toContain('共 2 个版本')
    // 默认一行：版本明细不渲染，但版本切换和原有行级操作保留
    expect(wrapper.find('.app-versions').exists()).toBe(false)
    expect(wrapper.findAll('.app-version-row')).toHaveLength(0)
    expect(row.find('select[aria-label="切换应用版本"]').exists()).toBe(true)
    expect(row.find('.app-open').exists()).toBe(true)

    await row.find('.app-open').trigger('click')
    await flushPromises()
    expect(openApp).toHaveBeenLastCalledWith('multi', { install_id: 'm-1' })

    // 展开后能看到每个版本的版本号、路径、来源和当前标记
    await row.find('.app-versions-toggle').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.app-version-row')).toHaveLength(2)
    const v1 = wrapper.find('[data-install-id="m-1"]')
    const v2 = wrapper.find('[data-install-id="m-2"]')
    expect(v1.text()).toContain('版本 1.0.0')
    expect(v1.text()).toContain('D:/apps/multi/1.0.0')
    expect(v1.text()).toContain('当前')
    expect(v1.attributes('data-active')).toBe('true')
    expect(v1.find('.app-ver-activate').exists()).toBe(false)
    expect(v2.text()).toContain('版本 2.0.0')
    expect(v2.text()).toContain('D:/apps/multi/2.0.0')
    expect(v2.text()).toContain('src-private')
    expect(v2.attributes('data-active')).toBe('false')
    expect(v2.find('.app-ver-activate').exists()).toBe(true)

    // 展开的版本行也有选项菜单，且操作针对该版本自己的 app/安装 id
    await v2.find('.app-options').trigger('click')
    await flushPromises()
    expect(menuEl()).toBeTruthy()
    expect(menuItems()).toContain('修改属性')
    document.body.click()
    await flushPromises()
    expect(menuEl()).toBeNull()

    // 精确卸载第二版
    await v2.find('.app-ver-uninstall').trigger('click')
    await flushPromises()
    expect(previewUninstall).toHaveBeenCalledWith('multi', 'm-2')

    // 设为当前后，行摘要跟着切到新版本
    const nextApp = makeApp({
      id: 'multi',
      name: '多版本应用',
      active_install_id: 'm-2',
      installs: [
        makeInstall({ id: 'm-1', app_id: 'multi', version: '1.0.0', active: false }),
        makeInstall({ id: 'm-2', app_id: 'multi', version: '2.0.0', active: true }),
      ],
    })
    vi.mocked(activateVersion).mockResolvedValue(nextApp)
    await v2.find('.app-ver-activate').trigger('click')
    await flushPromises()
    expect(activateVersion).toHaveBeenCalledWith('multi', 'm-2')
    expect(wrapper.find('[data-app-id="multi"]').text()).toContain('当前版本 2.0.0')
    // 后端打开版本后切换当前安装，模拟下一次查询的独立响应。
    vi.mocked(listApps).mockResolvedValueOnce({ apps: [multi], categories: ['工具'] })
    await wrapper.get('[data-install-id="m-1"] .app-ver-open').trigger('click')
    await flushPromises()
    expect(openApp).toHaveBeenLastCalledWith('multi', { install_id: 'm-1' })
    expect(wrapper.get('[data-app-id="multi"]').text()).toContain('当前版本 1.0.0')

    wrapper.unmount()
  })

  it('不同来源同 external_id 按 external_id || id 折叠，每版操作用各自 app/安装 id', async () => {
    const sourceA = makeApp({
      id: 'src-a-demo',
      name: '示例应用',
      external_id: 'DemoKey',
      active_install_id: 'a-1',
      installs: [
        makeInstall({
          id: 'a-1',
          app_id: 'src-a-demo',
          version: '1.0.0',
          active: true,
          install_path: 'D:/apps/src-a/1.0.0',
          source_id: 'src-a',
        }),
        makeInstall({
          id: 'a-2',
          app_id: 'src-a-demo',
          version: '1.5.0',
          active: false,
          install_path: 'D:/apps/src-a/1.5.0',
          source_id: 'src-a',
        }),
      ],
    })
    const sourceB = makeApp({
      id: 'src-b-demo',
      name: '示例应用',
      external_id: 'DemoKey',
      active_install_id: 'b-1',
      installs: [
        makeInstall({
          id: 'b-1',
          app_id: 'src-b-demo',
          version: '2.0.0',
          active: true,
          install_path: 'D:/apps/src-b/2.0.0',
          source_id: 'src-b',
          has_bundle: true,
          bundle_services: ['api'],
        }),
        makeInstall({
          id: 'b-2',
          app_id: 'src-b-demo',
          version: '3.0.0',
          active: false,
          install_path: 'D:/apps/src-b/3.0.0',
          source_id: 'src-b',
        }),
      ],
    })
    const localSameName = makeApp({
      id: 'local-demo',
      name: '示例应用',
      active_install_id: 'l-1',
      installs: [
        makeInstall({
          id: 'l-1',
          app_id: 'local-demo',
          version: '9.0.0',
          active: true,
          install_path: 'D:/apps/local/9.0.0',
        }),
      ],
    })
    vi.mocked(listApps).mockResolvedValue({ apps: [sourceA, sourceB, localSameName], categories: ['工具'] })
    vi.mocked(openApp).mockResolvedValue({ opened: true, method: 'process', path: 'D:/app.exe' })
    vi.mocked(getDeployments).mockResolvedValue({
      bundle: { present: false, path: '', error: '' },
      services: [],
    })
    vi.mocked(previewUninstall).mockResolvedValue({
      kind: 'managed',
      install_id: 'b-1',
      services: [],
      files: [],
      kept_user_data: [],
    })

    const wrapper = await mountApps()
    // 同 external_id 的跨来源应用折成一组；同名但无 external_id 的本地应用不能按名称并进来
    expect(wrapper.findAll('.app-row')).toHaveLength(2)
    const group = wrapper.find('.app-group[data-group-key="DemoKey"]')
    expect(group.exists()).toBe(true)
    expect(group.find('.app-row').attributes('data-app-id')).toBe('src-a-demo')
    expect(group.text()).toContain('2 个来源')
    expect(group.text()).toContain('共 4 个版本')
    expect(wrapper.find('[data-app-id="src-b-demo"]').exists()).toBe(false)
    expect(wrapper.find('[data-app-id="local-demo"]').exists()).toBe(true)

    await group.find('.app-versions-toggle').trigger('click')
    await flushPromises()
    expect(group.findAll('.app-version-row')).toHaveLength(4)
    expect(group.find('[data-install-id="b-1"]').attributes('data-active')).toBe('true')
    expect(group.find('[data-install-id="a-2"]').attributes('data-active')).toBe('false')

    // 精确操作都带各自来源的 app.id，不能拿组里第一个 app.id 顶替
    await group.find('[data-install-id="b-2"] .app-ver-open').trigger('click')
    await flushPromises()
    expect(openApp).toHaveBeenLastCalledWith('src-b-demo', { install_id: 'b-2' })

    await group.find('[data-install-id="b-1"] .app-ver-deploy').trigger('click')
    await flushPromises()
    expect(getDeployments).toHaveBeenCalledWith('src-b-demo', 'b-1')

    await group.find('[data-install-id="b-1"] .app-ver-uninstall').trigger('click')
    await flushPromises()
    expect(previewUninstall).toHaveBeenCalledWith('src-b-demo', 'b-1')

    // 逐版「设为当前」：响应里即使没带 external_id，也保留分组身份，避免组裂开
    const sourceANext = makeApp({
      id: 'src-a-demo',
      name: '示例应用',
      active_install_id: 'a-2',
      installs: [
        makeInstall({ id: 'a-1', app_id: 'src-a-demo', version: '1.0.0', active: false }),
        makeInstall({ id: 'a-2', app_id: 'src-a-demo', version: '1.5.0', active: true }),
      ],
    })
    const sourceBNext = makeApp({
      id: 'src-b-demo',
      name: '示例应用',
      active_install_id: 'b-2',
      installs: [
        makeInstall({ id: 'b-1', app_id: 'src-b-demo', version: '2.0.0', active: false }),
        makeInstall({ id: 'b-2', app_id: 'src-b-demo', version: '3.0.0', active: true }),
      ],
    })
    vi.mocked(activateVersion)
      .mockResolvedValueOnce(sourceANext)
      .mockResolvedValueOnce(sourceBNext)

    await group.find('[data-install-id="a-2"] .app-ver-activate').trigger('click')
    await flushPromises()
    expect(activateVersion).toHaveBeenCalledWith('src-a-demo', 'a-2')
    expect(wrapper.find('.app-group[data-group-key="DemoKey"]').text()).toContain('当前版本 1.5.0')
    expect(wrapper.findAll('.app-version-row')).toHaveLength(4)

    // 行级下拉跨来源切换版本时，也要调用目标版本所属 app.id
    const select = wrapper.find('select[aria-label="切换应用版本"]')
    await select.setValue(JSON.stringify(['src-b-demo', 'b-2']))
    await flushPromises()
    expect(activateVersion).toHaveBeenCalledWith('src-b-demo', 'b-2')
    const updatedGroup = wrapper.find('.app-group[data-group-key="DemoKey"]')
    expect(updatedGroup.text()).toContain('当前版本 3.0.0')

    // 行级「打开」跟随当前版本所属的 app
    await updatedGroup.find('.app-open').trigger('click')
    await flushPromises()
    expect(openApp).toHaveBeenLastCalledWith('src-b-demo', { install_id: 'b-2' })

    wrapper.unmount()
  })

  it('同 external_id 跨来源的同版本安装仍各自保留，不按来源误合并', async () => {
    const sourceA = makeApp({
      id: 'src-1-demo',
      name: '同名应用',
      external_id: 'Shared',
      active_install_id: 'dup-inst',
      installs: [
        makeInstall({
          id: 'dup-inst',
          app_id: 'src-1-demo',
          version: '1.0.0',
          active: true,
          install_path: 'D:/apps/src-1/1.0.0',
          source_id: 'src-1',
        }),
      ],
    })
    const sourceB = makeApp({
      id: 'src-2-demo',
      name: '同名应用',
      external_id: 'Shared',
      active_install_id: 'dup-inst',
      installs: [
        makeInstall({
          id: 'dup-inst',
          app_id: 'src-2-demo',
          version: '1.0.0',
          active: true,
          install_path: 'D:/apps/src-2/1.0.0',
          source_id: 'src-2',
        }),
      ],
    })
    vi.mocked(listApps).mockResolvedValue({ apps: [sourceA, sourceB], categories: ['工具'] })
    vi.mocked(openApp).mockResolvedValue({ opened: true, method: 'process', path: 'D:/apps/src-2/1.0.0/demo.exe' })

    const wrapper = await mountApps()
    const group = wrapper.find('.app-group[data-group-key="Shared"]')
    await group.find('.app-versions-toggle').trigger('click')
    await flushPromises()

    // 同一版本号、甚至同一 install id，只要来自不同 app 就都要保留
    expect(group.findAll('.app-version-row')).toHaveLength(2)
    const rowA = group.find('[data-own-app-id="src-1-demo"]')
    const rowB = group.find('[data-own-app-id="src-2-demo"]')
    expect(rowA.text()).toContain('D:/apps/src-1/1.0.0')
    expect(rowA.text()).toContain('src-1')
    expect(rowB.text()).toContain('D:/apps/src-2/1.0.0')
    expect(rowB.text()).toContain('src-2')

    // 两个来源此时都已有自己的当前版本，选中 B 必须把组级操作指向 B。
    await group.get('.app-version').setValue(JSON.stringify(['src-2-demo', 'dup-inst']))
    await group.get('.app-open').trigger('click')
    await flushPromises()
    expect(openApp).toHaveBeenLastCalledWith('src-2-demo', { install_id: 'dup-inst' })
    expect(activateVersion).not.toHaveBeenCalled()
    await rowB.find('.app-ver-open').trigger('click')
    await flushPromises()
    expect(openApp).toHaveBeenLastCalledWith('src-2-demo', { install_id: 'dup-inst' })

    wrapper.unmount()
  })
})

describe('应用：添加、上传与拖放', () => {
  it('选择文件上传：先 upload 再 import(kind=copy)', async () => {
    vi.mocked(uploadApp).mockResolvedValue({ path: 'data/uploads/u1/demo.exe', filename: 'demo.exe', size: 1 })
    vi.mocked(importApp).mockResolvedValue({
      app: makeApp(),
      install: makeInstall(),
      created: true,
      bundle: { present: false, services: [] },
    })

    const wrapper = await mountApps()
    await wrapper.find('.app-add-open').trigger('click')
    await flushPromises()

    const input = wrapper.find('input[aria-label="选择应用文件上传"]')
    const file = new File(['MZ'], 'demo.exe', { type: 'application/octet-stream' })
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await flushPromises()
    await flushPromises()

    expect(uploadApp).toHaveBeenCalledTimes(1)
    expect(vi.mocked(uploadApp).mock.calls[0][0]).toBe(file)
    expect(importApp).toHaveBeenCalledWith({ path: 'data/uploads/u1/demo.exe', kind: 'copy' })
    expect(toasts('success').join()).toContain('已导入 1 个应用')
    // 全部成功后对话框自动关闭并刷新列表
    expect(wrapper.find('.app-modal').exists()).toBe(false)
    expect(listApps).toHaveBeenCalledTimes(2)

    wrapper.unmount()
  })

  it('拖入文件到空白页上传区也能上传并导入', async () => {
    vi.mocked(listApps).mockResolvedValue({ apps: [], categories: [] })
    vi.mocked(uploadApp).mockResolvedValue({ path: 'data/uploads/u2/tool.zip', filename: 'tool.zip', size: 2 })
    vi.mocked(importApp).mockResolvedValue({
      app: makeApp(),
      install: makeInstall(),
      created: true,
      bundle: { present: false, services: [] },
    })

    const wrapper = await mountApps()
    expect(wrapper.text()).toContain('还没有应用')

    const file = new File(['PK'], 'tool.zip', { type: 'application/zip' })
    await wrapper.find('.app-empty-drop').trigger('drop', {
      dataTransfer: { files: [file] },
    })
    await flushPromises()
    await flushPromises()

    expect(uploadApp).toHaveBeenCalledTimes(1)
    expect(importApp).toHaveBeenCalledWith({ path: 'data/uploads/u2/tool.zip', kind: 'copy' })
    expect(toasts('success').join()).toContain('已导入 1 个应用')

    wrapper.unmount()
  })

  it('本机路径导入可选择引用或复制方式', async () => {
    vi.mocked(importApp).mockResolvedValue({
      app: makeApp(),
      install: makeInstall(),
      created: false,
      bundle: { present: false, services: [] },
    })
    const wrapper = await mountApps()
    await wrapper.find('.app-add-open').trigger('click')
    await flushPromises()

    await wrapper.find('input[aria-label="本机路径"]').setValue('C:/Tools/demo.exe')
    await wrapper.find('select[aria-label="导入方式"]').setValue('reference')
    await wrapper.find('.app-import-path').trigger('click')
    await flushPromises()

    expect(importApp).toHaveBeenCalledWith(
      expect.objectContaining({ path: 'C:/Tools/demo.exe', kind: 'reference' }),
    )

    wrapper.unmount()
  })

  it('旧 AppBox 配置：先预览，确认后才导入', async () => {
    vi.mocked(previewImportAppBox).mockResolvedValue({
      found: true,
      config_path: 'C:/AppBox/ConfigAppBox.yml',
      items: [
        { name: '旧应用', version: '1.0', install_path: 'C:/old/app.exe', duplicate: false },
        { name: '已有应用', version: '2.0', install_path: 'C:/old/old2.exe', duplicate: true },
      ],
      skipped: ['无效条目'],
    })
    vi.mocked(importAppBox).mockResolvedValue({ imported: ['a1'], duplicates: ['a2'], skipped: [] })

    const wrapper = await mountApps()
    await wrapper.find('.app-appbox-open').trigger('click')
    await flushPromises()

    // 未预览前不能确认导入
    expect(wrapper.find('.appbox-confirm').attributes('disabled')).toBeDefined()

    await wrapper.find('.appbox-preview').trigger('click')
    await flushPromises()
    expect(previewImportAppBox).toHaveBeenCalledWith({})
    expect(wrapper.text()).toContain('旧应用')
    expect(wrapper.text()).toContain('已存在（重复）')
    expect(wrapper.text()).toContain('无效条目')

    await wrapper.find('.appbox-confirm').trigger('click')
    await flushPromises()
    expect(importAppBox).toHaveBeenCalledWith({ confirm: true })
    expect(toasts('success').join()).toContain('已导入 1 项')

    wrapper.unmount()
  })
})

describe('应用：卸载、部署服务', () => {
  it('卸载先取预览，确认时按勾选项提交并提示结果', async () => {
    vi.mocked(previewUninstall).mockResolvedValue({
      kind: 'copy',
      install_id: 'inst-1',
      services: [{ service_id: 'app-demo-api', label: 'Demo API', running: true }],
      files: ['demo.exe', 'bin/helper.dll'],
      kept_user_data: ['data/user.db'],
    })
    vi.mocked(uninstallInstall).mockResolvedValue({
      removed_services: ['app-demo-api'],
      removed_files: 2,
      kept_user_data: ['data/user.db'],
      errors: [],
    })

    const wrapper = await mountApps()
    await wrapper.find('.app-uninstall').trigger('click')
    await flushPromises()

    expect(previewUninstall).toHaveBeenCalledWith('demo', 'inst-1')
    const dialog = wrapper.find('[aria-label="卸载应用"]')
    expect(dialog.text()).toContain('Demo API')
    expect(dialog.text()).toContain('demo.exe')
    expect(dialog.text()).toContain('data/user.db')

    // 默认：停止服务、删除程序文件、保留用户数据
    await dialog.find('.app-uninstall-confirm').trigger('click')
    await flushPromises()
    expect(uninstallInstall).toHaveBeenCalledWith('demo', 'inst-1', {
      stop_services: true,
      remove_files: true,
      remove_user_data: false,
    })
    expect(toasts('success').join()).toContain('已卸载')

    wrapper.unmount()
  })

  it('部署服务：预览清单、加入绑定、确认后解绑', async () => {
    vi.mocked(listApps).mockResolvedValue({
      apps: [
        makeApp({
          has_bundle: true,
          bundle_services: ['api'],
          installs: [makeInstall({ has_bundle: true, bundle_services: ['api'] })],
        }),
      ],
      categories: ['工具'],
    })
    const bundleAvailable = {
      bundle: { present: true, path: 'apphub.yaml', error: '' },
      services: [
        {
          bundle_service_id: 'api',
          service_id: 'app-demo-api',
          label: 'Demo API',
          group: '应用服务',
          default_mode: 'run',
          modes: [{ key: 'run', label: '运行', executable: 'bin/demo.exe', args: ['--port', '8080'], ports: [8080] }],
          status: 'available',
          reason: '',
          bound: false,
        },
      ],
    }
    const bundleBound = {
      ...bundleAvailable,
      services: bundleAvailable.services.map((item) => ({ ...item, bound: true })),
    }
    vi.mocked(getDeployments)
      .mockResolvedValueOnce(bundleAvailable)
      .mockResolvedValue(bundleBound)
    vi.mocked(addDeployments).mockResolvedValue({ added: ['api'], skipped: [], conflicts: [] })
    vi.mocked(removeDeployment).mockResolvedValue({ removed: true, stopped: true })

    const wrapper = await mountApps()
    await wrapper.find('.app-deploy').trigger('click')
    await flushPromises()

    expect(getDeployments).toHaveBeenCalledWith('demo', 'inst-1')
    expect(wrapper.text()).toContain('Demo API')
    expect(wrapper.text()).toContain('bin/demo.exe --port 8080')

    await wrapper.find('.deploy-add').trigger('click')
    await flushPromises()
    expect(addDeployments).toHaveBeenCalledWith('demo', 'inst-1', ['api'])
    expect(toasts('success').join()).toContain('已加入 1 项')

    const removeBtn = wrapper.find('.deploy-remove')
    expect(removeBtn.exists()).toBe(true)
    await removeBtn.trigger('click')
    await flushPromises()
    expect(ElMessageBox.confirm).toHaveBeenCalled()
    expect(removeDeployment).toHaveBeenCalledWith('demo', 'inst-1', 'api', { stop: true })
    expect(toasts('success').join()).toContain('已解绑并停止')

    wrapper.unmount()
  })

  it('版本没有有效部署清单时隐藏部署按钮与「含部署清单」标记', async () => {
    // 顶层 app.has_bundle 即使为真，也必须按每个安装版本自己的 has_bundle 决定是否显示
    vi.mocked(listApps).mockResolvedValue({
      apps: [
        makeApp({
          has_bundle: true,
          bundle_services: ['stale'],
          installs: [makeInstall({ has_bundle: false, bundle_services: [] })],
        }),
      ],
      categories: ['工具'],
    })
    const wrapper = await mountApps()

    expect(wrapper.find('.app-deploy').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('含部署清单')
    // 其它原有操作不受影响
    expect(wrapper.find('.app-open').exists()).toBe(true)
    expect(wrapper.find('.app-publish').exists()).toBe(true)
    expect(wrapper.find('.app-uninstall').exists()).toBe(true)

    wrapper.unmount()
  })

  it('多版本按各自 has_bundle 显示部署按钮与标记，切换当前版本后摘要跟随', async () => {
    const multi = makeApp({
      id: 'multi',
      name: '多版本部署',
      active_install_id: 'm-1',
      installs: [
        makeInstall({
          id: 'm-1',
          app_id: 'multi',
          version: '1.0.0',
          active: true,
          has_bundle: false,
          bundle_services: [],
        }),
        makeInstall({
          id: 'm-2',
          app_id: 'multi',
          version: '2.0.0',
          active: false,
          has_bundle: true,
          bundle_services: ['api'],
        }),
      ],
    })
    vi.mocked(listApps).mockResolvedValue({ apps: [multi], categories: ['工具'] })
    vi.mocked(getDeployments).mockResolvedValue({
      bundle: { present: true, path: 'apphub.yaml', error: '' },
      services: [],
    })

    const wrapper = await mountApps()
    const row = wrapper.find('[data-app-id="multi"]')
    // 当前版本没有清单：行级按钮和标记都隐藏
    expect(row.find('.app-deploy').exists()).toBe(false)
    expect(row.text()).not.toContain('含部署清单')

    await row.find('.app-versions-toggle').trigger('click')
    await flushPromises()
    const v1 = wrapper.find('[data-install-id="m-1"]')
    const v2 = wrapper.find('[data-install-id="m-2"]')
    expect(v1.find('.app-ver-deploy').exists()).toBe(false)
    expect(v1.text()).not.toContain('含部署清单')
    expect(v2.find('.app-ver-deploy').exists()).toBe(true)
    expect(v2.text()).toContain('含部署清单')

    // 逐版部署用该版本自己的 app/安装 id
    await v2.find('.app-ver-deploy').trigger('click')
    await flushPromises()
    expect(getDeployments).toHaveBeenCalledWith('multi', 'm-2')

    // 切到带清单的版本后，行摘要与行级部署按钮跟着出现
    vi.mocked(activateVersion).mockResolvedValue(
      makeApp({
        id: 'multi',
        name: '多版本部署',
        active_install_id: 'm-2',
        installs: [
          makeInstall({
            id: 'm-1',
            app_id: 'multi',
            version: '1.0.0',
            active: false,
            has_bundle: false,
            bundle_services: [],
          }),
          makeInstall({
            id: 'm-2',
            app_id: 'multi',
            version: '2.0.0',
            active: true,
            has_bundle: true,
            bundle_services: ['api'],
          }),
        ],
      }),
    )
    await wrapper.find('[data-install-id="m-2"] .app-ver-activate').trigger('click')
    await flushPromises()
    const updated = wrapper.find('[data-app-id="multi"]')
    expect(updated.find('.app-deploy').exists()).toBe(true)
    expect(updated.text()).toContain('含部署清单')
    await updated.find('.app-deploy').trigger('click')
    await flushPromises()
    expect(getDeployments).toHaveBeenLastCalledWith('multi', 'm-2')

    wrapper.unmount()
  })
})
