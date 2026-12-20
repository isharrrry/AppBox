import type { AppView, InstallView } from '../api/apps'
import type { CatalogItem } from '../api/repositories'
import { formatClock } from '@apphub/sdk'

export type Detail = [string, string | undefined]
export interface EntryInfo {
  name: string
  local?: boolean
  key: string
  version: string
  type: string
  symbol: string
  image?: string
  iconPath?: string
  alternatePath?: string
  details: Detail[]
  description: string
}

/** 仅使用本地共享 SVG，图标名不交给远端清单决定。 */
export function entryType(entry: string, packaged = false): [string, string] {
  const value = entry.toLowerCase()
  if (/^https?:|\.(url|html?)$/.test(value)) return ['网页', 'wifi']
  if (/\.(msi|msix|cab|deb|rpm|dmg)$/.test(value)) return ['安装程序', 'disc']
  if (/\.(zip|7z|rar|gz|tar)$/.test(value)) return ['压缩包', 'layers']
  if (/\.(cmd|bat|ps1|py|js|sh)$/.test(value)) return ['脚本', 'gear']
  if (/\.(pdf|md|txt|docx?|xlsx?|pptx?|csv|ya?ml|json)$/.test(value)) return ['文档', 'list']
  if (/\.(png|webp|jpe?g|svg|bmp|gif)$/.test(value)) return ['图片', 'eye']
  if (/\.lnk$/.test(value)) return ['快捷方式', 'play']
  if (/\.(exe|app|bin|jar)$/.test(value)) return ['应用程序', 'chip']
  if (packaged) return ['应用包', 'layers']
  if (!value || /[\\/]$/.test(value)) return ['目录', 'folder']
  return ['文件', 'disc']
}

export function displayTime(value?: number | string | null): string {
  if (!value) return ''
  const raw = String(value).trim()
  if (/^\d{10}(\.\d+)?$/.test(raw)) return formatClock(Number(raw))
  if (/^\d{13}$/.test(raw)) return formatClock(Number(raw) / 1000)
  if (!/^\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?$/.test(raw)) return ''
  const stamp = Date.parse(raw)
  if (!Number.isFinite(stamp)) return ''
  return /(?:Z|[+-]\d\d:?\d\d)$/.test(raw) ? formatClock(stamp / 1000) : raw.replace('T', ' ')
}

function installedIcon(appId: string, id: string, revision?: number): string {
  const path = `/api/apps/${encodeURIComponent(appId)}/installs/${encodeURIComponent(id)}/icon`
  return revision ? `${path}?v=${revision}` : path
}

function safeLocation(value: string): string {
  if (!/^https?:/i.test(value)) return value
  try {
    const url = new URL(value)
    return url.origin + url.pathname
  } catch { return '' }
}

export function localInfo(app: AppView, install?: InstallView, count?: number): EntryInfo {
  const [type, symbol] = entryType(install?.entry || (install?.install_path?.match(/\.[a-z\d]{1,6}$/i) ? install.install_path : ''))
  const icon = install?.icon || app.icon
  const hasBundle = install?.has_bundle ?? (!!install && install.id === app.active_install_id && app.has_bundle)
  const services = install?.bundle_services ?? (install?.id === app.active_install_id ? app.bundle_services : [])
  return {
    local: true, name: install?.name || app.name, key: app.external_id || app.id, version: install?.version || '', type, symbol,
    image: icon,
    iconPath: install && (icon || /\.(exe|ico|lnk|bat|cmd|ps1)$/i.test(install.entry || install.install_path))
      ? installedIcon(app.id, install.id, Math.max(install.updated_at || 0, app.updated_at || 0)) : undefined,
    description: install?.description || app.description,
    details: [
      ['安装时间', displayTime(install?.created_at) || '未记录'], ['应用添加', app.created_at !== install?.created_at ? displayTime(app.created_at) : ''],
      ['记录更新', displayTime(Math.max(install?.updated_at || 0, app.updated_at || 0))],
      ['当前版本', install?.id === app.active_install_id ? '是' : '否'],
      ['安装数', count && count > 1 ? `${count} 个，展开可查看各版本` : ''],
      ['分类', install?.category || app.category || '未分类'], ['来源', install?.source_id || '本机'],
      ['安装方式', install?.kind === 'reference' ? '引用' : install?.kind === 'managed' ? '托管' : install?.kind],
      ['安装路径', safeLocation(install?.install_path || '')], ['启动入口', safeLocation(install?.entry || '')],
      ['文件大小', install?.size_bytes ? `${install.size_bytes.toLocaleString()} 字节` : ''],
      ['部署服务', hasBundle ? services.join('、') || '有部署配置' : '无'],
      ['应用 ID', app.id], ['安装 ID', install?.id], ['摘要', install?.digest],
      ['校验状态', install?.risk === 'unverified' ? '来源未提供可信摘要' : install?.risk],
    ],
  }
}

function catalogIcon(item: CatalogItem): string | undefined {
  if (!item.has_icon) return
  return '/api/repositories/icon?' + new URLSearchParams({
    source_id: item.source_id, app_key: item.app_key, version: item.version, v: String(item.catalog_updated_at || ''),
  })
}

export interface CatalogPathInfo {
  space: string
  folder: string
  file: string
  full: string
  yml: string
  sourceKind: string
}

function cleanPosix(value?: string | null): string {
  return String(value || '')
    .replace(/\\/g, '/')
    .split('/')
    .filter((part) => part && part !== '.')
    .join('/')
}

/**
 * 钉盘条目的路径拆解：空间 / 目录（相对空间根）/ zip 文件 / 完整路径 / 配套 yml。
 * 旧缓存没有新字段时用 rel_path 反推；非钉盘条目返回 null。
 */
export function catalogPathInfo(item: CatalogItem): CatalogPathInfo | null {
  const dingtalk = item.protocol === 'dingtalk' || Boolean(item.space_name) || Boolean(item.full_path) || Boolean(item.rel_path)
  if (!dingtalk) return null
  const rel = cleanPosix(item.rel_path)
  const relFolder = rel.includes('/') ? rel.slice(0, rel.lastIndexOf('/')) : ''
  const relFile = rel ? rel.slice(rel.lastIndexOf('/') + 1) : ''
  // 新接口会直接给 space_name；旧缓存没有时退回来源名，至少能显示来源。
  const space = cleanPosix(item.space_name || (item.protocol === 'dingtalk' ? item.source_name : ''))
  const folder = cleanPosix(item.folder_path ?? relFolder)
  const file = cleanPosix(item.zip_name || relFile)
  const full = cleanPosix(item.full_path || [space, folder, file].filter(Boolean).join('/'))
  const sourceKind = String(item.source_kind || '')
  const yml =
    sourceKind === 'appitem' || (!sourceKind && item.yml_name)
      ? cleanPosix(item.yml_name)
      : ''
  if (!space && !folder && !file && !full) return null
  return {
    space,
    folder,
    file,
    full,
    yml,
    sourceKind,
  }
}

/** 完整显示路径：`空间/目录/包.zip`；没有钉盘路径时返回空串。 */
export function catalogPathText(item: CatalogItem): string {
  const info = catalogPathInfo(item)
  if (!info) return ''
  return info.full || [info.space, info.folder, info.file].filter(Boolean).join('/')
}

export function repoInfo(item: CatalogItem, state: string, syncTime?: number | null, group?: CatalogItem[]): EntryInfo {
  const packaged = [0, 3].includes(item.item_type)
  const [type, symbol] = entryType(item.init_file || item.name, packaged)
  const iconItem = group?.find(v => v.has_icon) || item
  const installed = group?.find(v => v.app_id && v.install_id) || item
  const localPath = installed.app_id && installed.install_id ? installedIcon(installed.app_id, installed.install_id) : undefined
  const remotePath = catalogIcon(iconItem)
  const path = catalogPathInfo(item)
  const sourceKindText =
    path?.sourceKind === 'appitem'
      ? 'AppItem yml（优先于文件名）'
      : path?.sourceKind === 'filename'
        ? '文件名（名称_版本.zip）'
        : ''
  return {
    name: item.name || item.app_key, key: item.app_key, version: item.version, type: packaged ? '应用包' : type,
    symbol: packaged ? 'layers' : symbol, iconPath: remotePath || localPath,
    alternatePath: remotePath ? localPath : undefined, description: item.description,
    details: [
      ['版本范围', group ? `共 ${group.length} 条资源，以下为 ${item.version} 的信息` : ''],
      ['发布时间', displayTime(item.published_at) || '源未提供'], ['源端更新', displayTime(item.updated_at)],
      [item.manual ? '本机登记' : '目录收录', displayTime(item.catalog_updated_at)],
      ['仓库同步', displayTime(syncTime)], ['来源', item.source_name || item.source_id], ['来源 ID', item.source_id],
      ['分类', item.category || '未分类'], ['状态', state], ['大小', item.size_text || '未提供'],
      ['钉盘空间', path?.space],
      ['钉盘目录', path ? (path.folder || '空间根目录') : ''],
      ['钉盘包文件', path?.file],
      ['钉盘完整路径', path?.full],
      ['AppItem 描述', path?.yml ? `${path.yml}（优先于文件名规则）` : ''],
      ['识别方式', sourceKindText],
      ['启动入口', safeLocation(item.init_file)], ['摘要', item.digest || '源未提供'], ['安装 ID', item.install_id],
      ['任务 ID', item.transfer_id],
    ],
  }
}
