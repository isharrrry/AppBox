import { mount, flushPromises } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AppEntry from '../web-src/ui/AppEntry.vue'
import { authedBlobUrl } from '../web-src/api/blob'
import { displayTime, entryType, localInfo, repoInfo } from '../web-src/lib/entry-info'
import type { AppView, InstallView } from '../web-src/api/apps'
import type { CatalogItem } from '../web-src/api/repositories'

vi.mock('../web-src/api/blob', () => ({ authedBlobUrl: vi.fn() }))
const catalog = { name: '示例', app_key: 'Key+#', source_id: 'source', version: '1.9',
  init_file: 'demo.exe', item_type: 3, has_icon: true, catalog_updated_at: 1777000000 } as CatalogItem
const detail = () => repoInfo(catalog, '未下载', 1777100000)
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.clearAllMocks() })

describe('应用和仓库共用条目', () => {
  it('悬停展示原始标识和明确区分的时间，缺失时不伪造发布时间', async () => {
    vi.mocked(authedBlobUrl).mockRejectedValueOnce(new Error('404'))
    const wrapper = mount(AppEntry, { props: { info: detail() }, global: {
      stubs: { ElTooltip: { template: '<div><slot/><slot name="content"/></div>' } },
    } })
    await flushPromises()
    expect(wrapper.get('.entry-key').text()).toBe('Key+#')
    expect(wrapper.text()).toContain('源未提供')
    expect(wrapper.text()).toContain('仓库同步')
    expect(wrapper.text()).toContain('目录收录')
    expect(wrapper.find('svg').exists()).toBe(true)
    expect(authedBlobUrl).toHaveBeenCalledWith(expect.stringContaining('app_key=Key%2B%23'))
    wrapper.unmount()
  })
  it('优先清单位图，失败后尝试安装图标，轮询不重复请求，卸载释放 blob', async () => {
    const revoke = vi.fn()
    vi.stubGlobal('URL', { revokeObjectURL: revoke })
    vi.mocked(authedBlobUrl).mockRejectedValueOnce(new Error('404')).mockResolvedValueOnce('blob:ok')
    const info = { ...detail(), alternatePath: '/api/apps/a/installs/i/icon' }
    const wrapper = mount(AppEntry, { props: { info } })
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:ok')
    await wrapper.setProps({ info: { ...info } })
    expect(authedBlobUrl).toHaveBeenCalledTimes(2)
    wrapper.unmount()
    expect(revoke).toHaveBeenCalledWith('blob:ok')
  })
  it('不直连远端或显示 URL 凭证，加载失败使用类型 SVG', async () => {
    const info = localInfo({ id: 'local', name: 'demo', external_id: 'key' } as AppView,
      { id: 'v', entry: 'https://u:pass@example.com/path?token=sensitive', icon: 'https://example.com/image',
        has_bundle: false, created_at: 1777000000, bundle_services: [] } as unknown as InstallView)
    expect(JSON.stringify(info.details)).not.toMatch(/pass|sensitive/)
    vi.mocked(authedBlobUrl).mockRejectedValueOnce(new Error('404'))
    const wrapper = mount(AppEntry, { props: { info } })
    await flushPromises()
    expect(authedBlobUrl).toHaveBeenCalledWith('/api/apps/local/installs/v/icon')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.get('svg').html()).toContain('path')
    wrapper.unmount()
  })
  it('缺少安装或路径的条目仍能显示应用标识和默认图标', () => {
    const app = { id: 'legacy', name: '旧应用', installs: [] } as unknown as AppView
    for (const install of [undefined, { id: 'old' } as InstallView]) {
      expect(localInfo(app, install)).toMatchObject({ key: 'legacy', symbol: 'folder', iconPath: undefined })
    }
  })
  it('按常规类型映射内置 SVG，支持时间戳与无时区日期', () => {
    expect(['x.msi','x.zip','demo.exe','a.py','data.txt','photo.png','link.url',''].map(name => entryType(name)[1]))
      .toEqual(['disc','layers','chip','gear','list','eye','wifi','folder'])
    expect(displayTime('2026-05-10T08:20:15')).toBe('2026-05-10 08:20:15')
    expect(displayTime(1777000000000)).toEqual(displayTime(1777000000))
    expect(displayTime('12345678901')).toBe('')
    expect(displayTime('invalid')).toBe('')
  })
})
