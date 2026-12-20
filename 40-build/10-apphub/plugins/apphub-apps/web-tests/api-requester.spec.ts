import { beforeEach, describe, expect, it, vi } from 'vitest'
import { request } from '@apphub/sdk'
import { addDingTalkSources } from '../web-src/api/dingtalk'
import {
  REPOSITORY_REFRESH_TIMEOUT_MS,
  refreshRepositories,
  updateRepositorySettings,
} from '../web-src/api/repositories'
import type { CatalogItem } from '../web-src/api/repositories'
import { catalogPathInfo, catalogPathText, repoInfo } from '../web-src/lib/entry-info'

vi.mock('@apphub/sdk', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@apphub/sdk')>()
  return { ...actual, request: vi.fn() }
})

beforeEach(() => {
  vi.clearAllMocks()
})

describe('仓库 API 请求器与超时', () => {
  it('刷新仓库显式放宽超时，覆盖钉盘递归扫描耗时', async () => {
    vi.mocked(request).mockResolvedValue({
      refreshed: [{ source_id: 'src-1', ok: true, count: 5, error: '' }],
    })
    const result = await refreshRepositories('src-1')
    expect(result.refreshed).toHaveLength(1)
    expect(request).toHaveBeenCalledWith('/api/repositories/refresh', {
      method: 'POST',
      body: { source_id: 'src-1' },
      timeoutMs: REPOSITORY_REFRESH_TIMEOUT_MS,
    })
    // 真实钉盘 3 层扫描约 14 秒，不能沿用 8 秒默认超时。
    expect(REPOSITORY_REFRESH_TIMEOUT_MS).toBeGreaterThanOrEqual(120_000)
  })

  it('写接口可注入 ctx.api.request，便于壳感知 repo.unlocked 变化', async () => {
    const ctxRequest = vi.fn().mockResolvedValue({
      added: [{ id: 'src-new' }],
      duplicates: [],
      settings: { unlocked: true, sources: [] },
    })
    const result = await addDingTalkSources(
      'dd-1',
      [{ space_id: 's1', scan_depth: 3 }],
      ctxRequest,
    )
    expect(ctxRequest).toHaveBeenCalledWith(
      '/api/repositories/dingtalk/accounts/dd-1/spaces/add',
      { method: 'POST', body: { items: [{ space_id: 's1', scan_depth: 3 }] } },
    )
    expect(result.settings.unlocked).toBe(true)

    const repoRequest = vi.fn().mockResolvedValue({ unlocked: true, sources: [] })
    await updateRepositorySettings({ sources: [] }, repoRequest)
    expect(repoRequest).toHaveBeenCalledWith('/api/repositories/settings', {
      method: 'PUT',
      body: { sources: [] },
    })
  })
})

describe('钉盘路径展示', () => {
  it('旧缓存只有 rel_path 时按来源名反推空间、目录与文件', () => {
    const item = {
      source_id: 'dd-src',
      source_name: '示例软件空间',
      app_key: 'DemoApp',
      version: '1.2.3',
      name: 'DemoApp',
      rel_path: '示例应用目录/子目录/DemoApp_1.2.3.zip',
      protocol: 'dingtalk',
    } as CatalogItem
    expect(catalogPathInfo(item)).toEqual({
      space: '示例软件空间',
      folder: '示例应用目录/子目录',
      file: 'DemoApp_1.2.3.zip',
      full: '示例软件空间/示例应用目录/子目录/DemoApp_1.2.3.zip',
      yml: '',
      sourceKind: '',
    })
    expect(catalogPathText(item)).toBe(
      '示例软件空间/示例应用目录/子目录/DemoApp_1.2.3.zip',
    )
  })

  it('展开详情带出钉盘空间、目录、完整路径与 AppItem 描述', () => {
    const item = {
      source_id: 'dd-src',
      source_name: '示例软件空间',
      app_key: 'DemoApp',
      version: '1.2.3',
      name: 'DemoApp',
      init_file: 'DemoApp.exe',
      item_type: 3,
      rel_path: '示例应用目录/DemoApp_1.2.3.zip',
      protocol: 'dingtalk',
      space_name: '示例软件空间',
      folder_path: '示例应用目录',
      zip_name: 'DemoApp_1.2.3.zip',
      full_path: '示例软件空间/示例应用目录/DemoApp_1.2.3.zip',
      yml_name: 'DemoApp_1.2.3.yml',
      source_kind: 'appitem',
    } as CatalogItem
    const details = Object.fromEntries(repoInfo(item, '未下载').details)
    expect(details['钉盘空间']).toBe('示例软件空间')
    expect(details['钉盘目录']).toBe('示例应用目录')
    expect(details['钉盘包文件']).toBe('DemoApp_1.2.3.zip')
    expect(details['钉盘完整路径']).toBe('示例软件空间/示例应用目录/DemoApp_1.2.3.zip')
    expect(details['AppItem 描述']).toBe('DemoApp_1.2.3.yml（优先于文件名规则）')
    expect(details['识别方式']).toBe('AppItem yml（优先于文件名）')
  })

  it('回退文件名规则时不把未采用的同名 yml 显示成 AppItem 描述', () => {
    const item = {
      source_id: 'dd-src',
      source_name: '示例软件空间',
      app_key: 'DemoApp',
      version: '1.2.3',
      name: 'DemoApp',
      rel_path: '示例应用目录/DemoApp_1.2.3.zip',
      protocol: 'dingtalk',
      space_name: '示例软件空间',
      folder_path: '示例应用目录',
      zip_name: 'DemoApp_1.2.3.zip',
      full_path: '示例软件空间/示例应用目录/DemoApp_1.2.3.zip',
      yml_name: 'DemoApp.yml',
      source_kind: 'filename',
    } as CatalogItem
    expect(catalogPathInfo(item)?.yml).toBe('')
    const details = Object.fromEntries(repoInfo(item, '未下载').details)
    expect(details['AppItem 描述']).toBe('')
    expect(details['识别方式']).toBe('文件名（名称_版本.zip）')
  })
})
