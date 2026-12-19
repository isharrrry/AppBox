<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Card, Icon, PageHead, StatusPill, describeError } from '@apphub/sdk'
import AppEntry from './ui/AppEntry.vue'
import PluginDeployStatus from './ui/PluginDeployStatus.vue'
import { localInfo } from './lib/entry-info'
import type { AppBoxPreviewResult, AppSort, AppView, ImportKind, InstallView } from './api/apps'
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
} from './api/apps'
import type { DeploymentBundle, DeploymentService, UninstallPreview } from './api/deployments'
import {
  addDeployments,
  getDeployments,
  previewUninstall,
  removeDeployment,
  uninstallInstall,
} from './api/deployments'
import { getRepositorySettings, listRepositories } from './api/repositories'
import { createPublishedItem, pushInstall } from './api/publishing'

/**
 * 应用一屏：本地应用清单 + 版本切换 + 添加/拖入上传 + 旧 AppBox 导入 +
 * 卸载、部署服务绑定、推送到资源源。
 *
 * 与仓库相关的入口（推送）只在仓库解锁时出现：未配置资源源/令牌时不显示入口，
 * 避免用户点进去只收到一条「仓库未解锁」。
 */

const apps = ref<AppView[]>([])
const categories = ref<string[]>([])
const loading = ref(true)
const error = ref('')
const keyword = ref('')
const category = ref('')
const SORT_OPTIONS: Array<{ value: AppSort; label: string }> = [
  { value: 'recent', label: '最近使用优先' },
  { value: 'installed_desc', label: '安装时间：新 → 旧' },
  { value: 'installed_asc', label: '安装时间：旧 → 新' },
  { value: 'category', label: '分类名称' },
  { value: 'name', label: '名称（A → Z）' },
]
const sortBy = ref<AppSort>('recent')
const repoUnlocked = ref(false)
/** 公开源只读、不参与推送；只有存在启用的私有源时才显示推送入口。 */
const hasPushTarget = ref(true)

const pending = ref<string[]>([])

function isPending(key: string): boolean {
  return pending.value.includes(key)
}

async function withPending<T>(key: string, run: () => Promise<T>): Promise<T> {
  pending.value = [...pending.value, key]
  try {
    return await run()
  } finally {
    pending.value = pending.value.filter((item) => item !== key)
  }
}

function activeInstall(app: AppView): InstallView | undefined {
  const installs = app.installs ?? []
  return (
    installs.find((item) => item.id === app.active_install_id) ||
    installs.find((item) => item.active) ||
    installs[0]
  )
}

/* ------------------------------------------------------------ 按 key 折叠版本 */

/**
 * 组内的一条安装版本。
 *
 * 同一个 app.id 的多个版本通常已由后端聚合在 installs 里；当不同来源的 AppView
 * 带着相同 external_id 出现时，前端也会把它们收进同一组。此时组内版本分属
 * 不同的 AppView（app.id 不同），所以每条安装必须记住自己的 app 和 install，
 * 打开、切换、卸载等操作一律用这里的 app.id + install.id，不能拿组的代表 id 顶替。
 */
interface AppVersionEntry {
  app: AppView
  install: InstallView
  active: boolean
}

interface AppGroup {
  /** 分组键：external_id || app.id（不按显示名称）。 */
  key: string
  /** 跟随当前选择的 AppView，用于卡片标题、分类、描述等展示。 */
  app: AppView
  apps: AppView[]
  entries: AppVersionEntry[]
  active?: AppVersionEntry
  hasBundle: boolean
  multi: boolean
  multiApp: boolean
}

function appGroupKey(app: AppView): string {
  // 按要求直接用 external_id || id 作为折叠键：同 external_id 跨来源合成一组；
  // 没有 external_id 时仍按 app.id 分组，绝不按显示名称。
  return app.external_id || app.id
}

/** 组级版本切换记住最近一次切到的版本；跨来源同 external_id 时摘要跟着它走。 */
const selectedInstallByGroup = ref<Record<string, string>>({})

const versionOrder = new Intl.Collator('en', { numeric: true, sensitivity: 'base' })
const appGroups = computed<AppGroup[]>(() => {
  const groups: AppGroup[] = []
  const index = new Map<string, AppGroup>()
  const seen = new Set<string>()
  for (const app of apps.value) {
    const key = appGroupKey(app)
    let group = index.get(key)
    if (!group) {
      group = {
        key,
        app,
        apps: [],
        entries: [],
        hasBundle: false,
        multi: false,
        multiApp: false,
      }
      index.set(key, group)
      groups.push(group)
    }
    group.apps.push(app)
    const active = activeInstall(app)
    for (const install of app.installs ?? []) {
      const entryKey = `${app.id}\u0000${install.id}`
      if (seen.has(entryKey)) continue
      seen.add(entryKey)
      group.entries.push({ app, install, active: Boolean(active && active.id === install.id) })
    }
  }
  for (const group of groups) {
    group.multi = group.entries.length > 1
    group.multiApp = group.apps.length > 1
    const preferredId = selectedInstallByGroup.value[group.key]
    const preferred = preferredId
      ? group.entries.find((entry) => entryKey(entry) === preferredId && entry.active)
      : undefined
    group.active = preferred || group.entries.find((entry) => entry.active) || group.entries[0]
    if (group.active) group.app = group.active.app
    group.hasBundle = hasDeployableBundle(group.active)
    group.entries.sort((a, b) => versionOrder.compare(b.install.version, a.install.version))
  }
  return groups
})

function entryKey(entry: AppVersionEntry): string {
  return JSON.stringify([entry.app.id, entry.install.id])
}

/* ------------------------------------------------------------ 列表排序 */

const sortCollator = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' })

function groupLastUsed(group: AppGroup): number {
  return Math.max(0, ...group.apps.map((item) => Number(item.last_used_at) || 0))
}

function groupInstalledAt(group: AppGroup): number {
  const entryTimes = group.entries.map((entry) =>
    Number(entry.install.created_at ?? entry.app.created_at ?? 0),
  )
  return Math.max(
    0,
    Number(group.app.installed_at ?? 0),
    Number(group.app.created_at ?? 0),
    ...entryTimes,
  )
}

/**
 * 分组级排序：后端已按 sort 返回，但前端还要把同 external_id 的跨来源版本折叠成组，
 * 所以这里按组重新排一次，保证下拉切换即时生效且同一组的版本不会被拆散。
 */
const sortedGroups = computed<AppGroup[]>(() => {
  const list = [...appGroups.value]
  const byName = (a: AppGroup, b: AppGroup) =>
    sortCollator.compare(a.app.name || a.app.id, b.app.name || b.app.id) ||
    a.key.localeCompare(b.key)
  if (sortBy.value === 'recent') {
    list.sort((a, b) => {
      const aUsed = groupLastUsed(a) > 0 ? 1 : 0
      const bUsed = groupLastUsed(b) > 0 ? 1 : 0
      if (aUsed !== bUsed) return bUsed - aUsed
      const used = groupLastUsed(b) - groupLastUsed(a)
      if (used !== 0) return used
      const installed = groupInstalledAt(b) - groupInstalledAt(a)
      if (installed !== 0) return installed
      return byName(a, b)
    })
  } else if (sortBy.value === 'installed_desc' || sortBy.value === 'installed_asc') {
    const dir = sortBy.value === 'installed_desc' ? -1 : 1
    list.sort((a, b) => {
      const diff = groupInstalledAt(a) - groupInstalledAt(b)
      if (diff !== 0) return diff * dir
      return byName(a, b)
    })
  } else if (sortBy.value === 'category') {
    list.sort((a, b) => {
      const aCat = (a.app.category || '').trim()
      const bCat = (b.app.category || '').trim()
      if (Boolean(aCat) !== Boolean(bCat)) return aCat ? -1 : 1
      const diff = sortCollator.compare(aCat, bCat)
      if (diff !== 0) return diff
      return byName(a, b)
    })
  } else {
    list.sort(byName)
  }
  return list
})

/** 只有该版本自己带有效部署清单时才显示部署按钮与「含部署清单」标记。 */
function hasDeployableBundle(entry?: AppVersionEntry): boolean {
  return Boolean(entry && entry.install.has_bundle)
}

function versionOption(group: AppGroup, entry?: AppVersionEntry): string {
  if (!entry) return ''
  return group.multiApp ? entryKey(entry) : entry.install.id
}

function entryKindLabel(kind: string): string {
  if (kind === 'reference') return '引用'
  if (kind === 'managed') return '托管'
  if (kind === 'copy') return '复制'
  return kind || ''
}

function sourceLabel(entry: AppVersionEntry): string {
  return entry.install.source_id || entry.install.source_url || '本机'
}

function groupIdLabel(group: AppGroup): string {
  return group.multiApp ? group.apps.map((item) => item.id).join(' / ') : group.app.id
}

const expandedGroups = ref<string[]>([])

function isExpanded(key: string): boolean {
  return expandedGroups.value.includes(key)
}

function toggleExpanded(key: string): void {
  expandedGroups.value = isExpanded(key)
    ? expandedGroups.value.filter((item) => item !== key)
    : [...expandedGroups.value, key]
}

function isGroupActivating(group: AppGroup): boolean {
  return group.entries.some((entry) => isPending(`activate:${entry.app.id}`))
}

function isGroupOpenPending(group: AppGroup): boolean {
  return Boolean(group.active && isPending(`open:${group.active.app.id}`))
}

function replaceApp(next: AppView): void {
  const index = apps.value.findIndex((item) => item.id === next.id)
  if (index >= 0) {
    const current = apps.value[index]
    const incoming = { ...next }
    // 激活/刷新响应若没带 external_id，保留原分组身份，避免同一组版本在操作后裂开。
    if (!incoming.external_id && current.external_id) incoming.external_id = current.external_id
    apps.value.splice(index, 1, incoming)
  } else {
    apps.value = [next, ...apps.value]
  }
}

async function loadApps(): Promise<void> {
  try {
    const data = await listApps({
      q: keyword.value.trim() || undefined,
      category: category.value || undefined,
      sort: sortBy.value,
    })
    apps.value = data.apps ?? []
    const merged = new Set(categories.value)
    for (const item of data.categories ?? []) if (item) merged.add(item)
    for (const app of apps.value) if (app.category) merged.add(app.category)
    categories.value = [...merged]
    error.value = ''
  } catch (err) {
    error.value = describeError(err)
  } finally {
    loading.value = false
  }
}

async function loadRepoUnlocked(): Promise<void> {
  try {
    const settings = await getRepositorySettings()
    repoUnlocked.value = Boolean(settings.unlocked)
    const sources = settings.sources ?? []
    // 空列表时无法判断（兼容旧后端/测试替身），保持显示并由弹窗再校验目标源。
    hasPushTarget.value =
      !sources.length || sources.some((source) => source.enabled !== false && !source.is_public)
  } catch {
    repoUnlocked.value = false
    hasPushTarget.value = true
  }
}

onMounted(() => {
  document.addEventListener('click', onDocumentClick)
  document.addEventListener('keydown', onDocumentKeydown)
  window.addEventListener('scroll', onDocumentClick, true)
  window.addEventListener('resize', onDocumentClick)
  void loadRepoUnlocked()
  void loadApps()
})

// KeepAlive 下切走再回来：设置屏可能刚改过仓库配置，重读一次解锁状态与列表。
let wasDeactivated = false

onDeactivated(() => {
  wasDeactivated = true
})

onActivated(() => {
  if (!wasDeactivated) return // 首次挂载已由 onMounted 读取
  wasDeactivated = false
  void loadRepoUnlocked()
  void loadApps()
})

onBeforeUnmount(() => {
  if (searchTimer !== undefined) clearTimeout(searchTimer)
  document.removeEventListener('click', onDocumentClick)
  document.removeEventListener('keydown', onDocumentKeydown)
  window.removeEventListener('scroll', onDocumentClick, true)
  window.removeEventListener('resize', onDocumentClick)
})

let searchTimer: ReturnType<typeof setTimeout> | undefined

function onKeywordInput(): void {
  if (searchTimer !== undefined) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => void loadApps(), 250)
}

function onKeywordSubmit(): void {
  if (searchTimer !== undefined) clearTimeout(searchTimer)
  void loadApps()
}

/* ------------------------------------------------------------ 打开 / 版本切换 */

async function onOpen(app: AppView, install: InstallView): Promise<void> {
  await withPending(`open:${app.id}`, async () => {
    let refreshed = false
    try {
      const res = await openApp(app.id, { install_id: install.id })
      selectedInstallByGroup.value = {
        ...selectedInstallByGroup.value,
        [appGroupKey(app)]: JSON.stringify([app.id, install.id]),
      }
      ElMessage.success(res.path ? `已打开：${res.path}` : '已打开应用')
      // 后端会记录 last_used_at；刷新一次让“最近使用优先”立即生效。
      await loadApps()
      refreshed = true
    } catch (err) {
      ElMessage.error(describeError(err))
    } finally {
      // 后端在启动前已写入当前版本，即使启动失败也需要重新核对。
      if (!refreshed && app.active_install_id !== install.id) await loadApps()
    }
  })
}

function onOpenActive(group: AppGroup): void {
  const entry = group.active
  if (entry) void onOpen(entry.app, entry.install)
}

async function onActivate(
  group: AppGroup,
  entry: AppVersionEntry,
  onFail?: () => void,
): Promise<void> {
  if (entry.active) return
  const app = entry.app
  const key = `activate:${app.id}`
  if (isPending(key)) return
  await withPending(key, async () => {
    try {
      const next = await activateVersion(app.id, entry.install.id)
      replaceApp(next)
      selectedInstallByGroup.value = {
        ...selectedInstallByGroup.value,
        [group.key]: entryKey(entry),
      }
      const version =
        next.installs.find((item) => item.id === entry.install.id)?.version ||
        entry.install.version ||
        entry.install.id
      ElMessage.success(`已切换到版本 ${version}`)
    } catch (err) {
      onFail?.()
      ElMessage.error(describeError(err))
    }
  })
}

async function onSwitchVersion(group: AppGroup, event: Event): Promise<void> {
  const select = event.target as HTMLSelectElement
  const entry = group.entries.find(item => versionOption(group, item) === select.value)
  if (!entry) {
    select.value = versionOption(group, group.active)
    return
  }
  if (entry.active) {
    // 跨源时每个来源都有自己的当前版本，切到另一来源只需更新组摘要。
    selectedInstallByGroup.value = { ...selectedInstallByGroup.value, [group.key]: entryKey(entry) }
    return
  }
  const previousId = versionOption(group, group.active)
  await onActivate(group, entry, () => {
    select.value = previousId
  })
}

/* ------------------------------------------------------------ 条目选项菜单 / 属性 / 复制包 */

const openMenuKey = ref('')
const menuTarget = ref<{ app: AppView; install: InstallView } | null>(null)
const menuPos = ref({ left: 8, top: 8 })

function versionMenuKey(entry: AppVersionEntry): string {
  return `ver:${entry.app.id}:${entry.install.id}`
}

/** 菜单 Teleport 到 body 并用 fixed 定位：不依赖卡片体滚动容器，避免窄屏/底部被裁切。 */
function positionMenu(trigger: HTMLElement | null): void {
  const rect = trigger?.getBoundingClientRect()
  const menuWidth = 184
  const menuHeight = 232
  const viewportW = typeof window !== 'undefined' ? window.innerWidth : 1280
  const viewportH = typeof window !== 'undefined' ? window.innerHeight : 800
  const anchorRight = rect ? rect.right : 16
  const anchorBottom = rect ? rect.bottom : 16
  const anchorTop = rect ? rect.top : 16
  const left = Math.max(8, Math.min(anchorRight, viewportW - menuWidth - 8) - menuWidth)
  let top = anchorBottom + 4
  if (top + menuHeight > viewportH - 8) top = Math.max(8, anchorTop - menuHeight - 4)
  menuPos.value = { left, top }
}

function toggleOptions(
  key: string,
  event: MouseEvent | undefined,
  app: AppView,
  install: InstallView,
): void {
  event?.stopPropagation()
  if (openMenuKey.value === key) {
    closeOptions()
    return
  }
  openMenuKey.value = key
  menuTarget.value = { app, install }
  positionMenu((event?.currentTarget as HTMLElement | null) ?? null)
}

function closeOptions(): void {
  openMenuKey.value = ''
  menuTarget.value = null
}

function onDocumentClick(): void {
  if (openMenuKey.value) closeOptions()
}

function onDocumentKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && openMenuKey.value) closeOptions()
}

async function onOpenFolder(
  app: AppView,
  install: InstallView,
  target: 'install_dir' | 'package_dir',
): Promise<void> {
  closeOptions()
  try {
    const res = await openApp(app.id, { install_id: install.id, target })
    const label = target === 'package_dir' ? '包所在目录' : '所在目录'
    ElMessage.success(res.path ? `已打开${label}：${res.path}` : `已打开${label}`)
  } catch (err) {
    ElMessage.error(describeError(err))
  }
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 浏览器剪贴板不可用时走 textarea 兜底
  }
  try {
    if (typeof document === 'undefined') return false
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false
    document.body.removeChild(area)
    return Boolean(ok)
  } catch {
    return false
  }
}

async function onCopyPackagePath(install: InstallView): Promise<void> {
  closeOptions()
  if (!install.install_path) {
    ElMessage.warning('该安装版本没有记录包路径')
    return
  }
  const copied = await copyTextToClipboard(install.install_path)
  if (copied) ElMessage.success(`已复制包路径：${install.install_path}`)
  else ElMessage.warning('复制失败，请手动选中路径复制')
}

const copyOpen = ref(false)
const copyTarget = ref<{ app: AppView; install: InstallView } | null>(null)
const copyDest = ref('')
const copyRunning = ref(false)

function openCopyPackage(app: AppView, install: InstallView): void {
  closeOptions()
  copyTarget.value = { app, install }
  copyDest.value = ''
  copyOpen.value = true
}

async function onConfirmCopyPackage(): Promise<void> {
  const target = copyTarget.value
  if (!target) return
  const dest = copyDest.value.trim()
  if (!dest) {
    ElMessage.warning('请填写目标目录（绝对路径）')
    return
  }
  copyRunning.value = true
  try {
    const res = await copyPackage(target.app.id, {
      install_id: target.install.id,
      dest_dir: dest,
    })
    ElMessage.success(`已复制包：${res.path}`)
    copyOpen.value = false
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    copyRunning.value = false
  }
}

const editOpen = ref(false)
const editTarget = ref<AppView | null>(null)
const editSaving = ref(false)
const editForm = reactive({ name: '', category: '', description: '' })

function openEditApp(app: AppView): void {
  closeOptions()
  editTarget.value = app
  editForm.name = app.name || ''
  editForm.category = app.category || ''
  editForm.description = app.description || ''
  editOpen.value = true
}

async function onConfirmEditApp(): Promise<void> {
  const target = editTarget.value
  if (!target) return
  const name = editForm.name.trim()
  if (!name) {
    ElMessage.warning('应用名称不能为空')
    return
  }
  editSaving.value = true
  try {
    const next = await patchApp(target.id, {
      name,
      category: editForm.category.trim(),
      description: editForm.description,
    })
    replaceApp(next)
    ElMessage.success('已保存应用属性')
    editOpen.value = false
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    editSaving.value = false
  }
}

/* ------------------------------------------------------------ 添加：上传 / 拖入 / 路径导入 */

const addOpen = ref(false)
const uploading = ref(false)
const uploadProgress = ref('')
const dragOver = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const dirInput = ref<HTMLInputElement | null>(null)

const manualPath = ref('')
const manualKind = ref<ImportKind>('copy')
const manualName = ref('')
const manualVersion = ref('')
const importingPath = ref(false)

function openAdd(): void {
  manualPath.value = ''
  manualKind.value = 'copy'
  manualName.value = ''
  manualVersion.value = ''
  uploadProgress.value = ''
  dragOver.value = false
  addOpen.value = true
}

function pickFiles(): void {
  fileInput.value?.click()
}

function pickFolder(): void {
  dirInput.value?.click()
}

interface PickedFile {
  file: File
  relPath?: string
}

function deriveUploadDir(item: { path: string; relPath: string }): string {
  const normalized = item.path.replace(/\\/g, '/')
  const rel = item.relPath.replace(/\\/g, '/').replace(/^\/+/, '')
  if (rel && normalized.endsWith(`/${rel}`)) {
    return item.path.slice(0, item.path.length - rel.length - 1)
  }
  return ''
}

function pickPrimary(uploaded: Array<{ path: string; relPath: string }>): { path: string } {
  const preferred = uploaded.find((item) => /\.(exe|lnk|url|zip)$/i.test(item.relPath))
  return preferred || uploaded[0]
}

/**
 * 上传并导入。
 *
 * 契约的上传端点只收单个 `file`：单个文件/zip 逐个上传后立即 import(copy)；
 * 文件夹则把每个文件的相对路径作为 multipart 文件名上传，尽力从返回路径还原目录后
 * 再 import(copy)；若后端把文件名拍平了，就退回按主入口文件导入。
 */
async function importUploadedFiles(picked: PickedFile[]): Promise<void> {
  if (!picked.length) return
  uploading.value = true
  let importedCount = 0
  const errors: string[] = []
  try {
    const isFolder = picked.some((item) => Boolean(item.relPath && item.relPath.includes('/')))
    if (isFolder) {
      const uploaded: Array<{ path: string; relPath: string }> = []
      for (let index = 0; index < picked.length; index += 1) {
        const item = picked[index]
        const relPath = item.relPath || item.file.name
        uploadProgress.value = `上传中 ${index + 1}/${picked.length}：${relPath}`
        try {
          const res = await uploadApp(item.file, relPath)
          uploaded.push({ path: res.path, relPath })
        } catch (err) {
          errors.push(`${relPath}：${describeError(err)}`)
        }
      }
      if (uploaded.length) {
        try {
          uploadProgress.value = '导入文件夹…'
          const dirPath = deriveUploadDir(uploaded[0])
          const target = dirPath || pickPrimary(uploaded).path
          await importApp({ path: target, kind: 'copy' })
          importedCount += 1
        } catch (err) {
          errors.push(`导入失败：${describeError(err)}`)
        }
      }
    } else {
      for (let index = 0; index < picked.length; index += 1) {
        const item = picked[index]
        uploadProgress.value = `上传中 ${index + 1}/${picked.length}：${item.file.name}`
        try {
          const res = await uploadApp(item.file, item.relPath)
          uploadProgress.value = `导入 ${item.file.name}…`
          await importApp({ path: res.path, kind: 'copy' })
          importedCount += 1
        } catch (err) {
          errors.push(`${item.file.name}：${describeError(err)}`)
        }
      }
    }

    if (importedCount) ElMessage.success(`已导入 ${importedCount} 个应用`)
    if (errors.length) ElMessage.warning(`有 ${errors.length} 项失败：${errors[0]}`)
    await loadApps()
    if (importedCount && !errors.length) addOpen.value = false
  } finally {
    uploading.value = false
    uploadProgress.value = ''
  }
}

async function onPickFiles(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  const picked: PickedFile[] = files.map((file) => ({
    file,
    relPath:
      (file as File & { webkitRelativePath?: string }).webkitRelativePath || undefined,
  }))
  input.value = ''
  await importUploadedFiles(picked)
}

/** 递归把拖入的目录项读成文件列表（Chromium 的 webkitGetAsEntry）。 */
async function readEntry(entry: any, prefix = ''): Promise<PickedFile[]> {
  if (!entry) return []
  if (entry.isFile) {
    const file: File | null = await new Promise((resolve) => {
      entry.file(
        (value: File) => resolve(value),
        () => resolve(null),
      )
    })
    if (!file) return []
    return [{ file, relPath: prefix ? `${prefix}/${file.name}` : undefined }]
  }
  if (entry.isDirectory) {
    const reader = entry.createReader()
    const children: any[] = []
    const readBatch = (): Promise<any[]> =>
      new Promise((resolve) => {
        reader.readEntries(
          (batch: any[]) => resolve(batch ?? []),
          () => resolve([]),
        )
      })
    let batch = await readBatch()
    while (batch.length) {
      children.push(...batch)
      batch = await readBatch()
    }
    const dirName = prefix ? `${prefix}/${entry.name}` : entry.name
    const out: PickedFile[] = []
    for (const child of children) out.push(...(await readEntry(child, dirName)))
    return out
  }
  return []
}

async function onDrop(event: DragEvent): Promise<void> {
  dragOver.value = false
  const dt = event.dataTransfer
  if (!dt) return
  const entries: any[] = []
  const items = dt.items
  if (items && items.length) {
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i] as DataTransferItem & { webkitGetAsEntry?: () => any }
      const entry = typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null
      if (entry) entries.push(entry)
    }
  }
  if (entries.length) {
    const picked: PickedFile[] = []
    for (const entry of entries) picked.push(...(await readEntry(entry)))
    if (picked.length) {
      await importUploadedFiles(picked)
      return
    }
  }
  const files = Array.from(dt.files ?? [])
  if (files.length) await importUploadedFiles(files.map((file) => ({ file })))
}

async function onImportPath(): Promise<void> {
  const path = manualPath.value.trim()
  if (!path) {
    ElMessage.warning('请填写本机文件或目录路径')
    return
  }
  importingPath.value = true
  try {
    const res = await importApp({
      path,
      kind: manualKind.value,
      name: manualName.value.trim() || undefined,
      version: manualVersion.value.trim() || undefined,
    })
    ElMessage.success(
      res.created
        ? `已添加应用：${res.app.name}`
        : `已添加版本 ${res.install.version}（${res.app.name}）`,
    )
    addOpen.value = false
    await loadApps()
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    importingPath.value = false
  }
}

/* ------------------------------------------------------------ 旧 AppBox 导入 */

const appboxOpen = ref(false)
const appboxPath = ref('')
const appboxPreviewing = ref(false)
const appboxImporting = ref(false)
const appboxPreview = ref<AppBoxPreviewResult | null>(null)

function openAppBox(): void {
  appboxPath.value = ''
  appboxPreview.value = null
  appboxOpen.value = true
}

function entryText(value: unknown): string {
  if (typeof value === 'string') return value
  if (!value || typeof value !== 'object') return String(value ?? '')
  const record = value as Record<string, unknown>
  const hit = record.reason ?? record.name ?? record.url ?? record.path ?? record.message
  return hit !== undefined ? String(hit) : JSON.stringify(record)
}

async function onPreviewAppBox(): Promise<void> {
  appboxPreviewing.value = true
  try {
    const path = appboxPath.value.trim()
    appboxPreview.value = await previewImportAppBox(path ? { config_path: path } : {})
    if (!appboxPreview.value.found) ElMessage.warning('没有找到旧 AppBox 配置')
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    appboxPreviewing.value = false
  }
}

async function onConfirmAppBox(): Promise<void> {
  if (!appboxPreview.value?.found) {
    ElMessage.warning('请先预览确认要导入的条目')
    return
  }
  appboxImporting.value = true
  try {
    const path = appboxPath.value.trim()
    const res = await importAppBox({ ...(path ? { config_path: path } : {}), confirm: true })
    ElMessage.success(
      `已导入 ${res.imported?.length ?? 0} 项，重复 ${res.duplicates?.length ?? 0} 项，跳过 ${res.skipped?.length ?? 0} 项`,
    )
    appboxOpen.value = false
    await loadApps()
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    appboxImporting.value = false
  }
}

/* ------------------------------------------------------------ 卸载 */

const uninstallOpen = ref(false)
const uninstallTarget = ref<{ app: AppView; install: InstallView } | null>(null)
const uninstallPreview = ref<UninstallPreview | null>(null)
const uninstallLoading = ref(false)
const uninstallRunning = ref(false)
const uninstallError = ref('')
const uninstallStopServices = ref(true)
const uninstallRemoveFiles = ref(true)
const uninstallRemoveUserData = ref(false)

function openUninstall(app: AppView, install: InstallView): void {
  uninstallTarget.value = { app, install }
  uninstallPreview.value = null
  uninstallError.value = ''
  uninstallStopServices.value = true
  uninstallRemoveFiles.value = true
  uninstallRemoveUserData.value = false
  uninstallOpen.value = true
  void loadUninstallPreview()
}

function onUninstallActive(group: AppGroup): void {
  const entry = group.active
  if (entry) openUninstall(entry.app, entry.install)
}

async function loadUninstallPreview(): Promise<void> {
  const target = uninstallTarget.value
  if (!target) return
  uninstallLoading.value = true
  uninstallError.value = ''
  try {
    uninstallPreview.value = await previewUninstall(target.app.id, target.install.id)
  } catch (err) {
    uninstallError.value = describeError(err)
  } finally {
    uninstallLoading.value = false
  }
}

async function onConfirmUninstall(): Promise<void> {
  const target = uninstallTarget.value
  if (!target) return
  uninstallRunning.value = true
  try {
    const res = await uninstallInstall(target.app.id, target.install.id, {
      stop_services: uninstallStopServices.value,
      remove_files: uninstallRemoveFiles.value,
      remove_user_data: uninstallRemoveUserData.value,
    })
    const extra = res.errors?.length ? `，${res.errors.length} 条错误：${res.errors[0]}` : ''
    ElMessage.success(
      `已卸载：移除 ${res.removed_services?.length ?? 0} 个服务、${res.removed_files ?? 0} 个文件${extra}`,
    )
    uninstallOpen.value = false
    await loadApps()
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    uninstallRunning.value = false
  }
}

/* ------------------------------------------------------------ 部署服务 */

const deployOpen = ref(false)
const deployTarget = ref<{ app: AppView; install: InstallView } | null>(null)
const deployBundle = ref<DeploymentBundle | null>(null)
const deployLoading = ref(false)
const deployError = ref('')
const deployPending = ref<string[]>([])

function isDeployPending(key: string): boolean {
  return deployPending.value.includes(key)
}

function openDeployment(app: AppView, install: InstallView): void {
  deployTarget.value = { app, install }
  deployBundle.value = null
  deployError.value = ''
  deployOpen.value = true
  void loadDeployments()
}

function onDeployActive(group: AppGroup): void {
  const entry = group.active
  if (entry) openDeployment(entry.app, entry.install)
}

async function loadDeployments(): Promise<void> {
  const target = deployTarget.value
  if (!target) return
  deployLoading.value = true
  try {
    deployBundle.value = await getDeployments(target.app.id, target.install.id)
    deployError.value = ''
  } catch (err) {
    deployError.value = describeError(err)
  } finally {
    deployLoading.value = false
  }
}

function deployStatusText(service: DeploymentService): { tone: 'normal' | 'warn' | 'fault' | 'off' | 'plain' | 'tag' | 'proc'; text: string } {
  if (service.bound) return { tone: 'normal', text: '已加入' }
  if (service.status === 'conflict') return { tone: 'fault', text: '冲突' }
  if (service.status === 'invalid') return { tone: 'fault', text: '无效' }
  return { tone: 'plain', text: '可加入' }
}

function modeSummary(service: DeploymentService): string {
  const modes = service.modes ?? []
  if (!modes.length) return '无启动方式'
  return modes
    .map((mode) => {
      const exe = mode.executable ? String(mode.executable) : ''
      const args = Array.isArray(mode.args) ? mode.args.join(' ') : ''
      const ports = Array.isArray(mode.ports) && mode.ports.length ? `端口 ${mode.ports.join('/')}` : ''
      return [mode.label || mode.key || '', [exe, args].filter(Boolean).join(' '), ports].filter(Boolean).join(' · ')
    })
    .filter(Boolean)
    .join('；')
}

async function onAddDeployment(service: DeploymentService): Promise<void> {
  const target = deployTarget.value
  if (!target) return
  const key = `add:${service.bundle_service_id}`
  if (isDeployPending(key)) return
  deployPending.value = [...deployPending.value, key]
  try {
    const res = await addDeployments(target.app.id, target.install.id, [service.bundle_service_id])
    ElMessage.success(
      `已加入 ${res.added?.length ?? 0} 项（跳过 ${res.skipped?.length ?? 0}，冲突 ${res.conflicts?.length ?? 0}）`,
    )
    await loadDeployments()
    await loadApps()
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    deployPending.value = deployPending.value.filter((item) => item !== key)
  }
}

async function onRemoveDeployment(service: DeploymentService): Promise<void> {
  const target = deployTarget.value
  if (!target) return
  try {
    await ElMessageBox.confirm(
      `确定解绑「${service.label || service.bundle_service_id}」？正在运行的服务会先被停止。`,
      '解绑部署服务',
      { type: 'warning', confirmButtonText: '解绑', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  const key = `remove:${service.bundle_service_id}`
  deployPending.value = [...deployPending.value, key]
  try {
    const res = await removeDeployment(target.app.id, target.install.id, service.bundle_service_id, {
      stop: true,
    })
    ElMessage.success(
      res.stopped
        ? `已解绑并停止「${service.label || service.bundle_service_id}」`
        : `已解绑「${service.label || service.bundle_service_id}」`,
    )
    await loadDeployments()
    await loadApps()
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    deployPending.value = deployPending.value.filter((item) => item !== key)
  }
}

/* ------------------------------------------------------------ 推送 */

const pushOpen = ref(false)
const pushTarget = ref<{ app: AppView; install: InstallView } | null>(null)
const pushSources = ref<Array<{ id: string; name: string }>>([])
const pushSourceId = ref('')
const pushLoading = ref(false)
const pushSending = ref(false)
const pushError = ref('')

function openPush(app: AppView, install: InstallView): void {
  pushTarget.value = { app, install }
  pushSources.value = []
  pushSourceId.value = ''
  pushError.value = ''
  pushOpen.value = true
  void loadPushSources()
}

function onPushActive(group: AppGroup): void {
  const entry = group.active
  if (entry) openPush(entry.app, entry.install)
}

async function loadPushSources(): Promise<void> {
  pushLoading.value = true
  try {
    // 设置接口带 is_public，公开源只读、不参与推送；测试/旧后端若源列表为空再回退目录摘要。
    const settings = await getRepositorySettings()
    let available: Array<{ id?: string; name?: string; enabled?: boolean; is_public?: boolean }> =
      settings.sources ?? []
    if (!available.length) {
      const res = await listRepositories({ page: 1, page_size: 1 })
      available = res.sources ?? []
    }
    pushSources.value = available
      .filter((item) => Boolean(item.id) && item.enabled !== false && !item.is_public)
      .flatMap((item) => (item.id ? [{ id: item.id, name: item.name || item.id }] : []))
    if (pushSources.value.length) pushSourceId.value = pushSources.value[0].id
  } catch (err) {
    pushError.value = describeError(err)
  } finally {
    pushLoading.value = false
  }
}

const publishing = ref(new Set<string>())

function isGroupPublishing(group: AppGroup): boolean {
  return Boolean(group.active && publishing.value.has(group.active.app.id))
}

async function onPublish(app: AppView, install: InstallView): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `将「${app.name}」版本 ${install.version || install.id} 打包发布为资源服务快照？`,
      '发布到资源服务',
      { type: 'info', confirmButtonText: '发布', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  publishing.value = new Set(publishing.value).add(app.id)
  try {
    const res = await createPublishedItem({
      install_id: install.id,
      name: app.name,
      version: install.version || undefined,
    })
    ElMessage.success(`已发布（摘要 ${String(res.digest || '').slice(0, 12)}…）；可在「设置 → 资源服务」创建分享`)
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    const next = new Set(publishing.value)
    next.delete(app.id)
    publishing.value = next
  }
}

function onPublishActive(group: AppGroup): void {
  const entry = group.active
  if (entry) void onPublish(entry.app, entry.install)
}

async function onPush(): Promise<void> {
  const target = pushTarget.value
  if (!target) return
  if (!pushSourceId.value) {
    ElMessage.warning('请选择推送目标源')
    return
  }
  pushSending.value = true
  try {
    const res = await pushInstall({ install_id: target.install.id, source_id: pushSourceId.value })
    const digest = res.digest ? `（摘要 ${String(res.digest).slice(0, 12)}…）` : ''
    ElMessage.success(`已推送到目标源${digest}`)
    pushOpen.value = false
  } catch (err) {
    ElMessage.error(describeError(err))
  } finally {
    pushSending.value = false
  }
}

const emptyRepoHint = computed(() =>
  repoUnlocked.value
    ? hasPushTarget.value
      ? '“推送”可用于把已安装版本发布到其他资源源'
      : '当前只有公开源（只读），不提供推送'
    : '配置资源仓库后可把应用推送到其他资源源',
)
</script>

<template>
  <div class="page app-page">
    <PageHead
      title="应用"
      :sub="`${appGroups.length} 个应用；添加本地应用、切换版本、管理部署服务与卸载`"
    >
      <template #actions>
        <button class="btn" type="button" :disabled="loading" @click="loadApps">
          <Icon name="refresh" :size="14" />刷新
        </button>
        <button class="btn app-appbox-open" type="button" @click="openAppBox">
          <Icon name="upload" :size="14" />导入旧 AppBox 配置
        </button>
        <button class="btn btn-primary app-add-open" type="button" @click="openAdd">
          <Icon name="plus" :size="14" />添加应用
        </button>
      </template>
    </PageHead>

    <div v-if="error" class="finding bad">
      <Icon name="alert" :size="14" />读取应用失败：{{ error }}
    </div>

    <div class="app-toolbar">
      <input
        v-model="keyword"
        class="input app-search"
        type="search"
        aria-label="搜索应用"
        placeholder="搜索应用名称、标识或描述"
        @input="onKeywordInput"
        @keyup.enter="onKeywordSubmit"
      />
      <select
        v-model="category"
        class="select app-category"
        aria-label="按分类筛选应用"
        @change="loadApps"
      >
        <option value="">全部分类</option>
        <option v-for="item in categories" :key="item" :value="item">{{ item }}</option>
      </select>
      <select
        v-model="sortBy"
        class="select app-sort"
        aria-label="应用排序方式"
      >
        <option v-for="option in SORT_OPTIONS" :key="option.value" :value="option.value">
          {{ option.label }}
        </option>
      </select>
      <button class="btn app-search-btn" type="button" @click="onKeywordSubmit">
        <Icon name="search" :size="14" />搜索
      </button>
      <span class="app-toolbar-note">{{ emptyRepoHint }}</span>
    </div>

    <div v-if="loading" class="empty">正在加载应用…</div>

    <div v-else-if="!apps.length" class="empty app-empty">
      <div class="empty-title">还没有应用</div>
      把应用文件（exe / zip / 文件夹）拖到下面，或点右上角「添加应用」；也可以导入旧 AppBox 配置。
      <div class="app-empty-actions">
        <button class="btn btn-primary" type="button" @click="openAdd">
          <Icon name="plus" :size="14" />添加应用
        </button>
        <button class="btn" type="button" @click="openAppBox">
          <Icon name="upload" :size="14" />导入旧 AppBox 配置
        </button>
      </div>
      <div
        class="app-drop app-empty-drop"
        :class="{ 'is-over': dragOver }"
        @dragover.prevent="dragOver = true"
        @dragleave.prevent="dragOver = false"
        @drop.prevent="onDrop"
      >
        <Icon name="upload" :size="18" />
        <span>{{ uploading ? uploadProgress || '上传中…' : '拖入文件到这里上传' }}</span>
      </div>
    </div>

    <div v-else class="stack">
      <Card
        v-for="group in sortedGroups"
        :key="group.key"
        :title="group.app.name || group.app.id"
        :note="group.app.category || '未分类'"
        flush
      >
        <div class="app-group" :data-group-key="group.key">
          <div class="app-row" :data-app-id="group.app.id" :data-group-key="group.key">
            <AppEntry :info="localInfo(group.app, group.active?.install, group.entries.length)">
            <div class="app-main">
              <div class="app-title">
                <span class="app-name">{{ group.app.name || group.app.id }}</span>
                <span class="mono dim">{{ groupIdLabel(group) }}</span>
                <StatusPill
                  v-if="group.active"
                  tone="tag"
                  :text="`当前版本 ${group.active.install.version || '—'}`"
                />
                <StatusPill v-if="group.hasBundle" tone="plain" text="含部署清单" />
                <StatusPill v-if="group.multiApp" tone="plain" :text="`${group.apps.length} 个来源`" />
                <StatusPill v-if="group.multi" tone="plain" :text="`共 ${group.entries.length} 个版本`" />
              </div>
              <div v-if="group.app.description" class="app-desc">{{ group.app.description }}</div>
              <div class="app-meta">
                <span>安装数 <b>{{ group.entries.length }}</b></span>
                <span v-if="group.active?.install.install_path">
                  路径 <span class="mono">{{ group.active.install.install_path }}</span>
                </span>
                <span v-if="group.active?.install.source_id">
                  来源 <span class="mono">{{ group.active.install.source_id }}</span>
                </span>
              </div>
              <PluginDeployStatus
                v-if="group.active?.install.plugin_deploy"
                :deploy="group.active.install.plugin_deploy"
                :install-id="group.active.install.id"
                class="app-plugin-deploy"
                @changed="loadApps"
              />
            </div>

            </AppEntry>
            <div class="app-version-col">
              <label v-if="group.multi" class="field">
                <span class="field-label">版本切换</span>
                <select
                  class="select app-version"
                  :value="versionOption(group, group.active)"
                  aria-label="切换应用版本"
                  :disabled="isGroupActivating(group)"
                  @change="onSwitchVersion(group, $event)"
                >
                  <option v-for="entry in group.entries" :key="entryKey(entry)" :value="versionOption(group, entry)">
                    {{ group.multiApp ? `${sourceLabel(entry)} · ` : '' }}{{ entry.install.version || entry.install.id }}{{ entry.active ? '（当前）' : '' }}
                  </option>
                </select>
              </label>
              <span v-else-if="group.active" class="app-version-single">
                版本 {{ group.active.install.version || '—' }}
              </span>
              <button
                v-if="group.multi"
                class="btn btn-text app-versions-toggle"
                type="button"
                :aria-expanded="isExpanded(group.key)"
                @click="toggleExpanded(group.key)"
              >
                {{ isExpanded(group.key) ? '收起版本' : `展开 ${group.entries.length} 个版本` }}
              </button>
            </div>

            <div class="app-actions">
              <button
                class="btn btn-primary app-open"
                type="button"
                :disabled="!group.active || isGroupOpenPending(group)"
                @click="onOpenActive(group)"
              >
                <Icon name="play" :size="14" />打开
              </button>
              <button
                v-if="group.hasBundle"
                class="btn app-deploy"
                type="button"
                @click="onDeployActive(group)"
              >
                <Icon name="layers" :size="14" />部署服务
              </button>
              <button
                v-if="group.active"
                class="btn app-publish"
                type="button"
                :disabled="isGroupPublishing(group)"
                @click="onPublishActive(group)"
              >
                <Icon name="upload" :size="14" />{{ isGroupPublishing(group) ? '发布中…' : '发布' }}
              </button>
              <button
                v-if="repoUnlocked && hasPushTarget && group.active"
                class="btn app-push"
                type="button"
                @click="onPushActive(group)"
              >
                <Icon name="upload" :size="14" />推送
              </button>
              <button
                v-if="group.active"
                class="btn btn-text app-uninstall"
                type="button"
                @click="onUninstallActive(group)"
              >
                <Icon name="x" :size="14" />卸载
              </button>
              <div v-if="group.active" class="app-options-wrap" @click.stop>
                <button
                  class="btn btn-text app-options"
                  type="button"
                  aria-label="更多操作"
                  aria-haspopup="menu"
                  :aria-expanded="openMenuKey === `group:${group.key}`"
                  @click="toggleOptions(`group:${group.key}`, $event, group.active.app, group.active.install)"
                >
                  <span class="app-options-dots" aria-hidden="true">⋯</span>
                </button>
              </div>
            </div>
          </div>

          <!-- 版本明细：多版本才出现，默认折叠为一行；每条版本保留自己的 app/安装 id -->
          <div v-if="group.multi && isExpanded(group.key)" class="app-versions">
            <div
              v-for="entry in group.entries"
              :key="entryKey(entry)"
              class="app-version-row"
              :data-install-id="entry.install.id"
              :data-own-app-id="entry.app.id"
              :data-active="entry.active ? 'true' : 'false'"
            >
              <AppEntry :info="localInfo(entry.app, entry.install)">
              <div class="app-version-info">
                <div class="app-version-head">
                  <span class="app-version-tag">版本 {{ entry.install.version || entry.install.id }}</span>
                  <StatusPill v-if="entry.active" tone="tag" text="当前" />
                  <StatusPill
                    v-if="hasDeployableBundle(entry)"
                    tone="plain"
                    text="含部署清单"
                  />
                  <span v-if="entryKindLabel(entry.install.kind)" class="dim">
                    {{ entryKindLabel(entry.install.kind) }}
                  </span>
                  <span v-if="group.multiApp" class="mono dim">{{ entry.app.id }}</span>
                </div>
                <div class="app-version-meta">
                  <span>路径 <span class="mono">{{ entry.install.install_path || '—' }}</span></span>
                  <span>来源 <span class="mono">{{ sourceLabel(entry) }}</span></span>
                </div>
                <PluginDeployStatus
                  v-if="entry.install.plugin_deploy"
                  :deploy="entry.install.plugin_deploy"
                  :install-id="entry.install.id"
                  class="app-version-plugin-deploy"
                  @changed="loadApps"
                />
              </div>
              </AppEntry>
              <div class="app-version-actions">
                <button
                  class="btn btn-primary app-ver-open"
                  type="button"
                  :disabled="isPending(`open:${entry.app.id}`)"
                  @click="onOpen(entry.app, entry.install)"
                >
                  <Icon name="play" :size="14" />打开
                </button>
                <button
                  v-if="!entry.active"
                  class="btn app-ver-activate"
                  type="button"
                  :aria-label="`切换到版本 ${entry.install.version || entry.install.id}`"
                  :disabled="isPending(`activate:${entry.app.id}`)"
                  @click="onActivate(group, entry)"
                >
                  设为当前
                </button>
                <button
                  v-if="hasDeployableBundle(entry)"
                  class="btn app-ver-deploy"
                  type="button"
                  @click="openDeployment(entry.app, entry.install)"
                >
                  <Icon name="layers" :size="14" />部署服务
                </button>
                <button
                  class="btn app-ver-publish"
                  type="button"
                  :disabled="publishing.has(entry.app.id)"
                  @click="onPublish(entry.app, entry.install)"
                >
                  <Icon name="upload" :size="14" />{{ publishing.has(entry.app.id) ? '发布中…' : '发布' }}
                </button>
                <button
                  v-if="repoUnlocked && hasPushTarget"
                  class="btn app-ver-push"
                  type="button"
                  @click="openPush(entry.app, entry.install)"
                >
                  <Icon name="upload" :size="14" />推送
                </button>
                <button
                  class="btn btn-text app-ver-uninstall"
                  type="button"
                  @click="openUninstall(entry.app, entry.install)"
                >
                  <Icon name="x" :size="14" />卸载
                </button>
                <div class="app-options-wrap" @click.stop>
                  <button
                    class="btn btn-text app-options"
                    type="button"
                    :aria-label="`版本 ${entry.install.version || entry.install.id} 更多操作`"
                    aria-haspopup="menu"
                    :aria-expanded="openMenuKey === versionMenuKey(entry)"
                    @click="toggleOptions(versionMenuKey(entry), $event, entry.app, entry.install)"
                  >
                    <span class="app-options-dots" aria-hidden="true">⋯</span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </Card>
    </div>

    <!-- 添加应用 -->
    <div v-if="addOpen" class="modal-mask" @click.self="!uploading && (addOpen = false)">
      <div class="modal app-modal" role="dialog" aria-modal="true" aria-label="添加应用">
        <div class="modal-head">
          <Icon name="plus" :size="18" />
          <div>
            <h3>添加应用</h3>
            <div class="modal-note">上传文件/文件夹会先传到后端暂存区，再以「复制」方式导入托管目录</div>
          </div>
          <button class="icon-btn" type="button" style="margin-left: auto" aria-label="关闭添加应用" @click="!uploading && (addOpen = false)">
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div
          class="app-drop"
          :class="{ 'is-over': dragOver }"
          @dragover.prevent="dragOver = true"
          @dragleave.prevent="dragOver = false"
          @drop.prevent="onDrop"
        >
          <Icon name="upload" :size="20" />
          <span>{{ uploading ? uploadProgress || '上传中…' : '把应用文件、zip 或文件夹拖到这里' }}</span>
          <span class="dim">支持单个文件或多个文件；文件夹会逐个上传后尝试按目录导入</span>
          <input
            ref="fileInput"
            class="app-file-input"
            type="file"
            multiple
            aria-label="选择应用文件上传"
            @change="onPickFiles"
          />
          <input
            ref="dirInput"
            class="app-file-input"
            type="file"
            webkitdirectory
            multiple
            aria-label="选择应用文件夹上传"
            @change="onPickFiles"
          />
        </div>

        <div class="app-add-actions">
          <button class="btn" type="button" :disabled="uploading" @click="pickFiles">
            <Icon name="folder" :size="14" />选择文件上传
          </button>
          <button class="btn" type="button" :disabled="uploading" @click="pickFolder">
            <Icon name="folder" :size="14" />选择文件夹上传
          </button>
          <span v-if="uploading" class="field-hint">{{ uploadProgress }}</span>
        </div>

        <div class="app-manual">
          <div class="field-label">或从本机路径导入</div>
          <div class="app-manual-row">
            <input
              v-model="manualPath"
              class="input mono app-manual-path"
              type="text"
              spellcheck="false"
              aria-label="本机路径"
              placeholder="C:\Tools\myapp.exe 或目录路径"
            />
            <select v-model="manualKind" class="select" aria-label="导入方式">
              <option value="copy">复制到托管目录</option>
              <option value="reference">引用原路径</option>
            </select>
            <button class="btn btn-primary app-import-path" type="button" :disabled="importingPath" @click="onImportPath">
              {{ importingPath ? '导入中…' : '导入' }}
            </button>
          </div>
          <div class="app-manual-row">
            <input v-model="manualName" class="input" type="text" aria-label="应用名称" placeholder="名称（可选）" />
            <input v-model="manualVersion" class="input" type="text" aria-label="应用版本" placeholder="版本（可选）" />
          </div>
          <span class="field-hint">zip 应用包会解压到托管区；引用型只登记原路径，不复制文件。</span>
        </div>
      </div>
    </div>

    <!-- 旧 AppBox 配置导入 -->
    <div v-if="appboxOpen" class="modal-mask" @click.self="appboxOpen = false">
      <div class="modal app-modal" role="dialog" aria-modal="true" aria-label="导入旧 AppBox 配置">
        <div class="modal-head">
          <Icon name="upload" :size="18" />
          <div>
            <h3>导入旧 AppBox 配置</h3>
            <div class="modal-note">只读解析旧的 ConfigAppBox.yml 与各工作区 ConfigAppList.yml，确认后才写入</div>
          </div>
          <button class="icon-btn" type="button" style="margin-left: auto" aria-label="关闭导入旧 AppBox 配置" @click="appboxOpen = false">
            <Icon name="x" :size="14" />
          </button>
        </div>

        <label class="field">
          <span class="field-label">配置路径（可选）</span>
          <input
            v-model="appboxPath"
            class="input mono"
            type="text"
            spellcheck="false"
            aria-label="旧 AppBox 配置路径"
            placeholder="留空使用默认位置"
          />
        </label>

        <div class="app-dialog-actions">
          <button class="btn appbox-preview" type="button" :disabled="appboxPreviewing" @click="onPreviewAppBox">
            <Icon name="search" :size="14" />{{ appboxPreviewing ? '解析中…' : '预览' }}
          </button>
          <button
            class="btn btn-primary appbox-confirm"
            type="button"
            :disabled="appboxImporting || !appboxPreview || !appboxPreview.found"
            @click="onConfirmAppBox"
          >
            {{ appboxImporting ? '导入中…' : '确认导入' }}
          </button>
        </div>

        <div v-if="appboxPreview" class="appbox-result">
          <div v-if="!appboxPreview.found" class="finding bad">
            <Icon name="alert" :size="14" />没有找到旧 AppBox 配置，请检查路径。
          </div>
          <template v-else>
            <p class="field-hint">配置：<span class="mono">{{ appboxPreview.config_path }}</span></p>
            <table v-if="appboxPreview.items?.length" class="table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>版本</th>
                  <th>路径</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(item, index) in appboxPreview.items" :key="item.id || index">
                  <td>{{ item.name || item.app_id || '—' }}</td>
                  <td class="mono">{{ item.version || '—' }}</td>
                  <td class="mono appbox-path">{{ item.install_path || item.entry || '—' }}</td>
                  <td>
                    <StatusPill
                      :tone="item.duplicate ? 'off' : 'normal'"
                      :text="item.duplicate ? '已存在（重复）' : '可导入'"
                    />
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-else class="dim">没有可导入的条目。</div>
            <div v-if="appboxPreview.skipped?.length" class="appbox-skipped">
              <div class="field-label">跳过 {{ appboxPreview.skipped.length }} 项</div>
              <ul>
                <li v-for="(item, index) in appboxPreview.skipped" :key="index">{{ entryText(item) }}</li>
              </ul>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- 卸载预览与确认 -->
    <div v-if="uninstallOpen" class="modal-mask" @click.self="!uninstallRunning && (uninstallOpen = false)">
      <div class="modal app-modal" role="dialog" aria-modal="true" aria-label="卸载应用">
        <div class="modal-head">
          <Icon name="x" :size="18" />
          <div>
            <h3>卸载 · {{ uninstallTarget?.app.name || uninstallTarget?.app.id }}</h3>
            <div class="modal-note">版本 {{ uninstallTarget?.install.version || '—' }}；用户数据默认保留</div>
          </div>
          <button class="icon-btn" type="button" style="margin-left: auto" aria-label="关闭卸载" @click="!uninstallRunning && (uninstallOpen = false)">
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div v-if="uninstallError" class="finding bad">
          <Icon name="alert" :size="14" />读取卸载预览失败：{{ uninstallError }}
        </div>
        <div v-else-if="uninstallLoading && !uninstallPreview" class="empty">正在读取卸载预览…</div>
        <template v-else-if="uninstallPreview">
          <div class="app-preview-block">
            <div class="field-label">关联服务</div>
            <div v-if="!uninstallPreview.services.length" class="dim">没有关联的部署服务。</div>
            <ul v-else class="app-preview-list">
              <li v-for="svc in uninstallPreview.services" :key="svc.service_id">
                {{ svc.label || svc.service_id }}
                <span class="mono dim">{{ svc.service_id }}</span>
                <StatusPill
                  :tone="svc.running ? 'normal' : 'off'"
                  :text="svc.running ? '运行中' : '未运行'"
                />
              </li>
            </ul>
          </div>
          <div class="app-preview-block">
            <div class="field-label">程序文件（{{ uninstallPreview.files.length }} 个）</div>
            <ul class="app-preview-list app-preview-files">
              <li v-for="(file, index) in uninstallPreview.files" :key="index" class="mono">{{ file }}</li>
            </ul>
          </div>
          <div v-if="uninstallPreview.kept_user_data?.length" class="app-preview-block">
            <div class="field-label">默认保留的用户数据（{{ uninstallPreview.kept_user_data.length }} 项）</div>
            <ul class="app-preview-list app-preview-files">
              <li v-for="(file, index) in uninstallPreview.kept_user_data" :key="index" class="mono">{{ file }}</li>
            </ul>
          </div>

          <div class="app-check-list">
            <label class="app-check">
              <input v-model="uninstallStopServices" type="checkbox" />
              <span>卸载前停止关联服务</span>
            </label>
            <label class="app-check">
              <input v-model="uninstallRemoveFiles" type="checkbox" />
              <span>删除托管安装的文件（引用型永不删原文件）</span>
            </label>
            <label class="app-check">
              <input v-model="uninstallRemoveUserData" type="checkbox" />
              <span>一并删除用户数据（谨慎）</span>
            </label>
          </div>
        </template>

        <div class="app-dialog-actions">
          <button class="btn" type="button" :disabled="uninstallRunning" @click="uninstallOpen = false">取消</button>
          <button
            class="btn btn-danger app-uninstall-confirm"
            type="button"
            :disabled="uninstallRunning || !uninstallPreview"
            @click="onConfirmUninstall"
          >
            {{ uninstallRunning ? '卸载中…' : '确认卸载' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 部署服务预览 / 加入 / 解绑 -->
    <div v-if="deployOpen" class="modal-mask" @click.self="deployOpen = false">
      <div class="modal app-modal app-modal-wide" role="dialog" aria-modal="true" aria-label="部署服务">
        <div class="modal-head">
          <Icon name="layers" :size="18" />
          <div>
            <h3>部署服务 · {{ deployTarget?.app.name || deployTarget?.app.id }}</h3>
            <div class="modal-note">
              版本 {{ deployTarget?.install.version || '—' }}；来自包根 apphub.yaml 的托管服务
            </div>
          </div>
          <button class="icon-btn" type="button" style="margin-left: auto" aria-label="关闭部署服务" @click="deployOpen = false">
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div v-if="deployError" class="finding bad">
          <Icon name="alert" :size="14" />读取部署清单失败：{{ deployError }}
        </div>
        <div v-else-if="deployLoading && !deployBundle" class="empty">正在读取部署清单…</div>
        <template v-else-if="deployBundle">
          <div v-if="!deployBundle.bundle?.present" class="finding">
            <Icon name="info" :size="14" />
            {{ deployBundle.bundle?.error || '这个安装包里没有 apphub.yaml 部署清单。' }}
          </div>
          <div v-else-if="!deployBundle.services?.length" class="empty">
            清单里没有声明可托管的服务。
          </div>
          <table v-else class="table deploy-table">
            <thead>
              <tr>
                <th>服务</th>
                <th>启动方式</th>
                <th>状态</th>
                <th class="actions">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="svc in deployBundle.services"
                :key="svc.bundle_service_id"
                :data-bundle-service="svc.bundle_service_id"
              >
                <td>
                  <div class="deploy-label">{{ svc.label || svc.bundle_service_id }}</div>
                  <div class="mono dim">{{ svc.service_id }}</div>
                  <div v-if="svc.reason" class="deploy-reason">{{ svc.reason }}</div>
                </td>
                <td class="deploy-modes">{{ modeSummary(svc) }}</td>
                <td>
                  <StatusPill :tone="deployStatusText(svc).tone" :text="deployStatusText(svc).text" />
                </td>
                <td class="actions">
                  <button
                    v-if="!svc.bound && svc.status === 'available'"
                    class="btn btn-primary deploy-add"
                    type="button"
                    :disabled="isDeployPending(`add:${svc.bundle_service_id}`)"
                    @click="onAddDeployment(svc)"
                  >
                    加入
                  </button>
                  <button
                    v-if="svc.bound"
                    class="btn btn-text deploy-remove"
                    type="button"
                    :disabled="isDeployPending(`remove:${svc.bundle_service_id}`)"
                    @click="onRemoveDeployment(svc)"
                  >
                    解绑
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </template>
      </div>
    </div>

    <!-- 推送 -->
    <div v-if="pushOpen" class="modal-mask" @click.self="pushOpen = false">
      <div class="modal app-modal" role="dialog" aria-modal="true" aria-label="推送应用">
        <div class="modal-head">
          <Icon name="upload" :size="18" />
          <div>
            <h3>推送 · {{ pushTarget?.app.name || pushTarget?.app.id }}</h3>
            <div class="modal-note">把已安装版本打包并推送到目标资源源（需要写令牌）</div>
          </div>
          <button class="icon-btn" type="button" style="margin-left: auto" aria-label="关闭推送" @click="pushOpen = false">
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div v-if="pushError" class="finding bad">
          <Icon name="alert" :size="14" />读取可用源失败：{{ pushError }}
        </div>
        <div v-else-if="pushLoading" class="empty">正在读取可用源…</div>
        <div v-else-if="!pushSources.length" class="empty">
          没有可用的推送目标源：请先在设置里启用私有资源源并配置写令牌（公开源只读，不参与推送）。
        </div>
        <label v-else class="field">
          <span class="field-label">目标源</span>
          <select v-model="pushSourceId" class="select" aria-label="推送目标源">
            <option v-for="source in pushSources" :key="source.id" :value="source.id">
              {{ source.name }}
            </option>
          </select>
        </label>

        <div class="app-dialog-actions">
          <button class="btn" type="button" :disabled="pushSending" @click="pushOpen = false">取消</button>
          <button
            class="btn btn-primary app-push-confirm"
            type="button"
            :disabled="pushSending || !pushSources.length"
            @click="onPush"
          >
            {{ pushSending ? '推送中…' : '推送' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 条目选项菜单：Teleport 到 body 做 fixed 定位，避免被卡片/滚动容器裁切 -->
    <Teleport to="body">
      <div
        v-if="openMenuKey && menuTarget"
        class="app-options-menu"
        :style="{ left: `${menuPos.left}px`, top: `${menuPos.top}px` }"
        role="menu"
        aria-label="应用操作"
        @click.stop
      >
        <button
          class="app-options-item app-opt-open-dir"
          type="button"
          role="menuitem"
          @click="onOpenFolder(menuTarget.app, menuTarget.install, 'install_dir')"
        >打开所在目录</button>
        <button
          class="app-options-item app-opt-package-dir"
          type="button"
          role="menuitem"
          @click="onOpenFolder(menuTarget.app, menuTarget.install, 'package_dir')"
        >打开包所在目录</button>
        <button
          class="app-options-item app-opt-copy-path"
          type="button"
          role="menuitem"
          @click="onCopyPackagePath(menuTarget.install)"
        >复制包路径</button>
        <button
          class="app-options-item app-opt-copy"
          type="button"
          role="menuitem"
          @click="openCopyPackage(menuTarget.app, menuTarget.install)"
        >复制包到…</button>
        <div class="app-options-sep" role="separator"></div>
        <button
          class="app-options-item app-opt-edit"
          type="button"
          role="menuitem"
          @click="openEditApp(menuTarget.app)"
        >修改属性</button>
      </div>
    </Teleport>

    <!-- 复制包到指定目录 -->
    <div v-if="copyOpen" class="modal-mask" @click.self="!copyRunning && (copyOpen = false)">
      <div class="modal app-modal" role="dialog" aria-modal="true" aria-label="复制包">
        <div class="modal-head">
          <Icon name="folder" :size="18" />
          <div>
            <h3>复制包 · {{ copyTarget?.app.name || copyTarget?.app.id }}</h3>
            <div class="modal-note">
              目录安装会打成 zip，单文件安装按原文件复制；只复制、不修改原安装
            </div>
          </div>
          <button class="icon-btn" type="button" style="margin-left: auto" aria-label="关闭复制包" @click="!copyRunning && (copyOpen = false)">
            <Icon name="x" :size="14" />
          </button>
        </div>

        <div class="app-copy-source">
          <div class="field-label">包来源（{{ copyTarget?.install.version || '—' }}）</div>
          <div class="mono app-copy-path">{{ copyTarget?.install.install_path || '—' }}</div>
        </div>

        <label class="field">
          <span class="field-label">目标目录（绝对路径）</span>
          <input
            v-model="copyDest"
            class="input mono app-copy-dest"
            type="text"
            spellcheck="false"
            aria-label="复制包目标目录"
            placeholder="例如 D:\Backup 或 C:\Users\demo\Desktop"
          />
          <span class="field-hint">目录不存在会自动创建；目标重名时自动追加 -2、-3，不覆盖已有文件。</span>
        </label>

        <div class="app-dialog-actions">
          <button class="btn" type="button" :disabled="copyRunning" @click="copyOpen = false">取消</button>
          <button
            class="btn btn-primary app-copy-confirm"
            type="button"
            :disabled="copyRunning || !copyTarget"
            @click="onConfirmCopyPackage"
          >
            {{ copyRunning ? '复制中…' : '复制到这里' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 修改应用属性 -->
    <div v-if="editOpen" class="modal-mask" @click.self="!editSaving && (editOpen = false)">
      <div class="modal app-modal" role="dialog" aria-modal="true" aria-label="修改应用属性">
        <div class="modal-head">
          <Icon name="gear" :size="18" />
          <div>
            <h3>修改属性 · {{ editTarget?.name || editTarget?.id }}</h3>
            <div class="modal-note">
              目标应用：{{ editTarget?.id }}；只修改应用级展示信息，不改安装目录、入口与版本记录
            </div>
          </div>
          <button class="icon-btn" type="button" style="margin-left: auto" aria-label="关闭修改属性" @click="!editSaving && (editOpen = false)">
            <Icon name="x" :size="14" />
          </button>
        </div>

        <label class="field">
          <span class="field-label">名称</span>
          <input
            v-model="editForm.name"
            class="input app-edit-name"
            type="text"
            aria-label="应用名称"
            placeholder="应用名称（必填）"
          />
        </label>
        <label class="field">
          <span class="field-label">分类</span>
          <input
            v-model="editForm.category"
            class="input app-edit-category"
            type="text"
            aria-label="应用分类"
            placeholder="分类（可留空表示未分类）"
          />
        </label>
        <label class="field">
          <span class="field-label">描述</span>
          <textarea
            v-model="editForm.description"
            class="input app-edit-description"
            rows="3"
            aria-label="应用描述"
            placeholder="描述（可留空）"
          ></textarea>
        </label>

        <div class="app-dialog-actions">
          <button class="btn" type="button" :disabled="editSaving" @click="editOpen = false">取消</button>
          <button
            class="btn btn-primary app-edit-save"
            type="button"
            :disabled="editSaving || !editTarget"
            @click="onConfirmEditApp"
          >
            {{ editSaving ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.app-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 12px 0;
  flex-wrap: wrap;
}

.app-search {
  width: 260px;
}

.app-category {
  width: 160px;
}

.app-sort {
  width: 172px;
}

.app-toolbar-note {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--faint);
}

.app-empty {
  max-width: 620px;
  margin: 36px auto;
}

.app-empty-actions {
  display: flex;
  justify-content: center;
  gap: 10px;
  margin: 14px 0;
}

.app-empty-drop {
  margin-top: 8px;
}

.app-row {
  display: flex;
  align-items: center;
  gap: 16px;
  padding: 12px var(--card-pad);
  flex-wrap: wrap;
}

.app-row :deep(.entry-trigger), .app-version-row :deep(.entry-trigger) { flex: 1; min-width: min(285px, 100%); }
.app-main {
  flex: 1;
  min-width: 220px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.app-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.app-name {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text);
}

.app-desc {
  font-size: 12px;
  color: var(--muted);
}

.app-meta {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  font-size: 11.5px;
  color: var(--faint);
}

.app-meta b {
  color: var(--text);
  font-weight: 500;
}

.app-version-col {
  min-width: 150px;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

.app-version-single {
  font-size: 12px;
  color: var(--muted);
}

.app-versions-toggle {
  height: auto;
  padding: 1px 0;
  font-size: 11.5px;
}

.app-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.app-options-wrap {
  display: inline-flex;
}

.app-options {
  min-width: 30px;
  height: 28px;
  padding: 0 7px;
  color: var(--muted);
}

.app-options:hover {
  color: var(--text);
}

.app-options-dots {
  display: block;
  font-size: 18px;
  line-height: 1;
  letter-spacing: 1px;
  transform: translateY(-2px);
}

.app-options-menu {
  position: fixed;
  z-index: 2000;
  min-width: 180px;
  max-width: calc(100vw - 16px);
  padding: 5px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--sheet);
  box-shadow: 0 8px 24px rgba(15, 23, 42, .14);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.app-options-item {
  display: flex;
  align-items: center;
  width: 100%;
  padding: 7px 10px;
  border: 0;
  border-radius: var(--r-control);
  background: transparent;
  color: var(--text);
  font: inherit;
  font-size: 12.5px;
  text-align: left;
  white-space: nowrap;
  cursor: pointer;
}

.app-options-item:hover,
.app-options-item:focus-visible {
  background: var(--active);
  outline: none;
}

.app-options-sep {
  height: 1px;
  margin: 4px 6px;
  background: var(--rule);
}

.app-group {
  min-width: 0;
}

.app-versions {
  border-top: 1px solid var(--rule);
  background: var(--raised);
  display: flex;
  flex-direction: column;
}

.app-version-row {
  display: flex;
  align-items: center;
  gap: 10px 14px;
  padding: 10px var(--card-pad);
  flex-wrap: wrap;
}

.app-version-row + .app-version-row {
  border-top: 1px dashed var(--rule);
}

.app-version-info {
  flex: 1;
  min-width: 240px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.app-version-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.app-version-tag {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text);
}

.app-version-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 3px 14px;
  font-size: 11.5px;
  color: var(--faint);
}

.app-version-meta .mono {
  color: var(--muted);
  overflow-wrap: anywhere;
}

.app-version-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  flex-wrap: wrap;
}

@media (max-width: 900px) {
  .app-version-actions {
    justify-content: flex-start;
  }

  .app-sort {
    width: 150px;
  }
}

.app-copy-source {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--rule);
  border-radius: var(--r-card);
  background: var(--raised);
}

.app-copy-path {
  font-size: 11.5px;
  color: var(--muted);
  overflow-wrap: anywhere;
}

textarea.app-edit-description {
  min-height: 72px;
  resize: vertical;
  line-height: 1.5;
  height: auto;
  padding: 8px 10px;
}

.app-modal {
  width: min(720px, calc(100vw - 32px));
  max-height: calc(100vh - 80px);
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.app-modal-wide {
  width: min(900px, calc(100vw - 32px));
}

.app-drop {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 18px;
  border: 1px dashed var(--control);
  border-radius: var(--r-card);
  background: var(--raised);
  color: var(--muted);
  text-align: center;
}

.app-drop.is-over {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-soft);
}

.app-file-input {
  display: none;
}

.app-add-actions,
.app-dialog-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.app-dialog-actions {
  justify-content: flex-end;
}

.app-manual {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
}

.app-manual-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.app-manual-row .input {
  flex: 1;
  min-width: 160px;
}

.appbox-result {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.appbox-path {
  max-width: 280px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.appbox-skipped ul,
.app-preview-list {
  margin: 6px 0 0;
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--muted);
}

.app-preview-list li {
  display: list-item;
}

.app-preview-list .pill {
  margin-left: 6px;
}

.app-preview-block {
  margin-bottom: 10px;
}

.app-preview-files {
  max-height: 110px;
  overflow-y: auto;
}

.app-check-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 8px;
}

.app-check {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: var(--text);
}

.deploy-label {
  font-weight: 500;
}

.deploy-reason {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--fault-ink);
}

.deploy-modes {
  font-size: 11.5px;
  color: var(--muted);
  max-width: 320px;
}
</style>
