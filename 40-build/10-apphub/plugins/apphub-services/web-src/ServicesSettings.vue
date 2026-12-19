<script setup lang="ts">
import { inject, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  ApiError,
  Card,
  Icon,
  PLUGIN_CTX_KEY,
  PageHead,
  describeError,
  request,
  type PluginCtx,
} from '@apphub/sdk'
import { POLL_MAX_S, POLL_MIN_S, applyUiPollFromSettings } from './store/console'

/**
 * 「服务和进程」设置 Tab（§6.2 里 Task 标 P3 的服务设置行）。
 *
 * 全部走插件纯偏好端点 `/api/plugins/apphub-services/settings`：
 * - `port_labels` / `process_labels`：整份覆盖；`null` = 回到后端内置默认（前端不抄默认表）；
 * - `tick_interval_s` / `log_keep_days`：后端巡检周期与日志保留天数；
 * - `ui_poll_s`：本浏览器服务列表轮询周期（区别于后端巡检周期）。
 * 「路径与自检」只读展示 `GET /api/config`，不写设置值。
 */

const PLUGIN_ID = 'apphub-services'
const TICK_MIN = 1
const TICK_MAX = 60
const LOG_KEEP_MAX = 365
const PORT_NAME_MAX = 40
const PROCESS_NAME_MAX = 40
const PROCESS_MATCH_MAX = 120
const MAX_PORT_LABELS = 200
const MAX_PROCESS_LABELS = 300

interface LabelRow {
  match: string
  name: string
}

interface SettingsSnapshot {
  values?: Record<string, unknown>
  fingerprint?: string
  revision?: number
  [key: string]: unknown
}

interface BaselineState {
  tick: number | null
  logKeepDays: number
  uiPollS: number
  /** null = 使用内置默认（未自定义）。 */
  portRows: LabelRow[] | null
  processRows: LabelRow[] | null
}

interface ConfigInfo {
  repo_root: string
  tick_interval_s: number
  warnings: string[]
}

const pluginCtx = inject(PLUGIN_CTX_KEY, null) as PluginCtx | null

/** 有插件上下文时走 ctx.settings（会触发壳刷新）；测试/独立挂载兜底走 request。 */
async function fetchSnapshot(): Promise<SettingsSnapshot> {
  if (pluginCtx) return (await pluginCtx.settings.get()) as SettingsSnapshot
  return request<SettingsSnapshot>(`/api/plugins/${PLUGIN_ID}/settings`)
}

async function persist(patch: Record<string, unknown>, fingerprint?: string): Promise<SettingsSnapshot> {
  if (pluginCtx) return (await pluginCtx.settings.save(patch, fingerprint)) as SettingsSnapshot
  return request<SettingsSnapshot>(`/api/plugins/${PLUGIN_ID}/settings`, {
    method: 'PUT',
    body: { patch, fingerprint },
  })
}

const loading = ref(false)
const saving = ref(false)
const restoringPortLabels = ref(false)
const restoringProcessLabels = ref(false)
const fingerprint = ref<string | undefined>(undefined)
const error = ref('')

const form = reactive<{ tick_interval_s: number | ''; log_keep_days: number; ui_poll_s: number }>({
  tick_interval_s: '',
  log_keep_days: 0,
  ui_poll_s: 2,
})

const portLabels = ref<LabelRow[]>([])
const processLabels = ref<LabelRow[]>([])
const portLabelsDefault = ref(true)
const processLabelsDefault = ref(true)
const baseline = ref<BaselineState | null>(null)

const configInfo = ref<ConfigInfo | null>(null)
const configError = ref('')

/* ------------------------------------------------------------ 数值/标签规整 */

function toNumberOrNull(raw: unknown): number | null {
  if (raw === null || raw === undefined || raw === '') return null
  const numeric = Number(raw)
  return Number.isFinite(numeric) ? numeric : null
}

function clampInt(value: number, fallback: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return fallback
  return Math.min(max, Math.max(min, Math.round(value)))
}

function cloneRows(rows: LabelRow[]): LabelRow[] {
  return rows.map((row) => ({ ...row }))
}

function readLabelRows(raw: unknown): { rows: LabelRow[]; isDefault: boolean } {
  if (!Array.isArray(raw)) return { rows: [], isDefault: true }
  const rows: LabelRow[] = []
  for (const item of raw) {
    if (item && typeof item === 'object') {
      const obj = item as Record<string, unknown>
      rows.push({ match: String(obj.match ?? ''), name: String(obj.name ?? '') })
    }
  }
  return { rows, isDefault: false }
}

function applySnapshot(snapshot: SettingsSnapshot | null | undefined): void {
  const values = snapshot?.values && typeof snapshot.values === 'object' ? snapshot.values : {}
  fingerprint.value = typeof snapshot?.fingerprint === 'string' ? snapshot.fingerprint : undefined

  const tick = toNumberOrNull(values.tick_interval_s)
  form.tick_interval_s = tick === null ? '' : tick
  const logKeep = Number(values.log_keep_days ?? 0)
  form.log_keep_days = Number.isFinite(logKeep) ? logKeep : 0
  const uiPoll = Number(values.ui_poll_s ?? 2)
  form.ui_poll_s = Number.isFinite(uiPoll) ? uiPoll : 2

  const ports = readLabelRows(values.port_labels)
  portLabelsDefault.value = ports.isDefault
  portLabels.value = cloneRows(ports.rows)

  const processes = readLabelRows(values.process_labels)
  processLabelsDefault.value = processes.isDefault
  processLabels.value = cloneRows(processes.rows)

  baseline.value = {
    tick,
    logKeepDays: form.log_keep_days,
    uiPollS: form.ui_poll_s,
    portRows: ports.isDefault ? null : cloneRows(ports.rows),
    processRows: processes.isDefault ? null : cloneRows(processes.rows),
  }
}

/* ------------------------------------------------------------ 读取与刷新 */

async function loadConfig(): Promise<void> {
  try {
    const data = await request<ConfigInfo>('/api/config')
    configInfo.value = {
      repo_root: String(data?.repo_root ?? ''),
      tick_interval_s: Number(data?.tick_interval_s ?? 0),
      warnings: Array.isArray(data?.warnings) ? data.warnings.map((item) => String(item)) : [],
    }
    configError.value = ''
  } catch (err) {
    configError.value = describeError(err)
    configInfo.value = null
  }
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const snapshot = await fetchSnapshot()
    applySnapshot(snapshot)
  } catch (err) {
    error.value = describeError(err)
  } finally {
    loading.value = false
  }
  await loadConfig()
}

onMounted(() => {
  void load()
})

/* ------------------------------------------------------------ 标签行编辑 */

function addPortLabel(): void {
  portLabelsDefault.value = false
  portLabels.value = [...portLabels.value, { match: '', name: '' }]
}

function removePortLabel(index: number): void {
  portLabels.value = portLabels.value.filter((_, current) => current !== index)
}

function addProcessLabel(): void {
  processLabelsDefault.value = false
  processLabels.value = [...processLabels.value, { match: '', name: '' }]
}

function removeProcessLabel(index: number): void {
  processLabels.value = processLabels.value.filter((_, current) => current !== index)
}

function validPortMatch(text: string): boolean {
  const value = text.trim()
  if (!value) return false
  const parts = value.split('-')
  if (parts.length > 2) return false
  const lowText = parts[0].trim()
  const highText = parts.length === 2 ? parts[1].trim() : ''
  if (!/^\d+$/.test(lowText)) return false
  if (parts.length === 2 && !/^\d+$/.test(highText)) return false
  const low = Number(lowText)
  const high = parts.length === 2 ? Number(highText) : low
  return low >= 1 && low <= 65535 && high >= 1 && high <= 65535 && low <= high
}

function cleanPortRows(rows: LabelRow[]): { value?: Array<Record<string, string>>; error?: string } {
  const cleaned = rows
    .map((row) => ({ match: row.match.trim(), name: row.name.trim() }))
    .filter((row) => row.match || row.name)
  if (cleaned.length > MAX_PORT_LABELS) {
    return { error: `端口来源标签最多 ${MAX_PORT_LABELS} 条（当前 ${cleaned.length} 条）` }
  }
  for (let index = 0; index < cleaned.length; index += 1) {
    const row = cleaned[index]
    if (!validPortMatch(row.match)) {
      return {
        error: `第 ${index + 1} 条的端口写法不对：${row.match || '（空）'}（要 1~65535 的端口，或 8000-8100 这样的闭区间）`,
      }
    }
    if (!row.name) return { error: `第 ${index + 1} 条（${row.match}）没有填名称` }
    if (row.name.length > PORT_NAME_MAX) {
      return { error: `第 ${index + 1} 条的名称太长（${row.name.length} 字，上限 ${PORT_NAME_MAX} 字）` }
    }
  }
  return { value: cleaned }
}

function cleanProcessRows(rows: LabelRow[]): { value?: Array<Record<string, string>>; error?: string } {
  const cleaned = rows
    .map((row) => ({ match: row.match.trim(), name: row.name.trim() }))
    .filter((row) => row.match || row.name)
  if (cleaned.length > MAX_PROCESS_LABELS) {
    return { error: `进程名标签最多 ${MAX_PROCESS_LABELS} 条（当前 ${cleaned.length} 条）` }
  }
  for (let index = 0; index < cleaned.length; index += 1) {
    const row = cleaned[index]
    if (!row.match) return { error: `第 ${index + 1} 条：进程名不能为空` }
    if (row.match.length > PROCESS_MATCH_MAX) {
      return { error: `第 ${index + 1} 条：进程名太长（上限 ${PROCESS_MATCH_MAX} 字符）` }
    }
    if (!row.name) return { error: `第 ${index + 1} 条：显示名不能为空` }
    if (row.name.length > PROCESS_NAME_MAX) {
      return { error: `第 ${index + 1} 条：显示名太长（上限 ${PROCESS_NAME_MAX} 字符）` }
    }
  }
  return { value: cleaned }
}

/* ------------------------------------------------------------ 保存与恢复默认 */

function buildPatch(base: BaselineState): Record<string, unknown> | string {
  const patch: Record<string, unknown> = {}

  const tickRaw = form.tick_interval_s
  const tick = tickRaw === '' ? null : Number(tickRaw)
  if (tick !== null && (!Number.isFinite(tick) || tick < TICK_MIN || tick > TICK_MAX)) {
    return `后端巡检周期必须在 ${TICK_MIN}~${TICK_MAX} 秒之间（留空表示用清单默认值）`
  }
  if (tick !== base.tick) patch.tick_interval_s = tick

  const keepDays = Number(form.log_keep_days)
  if (!Number.isInteger(keepDays) || keepDays < 0 || keepDays > LOG_KEEP_MAX) {
    return `日志保留天数必须是 0~${LOG_KEEP_MAX} 的整数`
  }
  if (keepDays !== base.logKeepDays) patch.log_keep_days = keepDays

  const uiPoll = Number(form.ui_poll_s)
  if (!Number.isInteger(uiPoll) || uiPoll < POLL_MIN_S || uiPoll > POLL_MAX_S) {
    return `界面刷新周期必须是 ${POLL_MIN_S}~${POLL_MAX_S} 的整数`
  }
  if (uiPoll !== base.uiPollS) patch.ui_poll_s = uiPoll

  const portsDirty =
    !portLabelsDefault.value ||
    JSON.stringify(portLabels.value) !== JSON.stringify(base.portRows ?? [])
  if (portsDirty) {
    const cleaned = cleanPortRows(portLabels.value)
    if (cleaned.error) return cleaned.error
    // 原本就是「内置默认」时，只加了一行空行又被丢掉 → 仍等于没改，不能误发 [] 把默认规则清空。
    const clearedEmptyRowFromDefault = base.portRows === null && (cleaned.value ?? []).length === 0
    if (!clearedEmptyRowFromDefault) patch.port_labels = cleaned.value
  }

  const processesDirty =
    !processLabelsDefault.value ||
    JSON.stringify(processLabels.value) !== JSON.stringify(base.processRows ?? [])
  if (processesDirty) {
    const cleaned = cleanProcessRows(processLabels.value)
    if (cleaned.error) return cleaned.error
    const clearedEmptyRowFromDefault = base.processRows === null && (cleaned.value ?? []).length === 0
    if (!clearedEmptyRowFromDefault) patch.process_labels = cleaned.value
  }
  return patch
}

function errorText(err: unknown): string {
  if (err instanceof ApiError && err.code === 6035) {
    return '设置文件已被外部修改（指纹不符），请先点「刷新」重新载入后再保存'
  }
  return describeError(err)
}

async function save(): Promise<void> {
  const base = baseline.value
  if (!base) return
  const built = buildPatch(base)
  if (typeof built === 'string') {
    ElMessage.warning(built)
    return
  }
  if (Object.keys(built).length === 0) {
    ElMessage.info('没有需要保存的改动')
    return
  }
  saving.value = true
  error.value = ''
  try {
    const next = await persist(built, fingerprint.value)
    applySnapshot(next)
    applyUiPollFromSettings(form.ui_poll_s)
    ElMessage.success('服务和进程设置已保存')
  } catch (err) {
    error.value = errorText(err)
    ElMessage.error(error.value)
  } finally {
    saving.value = false
  }
}

async function onRestorePortLabels(): Promise<void> {
  restoringPortLabels.value = true
  error.value = ''
  try {
    const next = await persist({ port_labels: null }, fingerprint.value)
    applySnapshot(next)
    ElMessage.success('已恢复内置的端口来源标签')
  } catch (err) {
    error.value = errorText(err)
    ElMessage.error(error.value)
  } finally {
    restoringPortLabels.value = false
  }
}

async function onRestoreProcessLabels(): Promise<void> {
  restoringProcessLabels.value = true
  error.value = ''
  try {
    const next = await persist({ process_labels: null }, fingerprint.value)
    applySnapshot(next)
    ElMessage.success('已恢复内置的进程名标签')
  } catch (err) {
    error.value = errorText(err)
    ElMessage.error(error.value)
  } finally {
    restoringProcessLabels.value = false
  }
}

async function copyRepoRoot(): Promise<void> {
  const text = configInfo.value?.repo_root ?? ''
  if (!text) return
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      ElMessage.success('已复制仓库路径')
    } else {
      throw new Error('clipboard unavailable')
    }
  } catch {
    ElMessage.warning('复制失败，请手动选中路径复制')
  }
}
</script>

<template>
  <div class="page">
    <PageHead title="服务和进程" sub="端口/进程标签、巡检与日志、界面刷新；保存后立即生效">
      <template #actions>
        <button class="btn" type="button" :disabled="loading || saving" @click="load">
          <Icon name="refresh" :size="14" />{{ loading ? '读取中…' : '刷新' }}
        </button>
      </template>
    </PageHead>

    <div v-if="error" class="finding bad">
      <Icon name="alert" :size="14" />{{ error }}
    </div>

    <!-- ------------------------------------------------------ 端口来源标签 -->
    <Card
      title="端口来源标签"
      note="给清单外的端口一个人能读的名字；改完立即作用于下一轮端口扫描，不用重启"
    >
      <p class="set-note">
        端口页「来源」列的蓝色档来自这里。匹配可以写单个端口（<span class="mono">3389</span>）
        或闭区间（<span class="mono">8000-8100</span>），<strong>按行序先命中先返回</strong>，
        所以宽范围（如动态端口段 <span class="mono">49152-65535</span>）必须排在特例后面。
      </p>
      <div class="plist" data-list="port">
        <div v-for="(row, index) in portLabels" :key="index" class="plist-row">
          <input
            v-model="row.match"
            class="input mono"
            type="text"
            spellcheck="false"
            placeholder="3389 或 8000-8100"
            :aria-label="`第 ${index + 1} 条的端口或范围`"
          />
          <input
            v-model="row.name"
            class="input"
            type="text"
            placeholder="Windows 远程桌面"
            :aria-label="`第 ${index + 1} 条的名称`"
          />
          <button
            class="btn btn-text plist-del"
            type="button"
            :title="`删除第 ${index + 1} 条`"
            @click="removePortLabel(index)"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>
        <p v-if="!portLabels.length" class="dim plist-empty">
          {{
            portLabelsDefault
              ? '当前使用内置默认规则（未单独列出）。点「添加一行」开始自定义，随时可以恢复内置默认。'
              : '一条都没有：端口页的「来源」列就只会显示受管条目和「清单外」。点下面「恢复内置默认」可以拿回来。'
          }}
        </p>
      </div>
      <div class="plist-actions">
        <button class="btn" type="button" aria-label="添加一条端口来源标签" @click="addPortLabel">
          <Icon name="plus" :size="14" />添加一行
        </button>
        <button
          class="btn"
          type="button"
          aria-label="恢复端口来源标签的默认规则"
          :disabled="saving || restoringPortLabels"
          @click="onRestorePortLabels"
        >
          <Icon name="refresh" :size="14" />{{ restoringPortLabels ? '恢复中…' : '恢复内置默认' }}
        </button>
        <span class="field-hint">
          {{ portLabelsDefault ? '内置默认' : `${portLabels.length} 条` }}
        </span>
      </div>
    </Card>

    <!-- ------------------------------------------------------ 进程名标签 -->
    <Card
      title="进程名标签"
      note="端口号认不出时，按「是谁在跑」再认一层；改完立即生效，不用重启"
    >
      <p class="set-note">
        端口页「来源」列的<strong>琥珀色</strong>档来自这里。端口标签按端口号认，它认不出
        <span class="mono">SunloginClient.exe</span> 为什么要监听 16308 这种号；进程名标签补的就是这一层。
        匹配写<strong>进程文件名</strong>（如 <span class="mono">node.exe</span>），大小写不敏感、<strong>精确匹配</strong>——
        不做通配是有意的：<span class="mono">*clash*</span> 会把两个不相干的程序混成一个名字。
      </p>
      <div class="plist" data-list="process">
        <div v-for="(row, index) in processLabels" :key="index" class="plist-row">
          <input
            v-model="row.match"
            class="input mono"
            type="text"
            spellcheck="false"
            placeholder="node.exe"
            :aria-label="`第 ${index + 1} 条的进程名`"
          />
          <input
            v-model="row.name"
            class="input"
            type="text"
            placeholder="Node.js 运行时"
            :aria-label="`第 ${index + 1} 条的名称`"
          />
          <button
            class="btn btn-text plist-del"
            type="button"
            :title="`删除第 ${index + 1} 条`"
            @click="removeProcessLabel(index)"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>
        <p v-if="!processLabels.length" class="dim plist-empty">
          {{
            processLabelsDefault
              ? '当前使用内置默认规则（未单独列出）。点「添加一行」开始自定义，随时可以恢复内置默认。'
              : '一条都没有：端口页的「来源」列就只剩受管条目、端口规则和「清单外」。点下面「恢复内置默认」可以拿回来。'
          }}
        </p>
      </div>
      <div class="plist-actions">
        <button class="btn" type="button" aria-label="添加一条进程名标签" @click="addProcessLabel">
          <Icon name="plus" :size="14" />添加一行
        </button>
        <button
          class="btn"
          type="button"
          aria-label="恢复进程名标签的默认规则"
          :disabled="saving || restoringProcessLabels"
          @click="onRestoreProcessLabels"
        >
          <Icon name="refresh" :size="14" />{{ restoringProcessLabels ? '恢复中…' : '恢复内置默认' }}
        </button>
        <span class="field-hint">
          {{ processLabelsDefault ? '内置默认' : `${processLabels.length} 条` }}
        </span>
      </div>
    </Card>

    <!-- ------------------------------------------------------ 巡检与日志 -->
    <Card title="巡检与日志" note="巡检周期与日志保留由后端执行；界面刷新只影响这台浏览器">
      <div class="form-row">
        <label class="field">
          <span class="field-label">后端巡检周期（秒）</span>
          <input
            v-model.number="form.tick_interval_s"
            class="input"
            type="number"
            :min="TICK_MIN"
            :max="TICK_MAX"
            step="1"
            aria-label="后端巡检周期"
            placeholder="留空 = 用清单默认值"
          />
          <span class="field-hint">
            {{ TICK_MIN }}~{{ TICK_MAX }} 秒，留空表示用清单里的默认值；这是看门狗判活的周期，改完重启服务插件后生效
          </span>
        </label>
        <label class="field">
          <span class="field-label">日志保留天数</span>
          <input
            v-model.number="form.log_keep_days"
            class="input"
            type="number"
            min="0"
            :max="LOG_KEEP_MAX"
            step="1"
            aria-label="日志保留天数"
          />
          <span class="field-hint">按天分文件，控制台启动时清理超过该天数的旧日志；0 = 保留全部</span>
        </label>
        <label class="field">
          <span class="field-label">界面刷新周期（秒）</span>
          <input
            v-model.number="form.ui_poll_s"
            class="input"
            type="number"
            :min="POLL_MIN_S"
            :max="POLL_MAX_S"
            step="1"
            aria-label="界面刷新周期"
          />
          <span class="field-hint">
            {{ POLL_MIN_S }}~{{ POLL_MAX_S }} 秒，默认 2 秒；<strong>仅本浏览器、作用于服务列表轮询，区别于后端巡检周期</strong>，保存后下一轮即按新值
          </span>
        </label>
      </div>
    </Card>

    <div class="set-actions">
      <button class="btn btn-primary" type="button" :disabled="saving || loading" @click="save">
        <Icon name="check" :size="14" />{{ saving ? '保存中…' : '保存' }}
      </button>
      <button class="btn" type="button" :disabled="saving || loading" @click="load">
        <Icon name="refresh" :size="14" />{{ loading ? '读取中…' : '刷新' }}
      </button>
      <span class="field-hint">保存只提交改动过的字段；界面刷新周期已随插件设置保存</span>
    </div>

    <!-- ------------------------------------------------------ 路径与自检 -->
    <Card title="路径与自检" note="只读展示：清单根目录与最近一次加载的后端巡检周期">
      <div v-if="configError" class="finding bad">
        <Icon name="alert" :size="14" />读取配置失败：{{ configError }}
      </div>
      <template v-else-if="configInfo">
        <div class="config-row">
          <span class="field-label">仓库根目录</span>
          <span class="mono config-value" :title="configInfo.repo_root">{{ configInfo.repo_root || '—' }}</span>
          <button class="btn" type="button" aria-label="复制仓库路径" :disabled="!configInfo.repo_root" @click="copyRepoRoot">
            <Icon name="check" :size="14" />复制
          </button>
        </div>
        <div class="config-row">
          <span class="field-label">后端巡检周期</span>
          <span class="mono config-value">{{ configInfo.tick_interval_s }} 秒</span>
        </div>
        <div v-if="configInfo.warnings.length" class="config-warnings">
          <span class="field-label">清单告警（{{ configInfo.warnings.length }}）</span>
          <ul>
            <li v-for="(item, index) in configInfo.warnings" :key="`warn-${index}`">{{ item }}</li>
          </ul>
        </div>
        <p v-else class="dim config-ok">清单加载无告警。</p>
      </template>
      <p v-else class="dim">正在读取配置…</p>
    </Card>
  </div>
</template>

<style scoped>
.set-note {
  margin: 8px 0 0;
  font-size: 11px;
  color: var(--faint);
}

.set-actions {
  display: flex;
  gap: 12px;
  align-items: center;
  padding: 2px 2px 8px;
}

/* 端口/进程标签：一行一条规则，匹配列定宽、名称列吃掉剩余宽度。
   不做内层限高滚动（避免底行被截半 + 页面双滚动条），随页面单层滚动。 */
.plist {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
}

.plist-row {
  display: grid;
  grid-template-columns: 150px minmax(0, 1fr) 30px;
  gap: 8px;
  align-items: center;
}

.plist-row .input {
  height: var(--control-h);
  font-size: 12.5px;
}

.plist-del {
  padding: 0 6px;
}

.plist-empty {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.6;
}

.plist-actions {
  display: flex;
  gap: 10px;
  align-items: center;
  margin-top: 12px;
}

.config-row {
  display: grid;
  grid-template-columns: 120px minmax(0, 1fr) auto;
  gap: 10px;
  align-items: center;
  padding: 6px 0;
  border-bottom: 1px solid var(--rule);
}

.config-row:last-of-type {
  border-bottom: none;
}

.config-value {
  min-width: 0;
  overflow-wrap: anywhere;
}

.config-warnings {
  margin-top: 10px;
  font-size: 12px;
}

.config-warnings ul {
  margin: 6px 0 0;
  padding-left: 18px;
  line-height: 1.6;
}

.config-ok {
  margin: 10px 0 0;
  font-size: 12px;
}
</style>
