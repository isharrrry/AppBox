<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import Card from '@/ui/Card.vue'
import Icon from '@/ui/Icon.vue'
import StatusPill from '@/ui/StatusPill.vue'
import {
  ApiError,
  CODE_UNAUTHORIZED,
  OfflineError,
  TimeoutError,
  UnauthorizedError,
  UPLOAD_TIMEOUT_MS,
  apiStatus,
  describeError,
  getToken,
  request,
  type Envelope,
} from '@/api/http'
import { refreshPlugins } from '@/store/shell'
import type { PluginInfo, PluginsPayload } from '@/plugin-sdk/types'
import { emitPluginEvent } from '@/plugin-sdk/ctx'

/**
 * 设置 → 插件管理（壳固定 Tab）。
 *
 * 覆盖 `/api/plugins*` 全部管理动作：
 * - 列表与状态/错误/consent/诊断/来源/权限标签；
 * - 启用/禁用/重载/立即激活/固定/卸载；
 * - 主用提供方（preferred_providers）与路由主用（route_overrides）；
 * - 本地 zip 原始字节上传、本机目录安装、官方本地包一键安装。
 *
 * 写操作成功后同时刷新 store（路由/导航/设置 Tab 即时联动）与本页载荷（诊断/偏好快照）。
 */

type PillTone = 'normal' | 'warn' | 'fault' | 'off' | 'plain' | 'tag' | 'proc'

interface AvailablePackage {
  packageId: string
  pluginId: string
  name: string
  version: string
  description: string
  installed: boolean
}

interface RouteTargetRow {
  target: string
  defaultLabel: string
  candidates: Array<{ id: string; label: string }>
}

const payload = ref<PluginsPayload | null>(null)
const loading = ref(false)
const refreshBusy = ref(false)
const loadError = ref('')

const plugins = computed<PluginInfo[]>(() => payload.value?.plugins ?? [])
const diagnostics = computed(() => payload.value?.diagnostics ?? [])
const activePlugins = computed(() => plugins.value.filter((item) => item.status === 'active'))
const runningCount = computed(() => activePlugins.value.length)
const profileText = computed(() => payload.value?.profile || '—')
const safeMode = computed(() => Boolean(payload.value?.safe_mode))
const revision = computed(() => payload.value?.revision ?? 0)

const actionBusy = reactive<Record<string, string>>({})
const providerDraft = reactive<Record<string, string>>({})
const routeDraft = reactive<Record<string, string>>({})
const providerSaving = ref(false)
const routeSaving = ref(false)

const availablePackages = ref<AvailablePackage[]>([])
const availableLoading = ref(false)
const availableError = ref('')
const installingPackage = reactive<Record<string, boolean>>({})

const zipFile = ref<File | null>(null)
const zipInput = ref<HTMLInputElement | null>(null)
const installingZip = ref(false)
const dirPath = ref('')
const dirEnable = ref(true)
const installingDir = ref(false)

/* ------------------------------------------------------------ 载荷与规范化 */

function isPluginsPayload(value: unknown): value is PluginsPayload {
  if (!value || typeof value !== 'object') return false
  const obj = value as Record<string, unknown>
  return Array.isArray(obj.plugins) && typeof obj.revision === 'number'
}

function normalizePayload(raw: unknown): PluginsPayload {
  const data = (raw && typeof raw === 'object' ? raw : {}) as Partial<PluginsPayload>
  return {
    revision: typeof data.revision === 'number' && Number.isFinite(data.revision) ? data.revision : 0,
    root_claimed: Boolean(data.root_claimed),
    profile: typeof data.profile === 'string' ? data.profile : '',
    safe_mode: Boolean(data.safe_mode),
    route_overrides:
      data.route_overrides && typeof data.route_overrides === 'object'
        ? { ...data.route_overrides }
        : {},
    preferred_providers:
      data.preferred_providers && typeof data.preferred_providers === 'object'
        ? { ...data.preferred_providers }
        : {},
    diagnostics: Array.isArray(data.diagnostics) ? data.diagnostics : [],
    plugins: Array.isArray(data.plugins)
      ? data.plugins.filter((item): item is PluginInfo => Boolean(item && typeof item.id === 'string'))
      : [],
  }
}

const providerServices = computed<string[]>(() => {
  const keys = new Set<string>(['apphub.event-log'])
  for (const key of Object.keys(payload.value?.preferred_providers ?? {})) keys.add(key)
  return [...keys]
})

const routeTargets = computed<RouteTargetRow[]>(() => {
  const nameOf = new Map(plugins.value.map((item) => [item.id, item.name || item.id]))
  const candidatesByTarget = new Map<string, Map<string, string>>()
  const defaultByTarget = new Map<string, string>()

  for (const plugin of plugins.value) {
    for (const route of plugin.contributes?.routes ?? []) {
      if (!route || typeof route !== 'object') continue
      const target = String(route.mountPath || route.replaces || route.path || '')
      if (!target) continue
      if (route.replaces) {
        const candidates = candidatesByTarget.get(target) ?? new Map<string, string>()
        candidates.set(
          plugin.id,
          `${nameOf.get(plugin.id) || plugin.id} · ${plugin.id}${route.title ? `（${route.title}）` : ''}`,
        )
        candidatesByTarget.set(target, candidates)
      }
      // 「默认」= 取消 override 后按优先级胜出的非替换实现；多个非替换实现时优先取 effective 的那条。
      if (!route.replaces) {
        if (!defaultByTarget.has(target) || route.effective === true) {
          defaultByTarget.set(target, plugin.id)
        }
      } else if (route.effective === true && !defaultByTarget.has(target)) {
        defaultByTarget.set(target, plugin.id)
      }
    }
  }

  for (const target of Object.keys(payload.value?.route_overrides ?? {})) {
    if (!candidatesByTarget.has(target)) candidatesByTarget.set(target, new Map())
  }

  return [...candidatesByTarget.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([target, candidates]) => {
      const defaultId = defaultByTarget.get(target) || ''
      return {
        target,
        defaultLabel: defaultId
          ? `默认（自动选择：${nameOf.get(defaultId) || defaultId}）`
          : '默认（自动选择）',
        candidates: [...candidates.entries()].map(([id, label]) => ({ id, label })),
      }
    })
})

function resetDrafts(): void {
  for (const key of Object.keys(providerDraft)) delete providerDraft[key]
  for (const key of Object.keys(routeDraft)) delete routeDraft[key]

  const providers = payload.value?.preferred_providers ?? {}
  for (const service of providerServices.value) {
    providerDraft[service] = providers[service] ?? ''
  }
  const overrides = payload.value?.route_overrides ?? {}
  for (const row of routeTargets.value) {
    routeDraft[row.target] = overrides[row.target] ?? ''
  }
}

function applyPayload(next: PluginsPayload): void {
  payload.value = next
  resetDrafts()
}

let loadSeq = 0
async function loadPayload(): Promise<void> {
  const seq = ++loadSeq
  loading.value = true
  try {
    const data = await request<unknown>('/api/plugins')
    if (seq !== loadSeq) return
    applyPayload(normalizePayload(data))
    loadError.value = ''
  } catch (error) {
    if (seq !== loadSeq) return
    loadError.value = describeError(error)
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

async function refreshAfterMutation(): Promise<void> {
  await Promise.all([refreshPlugins(), loadPayload()])
}

function asString(value: unknown): string {
  if (typeof value === 'string') return value
  return value == null ? '' : String(value)
}

/** 兼容后端 available 的几种形状（`id`/`packageId`/`dirName`/`installedVersion`）。 */
function normalizeAvailable(raw: unknown, currentPlugins: PluginInfo[]): AvailablePackage[] {
  const source = raw as Record<string, unknown> | null
  const list: any[] = Array.isArray(raw)
    ? raw
    : Array.isArray(source?.packages)
      ? (source?.packages as any[])
      : Array.isArray(source?.items)
        ? (source?.items as any[])
        : []
  const installedIds = new Set(currentPlugins.map((item) => item.id))
  const installedRefs = new Set(
    currentPlugins.map((item) => `${item.id}@${item.version ?? ''}`),
  )

  return list
    .filter((item) => item && typeof item === 'object')
    .map((item) => {
      const dirName = asString(item.dir_name ?? item.dirName)
      const rawId = asString(item.plugin_id ?? item.pluginId ?? item.id)
      const rawVersion = asString(item.version)
      const dirId = dirName.includes('@') ? dirName.split('@')[0] : dirName
      const dirVersion = dirName.includes('@') ? dirName.slice(dirName.indexOf('@') + 1) : ''
      const pluginId = rawId || dirId || asString(item.package_id ?? item.packageId)
      const version = rawVersion || dirVersion
      const packageId =
        asString(item.package_id ?? item.packageId) ||
        dirName ||
        (version ? `${pluginId}@${version}` : pluginId)
      const installed =
        typeof item.installed === 'boolean'
          ? item.installed
          : installedRefs.has(`${pluginId}@${version}`) || installedIds.has(pluginId)
      return {
        packageId,
        pluginId,
        name: asString(item.name) || asString(item.label) || pluginId,
        version,
        description: asString(item.description),
        installed,
      }
    })
    .filter((item) => Boolean(item.packageId))
}

async function loadAvailable(): Promise<void> {
  availableLoading.value = true
  availableError.value = ''
  try {
    const raw = await request<unknown>('/api/plugins/available')
    availablePackages.value = normalizeAvailable(raw, plugins.value)
  } catch (error) {
    availableError.value = describeError(error)
  } finally {
    availableLoading.value = false
  }
}

async function refreshAll(): Promise<void> {
  if (refreshBusy.value) return
  refreshBusy.value = true
  try {
    await Promise.all([refreshPlugins(), loadPayload(), loadAvailable()])
  } finally {
    refreshBusy.value = false
  }
}

onMounted(() => {
  void loadPayload()
  void loadAvailable()
})

/* ------------------------------------------------------------ 状态/权限展示 */

const STATUS_META: Record<string, { label: string; tone: PillTone }> = {
  active: { label: '运行中', tone: 'normal' },
  inactive: { label: '未激活', tone: 'off' },
  activating: { label: '激活中', tone: 'warn' },
  error: { label: '错误', tone: 'fault' },
  pending_consent: { label: '待确认', tone: 'warn' },
  disabled: { label: '已禁用', tone: 'off' },
  incompatible: { label: '不兼容', tone: 'fault' },
  blocked_missing_dep: { label: '缺少依赖', tone: 'warn' },
  blocked_duplicate: { label: '重复阻断', tone: 'warn' },
  safe_mode_skipped: { label: '安全模式跳过', tone: 'warn' },
}

function statusMeta(status: string): { label: string; tone: PillTone } {
  return STATUS_META[status] ?? { label: status || '未知', tone: 'plain' }
}

function permissionLabels(plugin: PluginInfo): string[] {
  const labels = plugin.permission_labels ?? {}
  return (Array.isArray(plugin.permissions) ? plugin.permissions : []).map(
    (id) => labels[id] || id,
  )
}

function consentPermissions(plugin: PluginInfo): Array<{ id: string; label: string }> {
  const fromConsent = plugin.consent?.permissions
  if (Array.isArray(fromConsent) && fromConsent.length) {
    return fromConsent.map((item) => ({
      id: asString(item.id),
      label: asString(item.label) || asString(item.id),
    }))
  }
  const labels = plugin.permission_labels ?? {}
  return (Array.isArray(plugin.permissions) ? plugin.permissions : []).map((id) => ({
    id,
    label: labels[id] || id,
  }))
}

function consentDigest(plugin: PluginInfo): string {
  return plugin.consent?.digest || plugin.consent_digest || ''
}

function canEnable(plugin: PluginInfo): boolean {
  return plugin.enabled === false || plugin.status === 'disabled'
}

function canDisable(plugin: PluginInfo): boolean {
  return !canEnable(plugin)
}

function canReload(plugin: PluginInfo): boolean {
  return !canEnable(plugin)
}

function canEnsureActive(plugin: PluginInfo): boolean {
  return plugin.status === 'inactive'
}

function busyOf(id: string): string {
  return actionBusy[id] ?? ''
}

function isBusy(id: string): boolean {
  return Boolean(actionBusy[id])
}

function toastPluginError(error: unknown): void {
  if (error instanceof ApiError && error.code === 6034) {
    // 6034 是「有活跃租约或被其他已启用插件依赖」：后端原话给出占用原因，再补一句怎么解除。
    const reason = error.message || '插件仍被占用'
    ElMessage.error(`操作失败：${reason}（6034）；请先停用依赖它的插件或停止引用它的服务`)
    return
  }
  ElMessage.error(describeError(error))
}

/* ------------------------------------------------------------ 生命周期动作 */

async function runPluginAction(
  plugin: PluginInfo,
  action: 'enable' | 'disable' | 'reload' | 'ensure-active',
  doneText: string,
): Promise<void> {
  if (isBusy(plugin.id)) return
  actionBusy[plugin.id] = action
  try {
    await request(`/api/plugins/${encodeURIComponent(plugin.id)}/${action}`, { method: 'POST' })
    ElMessage.success(doneText)
    await refreshAfterMutation()
  } catch (error) {
    toastPluginError(error)
  } finally {
    delete actionBusy[plugin.id]
  }
}

function enablePlugin(plugin: PluginInfo): Promise<void> {
  return runPluginAction(plugin, 'enable', `已启用 ${plugin.name || plugin.id}`)
}

function disablePlugin(plugin: PluginInfo): Promise<void> {
  return runPluginAction(plugin, 'disable', `已禁用 ${plugin.name || plugin.id}`)
}

function reloadPlugin(plugin: PluginInfo): Promise<void> {
  return runPluginAction(plugin, 'reload', `已重载 ${plugin.name || plugin.id}`)
}

function ensurePluginActive(plugin: PluginInfo): Promise<void> {
  return runPluginAction(plugin, 'ensure-active', `已激活 ${plugin.name || plugin.id}`)
}

async function confirmConsent(plugin: PluginInfo): Promise<void> {
  if (isBusy(plugin.id)) return
  const digest = consentDigest(plugin)
  if (!digest) {
    ElMessage.warning('该插件缺少权限摘要，无法确认')
    return
  }
  actionBusy[plugin.id] = 'consent'
  try {
    await request(`/api/plugins/${encodeURIComponent(plugin.id)}/consent`, {
      method: 'POST',
      body: { digest, confirm: true },
    })
    ElMessage.success(`已确认并启用 ${plugin.name || plugin.id}`)
    await refreshAfterMutation()
  } catch (error) {
    toastPluginError(error)
  } finally {
    delete actionBusy[plugin.id]
  }
}

async function togglePin(plugin: PluginInfo): Promise<void> {
  if (isBusy(plugin.id)) return
  const nextPinned = !plugin.pinned
  actionBusy[plugin.id] = 'pin'
  try {
    const saved = await request<unknown>(`/api/plugins/${encodeURIComponent(plugin.id)}`, {
      method: 'PATCH',
      body: { pinned: nextPinned },
    })
    ElMessage.success(
      nextPinned ? `已固定 ${plugin.name || plugin.id}` : `已取消固定 ${plugin.name || plugin.id}`,
    )
    if (isPluginsPayload(saved)) {
      applyPayload(normalizePayload(saved))
      await refreshPlugins()
    } else {
      await refreshAfterMutation()
    }
  } catch (error) {
    toastPluginError(error)
  } finally {
    delete actionBusy[plugin.id]
  }
}

async function uninstallPlugin(plugin: PluginInfo): Promise<void> {
  if (isBusy(plugin.id)) return
  const name = plugin.name || plugin.id

  try {
    await ElMessageBox.confirm(
      `确定要卸载插件「${name}」(${plugin.id}) 吗？卸载后它的导航、路由与槽位贡献会立即移除，之后可重新安装。`,
      '卸载插件',
      { type: 'warning', confirmButtonText: '继续卸载', cancelButtonText: '取消' },
    )
  } catch {
    return
  }

  let purgeData = false
  try {
    await ElMessageBox.confirm(
      `是否同时清理插件「${name}」的私有数据？选「同时清理数据」会删除该插件的设置与私有数据；选「保留数据」只卸载程序，配置保留。`,
      '是否清理私有数据',
      { type: 'warning', confirmButtonText: '同时清理数据', cancelButtonText: '保留数据' },
    )
    purgeData = true
  } catch {
    // 第二个确认取消 = 保留数据，继续卸载；只有第一个确认取消才中止。
    purgeData = false
  }

  actionBusy[plugin.id] = 'uninstall'
  try {
    await request(
      `/api/plugins/${encodeURIComponent(plugin.id)}?confirm=true&purge_data=${purgeData ? 'true' : 'false'}`,
      { method: 'DELETE' },
    )
    ElMessage.success(purgeData ? `已卸载 ${name} 并清理私有数据` : `已卸载 ${name}（私有数据已保留）`)
    await refreshAfterMutation()
    // 卸载后官方本地包可能重新变成「未安装」，同步刷新可安装列表。
    await loadAvailable()
  } catch (error) {
    toastPluginError(error)
  } finally {
    delete actionBusy[plugin.id]
  }
}

/* ------------------------------------------------------------ 提供方与路由主用 */

const patchTargetId = computed(
  () => activePlugins.value[0]?.id || plugins.value[0]?.id || 'shell',
)

function providerOptions(service: string): Array<{ id: string; label: string }> {
  const list = activePlugins.value.map((plugin) => ({
    id: plugin.id,
    label: `${plugin.name || plugin.id} (${plugin.id})`,
  }))
  const current = providerDraft[service]
  if (current && !list.some((item) => item.id === current)) {
    list.push({ id: current, label: `${current}（当前配置，非运行态）` })
  }
  return list
}

function routeOptions(row: RouteTargetRow): Array<{ id: string; label: string }> {
  const list = [...row.candidates]
  const current = routeDraft[row.target]
  if (current && !list.some((item) => item.id === current)) {
    list.push({ id: current, label: current })
  }
  return list
}

function composedValues(draft: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = {}
  for (const [key, value] of Object.entries(draft)) {
    if (typeof value === 'string' && value.trim()) out[key] = value
  }
  return out
}

async function patchPreferences(body: Record<string, unknown>): Promise<void> {
  const saved = await request<unknown>(
    `/api/plugins/${encodeURIComponent(patchTargetId.value)}`,
    { method: 'PATCH', body },
  )
  if (isPluginsPayload(saved)) {
    applyPayload(normalizePayload(saved))
    await refreshPlugins()
  } else {
    await refreshAfterMutation()
  }
}

async function savePreferredProviders(): Promise<void> {
  if (providerSaving.value) return
  providerSaving.value = true
  try {
    await patchPreferences({ preferred_providers: composedValues(providerDraft) })
    ElMessage.success('已保存主用提供方选择')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    providerSaving.value = false
  }
}

async function saveRouteOverrides(): Promise<void> {
  if (routeSaving.value) return
  routeSaving.value = true
  try {
    await patchPreferences({ route_overrides: composedValues(routeDraft) })
    // 让常驻插件（如服务搜索源）立即重读首页归属，不必等 5 秒节流。
    emitPluginEvent('route:overrides-changed')
    ElMessage.success('已保存路由主用选择')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    routeSaving.value = false
  }
}

/* ------------------------------------------------------------ 安装：zip / 目录 / 官方包 */

/**
 * 原始字节上传 zip 并统一解包信封。
 *
 * 为什么不用 `uploadForm`：后端 `/api/plugins/install` 对 zip 接收 `application/octet-stream`
 * 原始 body（而不是 multipart FormData）。文件名头：后端实际读取 `X-Filename`
 * （`plugins_api.py::_safe_filename` + `app.py` allow_headers）；同时带上任务约定里的
 * `X-Package-Filename` 以兼容调用方核对。401/403 与 6013 都按未授权处理。
 */
async function uploadPluginZip(file: File): Promise<unknown> {
  const headers: Record<string, string> = { 'Content-Type': 'application/octet-stream' }
  const token = getToken()
  if (token) headers['X-AppHub-Token'] = token
  const encodedName = encodeURIComponent(file.name)
  headers['X-Filename'] = encodedName
  headers['X-Package-Filename'] = encodedName

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), UPLOAD_TIMEOUT_MS)
  let response: Response
  try {
    response = await fetch('/api/plugins/install?enable=true', {
      method: 'POST',
      headers,
      body: file,
      signal: controller.signal,
    })
  } catch {
    if (controller.signal.aborted) throw new TimeoutError()
    apiStatus.backendDown = true
    throw new OfflineError('后端未连接')
  } finally {
    clearTimeout(timer)
  }

  let payloadData: unknown = null
  let parsed = false
  try {
    payloadData = await response.json()
    parsed = true
  } catch {
    parsed = false
  }

  if (response.status === 401 || response.status === 403) {
    // 服务端答了 403：后端本身是通的，不要让上一次断连的横幅继续挂着。
    apiStatus.backendDown = false
    apiStatus.unauthorized = true
    const envelopeMessage =
      parsed && payloadData && typeof payloadData === 'object' && 'message' in payloadData
        ? String((payloadData as { message?: unknown }).message || '')
        : ''
    throw new UnauthorizedError(
      envelopeMessage || `上传被拒绝（HTTP ${response.status}），请检查访问令牌或权限`,
    )
  }

  if (!parsed) {
    apiStatus.backendDown = true
    throw new OfflineError(`响应不是 JSON（HTTP ${response.status}），对面不是 apphub 后端`)
  }
  if (!payloadData || typeof payloadData !== 'object' || !('code' in payloadData)) {
    apiStatus.backendDown = true
    throw new OfflineError(`响应不是统一信封（HTTP ${response.status}）`)
  }

  const envelope = payloadData as Envelope<unknown>
  apiStatus.backendDown = false
  if (envelope.code === CODE_UNAUTHORIZED) {
    apiStatus.unauthorized = true
    throw new UnauthorizedError(envelope.message || '未授权')
  }
  if (envelope.code !== 0) {
    throw new ApiError(envelope.code ?? -1, envelope.message || `HTTP ${response.status}`, response.status)
  }
  apiStatus.unauthorized = false
  return envelope.data
}

function onZipChange(event: Event): void {
  const input = event.target as HTMLInputElement
  zipFile.value = input.files?.[0] ?? null
}

async function onUploadZip(): Promise<void> {
  const file = zipFile.value
  if (!file) {
    ElMessage.warning('请先选择 .zip 插件包')
    return
  }
  if (installingZip.value) return
  if (!file.name.toLowerCase().endsWith('.zip')) {
    ElMessage.warning('只支持 .zip 插件包')
    return
  }
  if (file.size <= 0) {
    ElMessage.warning('插件包不能为空')
    return
  }

  installingZip.value = true
  try {
    await uploadPluginZip(file)
    ElMessage.success(`已安装插件包 ${file.name}`)
    zipFile.value = null
    if (zipInput.value) zipInput.value.value = ''
    await refreshAfterMutation()
    await loadAvailable()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    installingZip.value = false
  }
}

async function installFromDir(): Promise<void> {
  if (installingDir.value) return
  const path = dirPath.value.trim()
  if (!path) {
    ElMessage.warning('请填写插件目录的绝对路径')
    return
  }

  installingDir.value = true
  try {
    const enable = Boolean(dirEnable.value)
    // 后端从 query 的 enable 读取开关，同时把 enable 放进 body 保持与文档一致。
    await request(`/api/plugins/install?enable=${enable ? 'true' : 'false'}`, {
      method: 'POST',
      body: { dir_path: path, enable },
      timeoutMs: UPLOAD_TIMEOUT_MS,
    })
    ElMessage.success('已从本地目录安装插件')
    dirPath.value = ''
    await refreshAfterMutation()
    await loadAvailable()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    installingDir.value = false
  }
}

async function installAvailable(pkg: AvailablePackage): Promise<void> {
  if (installingPackage[pkg.packageId] || pkg.installed) return
  installingPackage[pkg.packageId] = true
  try {
    await request('/api/plugins/install', {
      method: 'POST',
      body: { package_id: pkg.packageId },
      timeoutMs: UPLOAD_TIMEOUT_MS,
    })
    ElMessage.success(`已安装 ${pkg.name || pkg.pluginId || pkg.packageId}`)
    await refreshAfterMutation()
    await loadAvailable()
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    delete installingPackage[pkg.packageId]
  }
}
</script>

<template>
  <div class="stack pm-tab">
    <!-- ------------------------------------------------------ 顶部说明与诊断 -->
    <Card title="插件管理" note="插件与壳同进程运行；启用即信任其代码">
      <template #head>
        <button class="btn pm-refresh" type="button" :disabled="refreshBusy" @click="refreshAll">
          <Icon name="refresh" :size="14" />{{ refreshBusy ? '刷新中…' : '刷新' }}
        </button>
      </template>

      <p class="pm-intro">
        插件 Python 与壳运行在同一个后端进程内，没有沙箱隔离；第三方插件首次启用需核对权限摘要并确认信任。
        请只安装来源可信的插件包。安全模式下不会执行任何插件 Python 代码，导航、槽位与设置 Tab 等贡献不会生效。
      </p>

      <div v-if="safeMode" class="finding bad pm-safe-mode" role="status">
        <Icon name="alert" :size="14" />
        <span>安全模式已开启：插件 Python 未执行，插件贡献不会生效。</span>
      </div>

      <div class="pm-meta">
        <span class="pm-chip">Profile：{{ profileText }}</span>
        <span class="pm-chip" :class="{ 'is-warn': safeMode }">安全模式：{{ safeMode ? '开启' : '关闭' }}</span>
        <span class="pm-chip">插件修订：r{{ revision }}</span>
        <span class="pm-chip">已安装 {{ plugins.length }} · 运行中 {{ runningCount }}</span>
      </div>

      <details class="pm-diagnostics">
        <summary>壳诊断日志（{{ diagnostics.length }} 条）</summary>
        <ul v-if="diagnostics.length">
          <li v-for="(diag, index) in diagnostics" :key="index">
            <code v-if="diag.code !== undefined">{{ diag.code }}</code>
            <span>{{ diag.message || '（无描述）' }}</span>
            <span v-if="diag.plugin_id" class="dim"> · 插件 {{ diag.plugin_id }}</span>
            <span v-if="diag.path" class="dim"> · {{ diag.path }}</span>
          </li>
        </ul>
        <div v-else class="dim">当前没有壳诊断日志。</div>
      </details>
    </Card>

    <!-- ------------------------------------------------------ 插件列表 -->
    <Card title="已安装插件" :note="`共 ${plugins.length} 个`">
      <div v-if="loadError" class="finding bad">
        <Icon name="alert" :size="14" />读取插件列表失败：{{ loadError }}
      </div>
      <div v-if="loading && !payload" class="dim">正在读取插件列表…</div>
      <div v-else-if="!plugins.length" class="dim pm-empty">
        还没有安装任何插件。可以从下面的「安装插件」上传 zip、填写本地目录，或一键安装官方本地包。
      </div>
      <div v-else class="pm-plugin-list">
        <article
          v-for="plugin in plugins"
          :key="plugin.id"
          class="pm-plugin"
          :data-plugin-id="plugin.id"
          :data-plugin-status="plugin.status"
        >
          <header class="pm-plugin-head">
            <div class="pm-plugin-title">
              <span class="pm-plugin-name">{{ plugin.name || plugin.id }}</span>
              <code class="pm-plugin-id mono">{{ plugin.id }}</code>
              <span class="pm-plugin-version mono">v{{ plugin.version || '—' }}</span>
            </div>
            <span class="pm-plugin-status" :data-status="plugin.status">
              <StatusPill
                :tone="statusMeta(plugin.status).tone"
                :text="statusMeta(plugin.status).label"
              />
            </span>
          </header>

          <div class="pm-plugin-meta">
            <span>来源：{{ plugin.origin || '未知' }}</span>
            <span>激活方式：{{ plugin.activation === 'on-demand' ? '按需激活' : '随壳启动' }}</span>
            <span v-if="plugin.pinned" class="pm-badge">已固定</span>
            <span v-if="plugin.enabled === false" class="pm-badge">已禁用</span>
          </div>

          <div v-if="permissionLabels(plugin).length" class="pm-perm-list">
            <span v-for="label in permissionLabels(plugin)" :key="label" class="pm-perm">{{ label }}</span>
          </div>

          <div v-if="plugin.error" class="pm-error" role="alert">
            <div class="pm-error-msg">{{ plugin.error.message || '插件运行出错' }}</div>
            <div class="pm-error-meta">
              <span>code {{ plugin.error.code }}</span>
              <span v-if="plugin.error.phase">阶段 {{ plugin.error.phase }}</span>
              <span v-if="plugin.error.locked">已锁定：不会自动重试，请重载后重试</span>
            </div>
          </div>

          <div v-if="plugin.consent || plugin.status === 'pending_consent'" class="pm-consent">
            <div class="pm-consent-title">需要确认信任</div>
            <div class="pm-consent-meta">
              <span>摘要 <code>{{ consentDigest(plugin).slice(0, 12) || '—' }}</code></span>
              <span>文件数 {{ plugin.consent?.file_count ?? '—' }}</span>
              <span>含 Python：{{ plugin.consent?.has_python ? '是' : '否' }}</span>
              <span>来源：{{ plugin.consent?.source || plugin.origin || '未知' }}</span>
              <span v-if="plugin.consent?.unverified" class="pm-consent-warn">未经官方校验</span>
            </div>
            <div class="pm-consent-risks">
              <span class="dim">权限摘要：</span>
              <span v-for="perm in consentPermissions(plugin)" :key="perm.id" class="pm-perm">
                {{ perm.label || perm.id }}
              </span>
            </div>
            <div class="pm-actions">
              <button
                class="btn btn-primary pm-consent-confirm"
                type="button"
                :disabled="isBusy(plugin.id) || !consentDigest(plugin)"
                @click="confirmConsent(plugin)"
              >
                {{ busyOf(plugin.id) === 'consent' ? '确认中…' : '确认并启用' }}
              </button>
            </div>
          </div>

          <details v-if="(plugin.diagnostics ?? []).length" class="pm-plugin-diags">
            <summary>插件诊断（{{ (plugin.diagnostics ?? []).length }} 条）</summary>
            <ul>
              <li v-for="(diag, index) in plugin.diagnostics ?? []" :key="index">
                <code v-if="diag.code !== undefined">{{ diag.code }}</code>
                <span>{{ diag.message || '（无描述）' }}</span>
                <span v-if="diag.path" class="dim"> · {{ diag.path }}</span>
              </li>
            </ul>
          </details>

          <div class="pm-actions">
            <button
              v-if="canEnable(plugin)"
              class="btn btn-primary pm-enable"
              type="button"
              :disabled="isBusy(plugin.id)"
              @click="enablePlugin(plugin)"
            >
              {{ busyOf(plugin.id) === 'enable' ? '启用中…' : '启用' }}
            </button>
            <button
              v-if="canDisable(plugin)"
              class="btn pm-disable"
              type="button"
              :disabled="isBusy(plugin.id)"
              @click="disablePlugin(plugin)"
            >
              {{ busyOf(plugin.id) === 'disable' ? '禁用中…' : '禁用' }}
            </button>
            <button
              v-if="canReload(plugin)"
              class="btn pm-reload"
              type="button"
              :disabled="isBusy(plugin.id)"
              @click="reloadPlugin(plugin)"
            >
              {{ busyOf(plugin.id) === 'reload' ? '重载中…' : '重载' }}
            </button>
            <button
              v-if="canEnsureActive(plugin)"
              class="btn btn-primary pm-ensure-active"
              type="button"
              :disabled="isBusy(plugin.id)"
              @click="ensurePluginActive(plugin)"
            >
              {{ busyOf(plugin.id) === 'ensure-active' ? '激活中…' : '立即激活' }}
            </button>
            <button
              class="btn pm-pin"
              type="button"
              :disabled="isBusy(plugin.id)"
              @click="togglePin(plugin)"
            >
              {{ busyOf(plugin.id) === 'pin' ? '处理中…' : plugin.pinned ? '取消固定' : '固定' }}
            </button>
            <button
              class="btn btn-danger pm-uninstall"
              type="button"
              :disabled="isBusy(plugin.id)"
              @click="uninstallPlugin(plugin)"
            >
              {{ busyOf(plugin.id) === 'uninstall' ? '卸载中…' : '卸载' }}
            </button>
            <span v-if="busyOf(plugin.id)" class="dim pm-busy">正在处理…</span>
          </div>
        </article>
      </div>
    </Card>

    <!-- ------------------------------------------------------ 提供方与路由主用 -->
    <Card title="提供方与路由主用" note="保存后立即重算服务解析与路由挂载">
      <h3 class="pm-subtitle">主用提供方（preferred_providers）</h3>
      <p class="pm-hint">
        为命名服务指定优先使用的插件；选择「默认」按优先级与插件 id 自动决定。
        候选来自当前运行中的插件（第三方插件被选用只能靠这里显式选择）。
      </p>
      <div v-for="service in providerServices" :key="service" class="pm-select-row">
        <label class="pm-select-label">
          <span class="mono">{{ service }}</span>
          <select
            v-model="providerDraft[service]"
            class="select pm-provider-select"
            :aria-label="`主用提供方 ${service}`"
          >
            <option value="">默认（自动选择）</option>
            <option v-for="opt in providerOptions(service)" :key="opt.id" :value="opt.id">
              {{ opt.label }}
            </option>
          </select>
        </label>
      </div>
      <div class="pm-actions">
        <button
          class="btn btn-primary pm-save-provider"
          type="button"
          :disabled="providerSaving"
          @click="savePreferredProviders"
        >
          {{ providerSaving ? '保存中…' : '保存提供方选择' }}
        </button>
      </div>

      <h3 class="pm-subtitle">路由主用（route_overrides）</h3>
      <p class="pm-hint">只列出插件声明了 replaces 的替换路由；选择「默认」恢复自动选择。</p>
      <div v-if="!routeTargets.length" class="dim">没有插件声明替换路由（replaces）。</div>
      <div v-for="row in routeTargets" :key="row.target" class="pm-select-row">
        <label class="pm-select-label">
          <span class="mono">{{ row.target }}</span>
          <select
            v-model="routeDraft[row.target]"
            class="select pm-route-select"
            :aria-label="`路由主用 ${row.target}`"
          >
            <option value="">{{ row.defaultLabel }}</option>
            <option v-for="opt in routeOptions(row)" :key="opt.id" :value="opt.id">
              {{ opt.label }}
            </option>
          </select>
        </label>
      </div>
      <div v-if="routeTargets.length" class="pm-actions">
        <button
          class="btn btn-primary pm-save-route"
          type="button"
          :disabled="routeSaving"
          @click="saveRouteOverrides"
        >
          {{ routeSaving ? '保存中…' : '保存路由主用' }}
        </button>
      </div>
    </Card>

    <!-- ------------------------------------------------------ 安装插件 -->
    <Card title="安装插件" note="支持本地 zip、本机目录与官方本地包一键安装">
      <section class="pm-install-section">
        <h3 class="pm-subtitle">上传本地 zip</h3>
        <p class="pm-hint">选择 .zip 插件包后以原始字节上传；安装后自动启用（仍按信任确认与安全模式规则处理）。</p>
        <div class="pm-file-row">
          <input
            ref="zipInput"
            class="input pm-zip-input"
            type="file"
            accept=".zip"
            aria-label="本地插件 zip 文件"
            @change="onZipChange"
          />
          <button
            class="btn btn-primary pm-upload-zip"
            type="button"
            :disabled="installingZip || !zipFile"
            @click="onUploadZip"
          >
            <Icon name="upload" :size="14" />{{ installingZip ? '上传安装中…' : '上传并安装' }}
          </button>
        </div>
        <div v-if="zipFile" class="field-hint">已选择：{{ zipFile.name }}（{{ zipFile.size }} 字节）</div>
      </section>

      <section class="pm-install-section">
        <h3 class="pm-subtitle">从本地目录安装</h3>
        <div class="pm-dir-row">
          <input
            v-model="dirPath"
            class="input pm-dir-input"
            type="text"
            aria-label="插件目录绝对路径"
            placeholder="例如 D:/apphub/packages/apphub-notes@1.0.0"
          />
          <label class="app-inline-check">
            <input v-model="dirEnable" type="checkbox" class="pm-dir-enable" />
            <span>安装后立即启用</span>
          </label>
          <button
            class="btn btn-primary pm-install-dir"
            type="button"
            :disabled="installingDir"
            @click="installFromDir"
          >
            {{ installingDir ? '安装中…' : '从目录安装' }}
          </button>
        </div>
      </section>

      <section class="pm-install-section">
        <div class="pm-available-head">
          <h3 class="pm-subtitle">官方本地包一键安装</h3>
          <button
            class="btn pm-refresh-available"
            type="button"
            :disabled="availableLoading"
            @click="loadAvailable"
          >
            <Icon name="refresh" :size="14" />{{ availableLoading ? '读取中…' : '刷新可用包' }}
          </button>
        </div>
        <div v-if="availableError" class="finding bad">
          <Icon name="alert" :size="14" />读取可安装插件包失败：{{ availableError }}
        </div>
        <div v-else-if="availableLoading && !availablePackages.length" class="dim">
          正在读取可安装的官方插件包…
        </div>
        <div v-else-if="!availablePackages.length" class="dim">
          packages/ 目录下没有可一键安装的官方插件包。
        </div>
        <div v-else class="pm-available-list">
          <article
            v-for="pkg in availablePackages"
            :key="pkg.packageId"
            class="pm-available-card"
            :data-package-id="pkg.packageId"
          >
            <div class="pm-available-info">
              <div class="pm-plugin-title">
                <span class="pm-plugin-name">{{ pkg.name }}</span>
                <span class="pm-plugin-version mono">v{{ pkg.version || '—' }}</span>
              </div>
              <div class="pm-plugin-id mono">{{ pkg.pluginId || pkg.packageId }}</div>
              <p v-if="pkg.description" class="pm-hint">{{ pkg.description }}</p>
            </div>
            <div class="pm-available-action">
              <StatusPill v-if="pkg.installed" tone="normal" text="已安装" />
              <button
                class="btn btn-primary pm-install-package"
                type="button"
                :disabled="Boolean(installingPackage[pkg.packageId]) || pkg.installed"
                @click="installAvailable(pkg)"
              >
                {{
                  installingPackage[pkg.packageId]
                    ? '安装中…'
                    : pkg.installed
                      ? '已安装'
                      : '一键安装'
                }}
              </button>
            </div>
          </article>
        </div>
      </section>
    </Card>
  </div>
</template>
