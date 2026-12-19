<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch, type Ref } from 'vue'
import {
  Icon,
  PageHead,
  StatusPill,
  formatClock,
  formatRelative,
  usePluginCtx,
} from '@apphub/sdk'
import {
  clearEvents,
  eventErrorMessage,
  getEventSettings,
  listEvents,
  type EventQuery,
  type ServiceEvent,
} from './api'

/**
 * 事件屏：只呈现事件日志插件提供的事件流。
 *
 * 与老 Events.vue 的差异：
 * - 不依赖 `@/store/console` 与 `@/api/services`（插件不能碰壳业务 store）；
 * - 筛选项的候选值从已拉到的事件里去重积累，不依赖服务清单；
 * - 默认不轮询（事件只服务排障现场），只有插件设置 auto_refresh=true 时才定时刷新。
 */

type Tone = 'normal' | 'warn' | 'fault' | 'off' | 'plain' | 'tag' | 'proc'

/** 与壳 `web/src/lib/status.ts` 的 EVENT_LABEL/EVENT_TONE 保持一致（只拷贝纯映射，不引业务模块）。 */
const EVENT_LABEL: Record<string, string> = {
  start: '启动',
  stop: '停止',
  ready: '就绪',
  exit: '退出',
  watchdog: '值守',
  error: '错误',
}
const EVENT_TONE: Record<string, Tone> = {
  start: 'plain',
  stop: 'off',
  ready: 'normal',
  exit: 'off',
  watchdog: 'warn',
  error: 'fault',
}

function eventLabel(kind: string): string {
  return EVENT_LABEL[kind] ?? kind
}

function eventTone(kind: string): Tone {
  return EVENT_TONE[kind] ?? 'plain'
}

const EVENT_LIMIT = 80
const ctx = usePluginCtx()

const filters = reactive({
  service_id: '',
  source: '',
  kind: '',
  level: '',
  q: '',
})
const rows = ref<ServiceEvent[]>([])
const busy = ref(false)
const clearing = ref(false)
const error = ref('')

// 候选值从已看到的事件去重积累：筛选收窄后仍能切回先前见过的值。
const knownServices = ref<string[]>([])
const knownSources = ref<string[]>([])
const knownKinds = ref<string[]>(Object.keys(EVENT_LABEL))
const knownLevels = ref<string[]>(['info', 'warning', 'error', 'debug'])

function mergeOptions(target: Ref<string[]>, values: Array<string | undefined>) {
  const merged = new Set(target.value)
  for (const value of values) {
    const text = String(value ?? '').trim()
    if (text) merged.add(text)
  }
  target.value = [...merged].sort((a, b) => a.localeCompare(b))
}

function optionsWith(known: string[], current: string): string[] {
  const value = current.trim()
  if (value && !known.includes(value)) return [...known, value]
  return known
}

const serviceOptions = computed(() => optionsWith(knownServices.value, filters.service_id))
const sourceOptions = computed(() => optionsWith(knownSources.value, filters.source))
const kindOptions = computed(() => optionsWith(knownKinds.value, filters.kind))
const levelOptions = computed(() => optionsWith(knownLevels.value, filters.level))

const hasFilter = computed(
  () =>
    Boolean(filters.service_id.trim()) ||
    Boolean(filters.source.trim()) ||
    Boolean(filters.kind.trim()) ||
    Boolean(filters.level.trim()) ||
    Boolean(filters.q.trim()),
)
const emptyText = computed(() =>
  hasFilter.value ? '当前筛选条件下没有事件' : '还没有事件：有事件发生时点「刷新」查看',
)

function currentParams(): EventQuery {
  const params: EventQuery = { limit: EVENT_LIMIT }
  if (filters.service_id.trim()) params.service_id = filters.service_id.trim()
  if (filters.source.trim()) params.source = filters.source.trim()
  if (filters.kind.trim()) params.kind = filters.kind.trim()
  if (filters.level.trim()) params.level = filters.level.trim()
  if (filters.q.trim()) params.q = filters.q.trim()
  return params
}

// 后发先至保护：筛选连续变化时只采用最后一次请求的结果。
let loadSeq = 0

async function reload() {
  const seq = ++loadSeq
  busy.value = true
  error.value = ''
  try {
    const items = await listEvents(currentParams())
    if (seq !== loadSeq) return
    rows.value = items
    mergeOptions(knownServices, items.map((item) => item.service_id))
    mergeOptions(knownSources, items.map((item) => item.source))
    mergeOptions(knownKinds, items.map((item) => item.kind))
    mergeOptions(knownLevels, items.map((item) => item.level))
  } catch (err) {
    if (seq !== loadSeq) return
    error.value = eventErrorMessage(err)
  } finally {
    if (seq === loadSeq) busy.value = false
  }
}

// 下拉筛选立即重读；关键词输入防抖，回车立即查。
watch(
  () => [filters.service_id, filters.source, filters.kind, filters.level],
  () => void reload(),
)

let keywordTimer: number | undefined
function scheduleKeywordReload() {
  if (keywordTimer !== undefined) window.clearTimeout(keywordTimer)
  keywordTimer = window.setTimeout(() => {
    keywordTimer = undefined
    void reload()
  }, 300)
}

function reloadNow() {
  if (keywordTimer !== undefined) {
    window.clearTimeout(keywordTimer)
    keywordTimer = undefined
  }
  void reload()
}

async function onClear() {
  const confirmed = await ctx.ui.confirm({
    title: '清空事件缓冲',
    message: '将清空事件日志插件当前保存的全部事件（不影响壳诊断日志），且不可恢复。确认清空？',
    danger: true,
  })
  if (!confirmed) return
  clearing.value = true
  error.value = ''
  try {
    const cleared = await clearEvents()
    ctx.ui.toast(`已清空 ${cleared} 条事件`, 'success')
    await reload()
  } catch (err) {
    error.value = eventErrorMessage(err)
    ctx.ui.toast(error.value, 'error')
  } finally {
    clearing.value = false
  }
}

// 自动刷新只在设置明确开启时启动；设置只读一次，默认保持旧设计的「不轮询」。
let autoTimer: number | undefined
function stopAutoRefresh() {
  if (autoTimer !== undefined) {
    window.clearInterval(autoTimer)
    autoTimer = undefined
  }
}

async function applyAutoRefreshSettings() {
  try {
    const values = await getEventSettings()
    if (values.auto_refresh === true) {
      const raw = Number(values.refresh_interval_s)
      const seconds = Number.isFinite(raw) ? Math.max(2, Math.min(60, Math.trunc(raw))) : 3
      stopAutoRefresh()
      autoTimer = window.setInterval(() => void reload(), seconds * 1000)
    }
  } catch {
    // 设置读不到就按默认不轮询处理，页面仍可手动刷新
  }
}

onMounted(() => {
  void reload()
  void applyAutoRefreshSettings()
})

onBeforeUnmount(() => {
  if (keywordTimer !== undefined) window.clearTimeout(keywordTimer)
  stopAutoRefresh()
})

function eventSource(item: ServiceEvent): string {
  return item.service_id || item.plugin_id || item.source || '—'
}

const nowSeconds = () => Math.floor(Date.now() / 1000)
</script>

<template>
  <div class="page">
    <PageHead
      title="事件"
      :sub="`最近 ${EVENT_LIMIT} 条事件，倒序；默认不轮询，由「刷新」或筛选触发`"
    >
      <template #actions>
        <button
          class="btn"
          type="button"
          :disabled="busy"
          data-testid="events-refresh"
          @click="reload()"
        >
          <Icon name="refresh" :size="14" />{{ busy ? '刷新中…' : '刷新' }}
        </button>
        <button
          class="btn btn-danger"
          type="button"
          :disabled="clearing"
          data-testid="events-clear"
          @click="onClear"
        >
          <Icon name="x" :size="14" />{{ clearing ? '清空中…' : '清空' }}
        </button>
      </template>
    </PageHead>

    <div class="ev-filters">
      <label class="filter-field">
        <span class="field-label">服务</span>
        <select v-model="filters.service_id" class="select" aria-label="按服务筛选">
          <option value="">全部服务</option>
          <option v-for="id in serviceOptions" :key="id" :value="id">{{ id }}</option>
        </select>
      </label>
      <label class="filter-field">
        <span class="field-label">来源</span>
        <select v-model="filters.source" class="select" aria-label="按来源筛选">
          <option value="">全部来源</option>
          <option v-for="item in sourceOptions" :key="item" :value="item">{{ item }}</option>
        </select>
      </label>
      <label class="filter-field">
        <span class="field-label">类型</span>
        <select v-model="filters.kind" class="select" aria-label="按类型筛选">
          <option value="">全部类型</option>
          <option v-for="item in kindOptions" :key="item" :value="item">
            {{ eventLabel(item) }}（{{ item }}）
          </option>
        </select>
      </label>
      <label class="filter-field">
        <span class="field-label">级别</span>
        <select v-model="filters.level" class="select" aria-label="按级别筛选">
          <option value="">全部级别</option>
          <option v-for="item in levelOptions" :key="item" :value="item">{{ item }}</option>
        </select>
      </label>
      <label class="filter-field ev-q">
        <span class="field-label">关键词</span>
        <input
          v-model="filters.q"
          class="input"
          type="search"
          placeholder="内容 / 来源 / 类型 / 服务 ID"
          title="按内容 / 来源 / 类型 / 服务 ID 关键词筛选，回车立即查询"
          aria-label="按关键词筛选"
          @input="scheduleKeywordReload()"
          @keyup.enter="reloadNow()"
        />
      </label>
    </div>

    <div v-if="error" class="finding bad" data-testid="events-error">
      <Icon name="alert" :size="14" />最近一次读取失败：{{ error }}
    </div>

    <table class="table table-fixed table-bare">
      <colgroup>
        <col style="width: 168px" />
        <col style="width: 190px" />
        <col style="width: 84px" />
        <col />
      </colgroup>
      <thead>
        <tr>
          <th>时间</th>
          <th>来源</th>
          <th>类型</th>
          <th>内容</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(item, i) in rows" :key="item.seq ?? `${item.at}-${i}`">
          <td class="mono">
            {{ formatClock(item.at) }}
            <span class="dim ev-ago">{{ formatRelative(item.at, nowSeconds()) }}</span>
          </td>
          <td
            :title="`service_id=${item.service_id || ''} plugin_id=${item.plugin_id || ''} source=${item.source || ''}`"
          >
            {{ eventSource(item) }}
          </td>
          <td>
            <StatusPill :tone="eventTone(item.kind)" :text="eventLabel(item.kind)" />
          </td>
          <td>{{ item.text }}</td>
        </tr>
        <tr v-if="!rows.length">
          <td colspan="4" class="dim">{{ emptyText }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.ev-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 10px 16px;
  margin-bottom: 12px;
}

.ev-filters .filter-field {
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

.ev-filters .select,
.ev-filters .input {
  width: 180px;
  height: var(--control-h);
}

.ev-filters .ev-q .input {
  width: 280px;
}
</style>
