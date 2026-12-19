<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from 'vue'
import {
  Card,
  Icon,
  PageHead,
  StatusPill,
  describeError,
  formatClock,
  formatRelative,
  type Tone,
} from '@apphub/sdk'
import type { ResourcePartition, ResourceView } from './api/resource'
import { fetchResource } from './api/resource'
import ResourceReportForm from './ResourceReportForm.vue'

/**
 * 资源上报一屏：把本机资源与条目摘要推给外部资源接收端（HTTP 心跳接口）。
 *
 * 三块内容是三种节奏，故意不放在一起刷新：
 * - **开关与身份表单**：抽到 `ResourceReportForm.vue`（设置 Tab 共用同一组件）；
 *   本屏轮询只写事实、不碰子组件里正在编辑的表单——否则用户正敲到一半的地址
 *   会被 5 秒一次的回包盖回去；
 * - **资源快照与上报状态**：后端每轮现采，跟轮询走。
 */

/** 状态 5 秒一轮：上报线程按「周期」推进，比这更快的轮询看到的是同一份数字。 */
const POLL_MS = 5000

const view = ref<ResourceView | null>(null)
const lastError = ref('')
const reportForm = ref<{ refill: (next?: ResourceView | null) => void } | null>(null)

const config = computed(() => view.value?.config ?? null)
const payload = computed(() => view.value?.payload ?? null)
const report = computed(() => view.value?.report ?? null)
const extensions = computed(() => payload.value?.extensions ?? [])

/** 只写服务端事实；子组件只在首次拿到配置时回填表单，后续变化不覆盖编辑中的内容。 */
function applyFacts(next: ResourceView): void {
  view.value = next
}

async function load(): Promise<void> {
  try {
    const next = await fetchResource()
    applyFacts(next)
    // 首次加载时子组件还没挂上（由它的首次配置 watcher 回填）；
    // 之后手动点「刷新」按服务端值回填表单，与原资源屏行为一致。
    reportForm.value?.refill(next)
    lastError.value = ''
  } catch (error) {
    lastError.value = describeError(error)
  }
}

/**
 * 轮询：只换服务端事实，不动表单。
 *
 * 同一个 `GET /api/resource` 也带 config，但表单是用户正在改的东西：
 * 轮询把 `node_id` 打回服务端的值，用户敲到一半的内容会凭空消失。
 */
async function loadStatus(): Promise<void> {
  try {
    const next = await fetchResource()
    lastError.value = ''
    applyFacts(next)
  } catch (error) {
    lastError.value = describeError(error)
  }
}

let timer: ReturnType<typeof setInterval> | undefined

function startPolling(): void {
  stopPolling()
  timer = setInterval(() => void loadStatus(), POLL_MS)
}

function stopPolling(): void {
  if (timer !== undefined) {
    clearInterval(timer)
    timer = undefined
  }
}

let pausedByTab = false

/** 浏览器标签页隐藏时停掉本屏 5s 轮询；回来再补拉一次。
 *  后端 10s 资源上报是服务端心跳，不能跟着浏览器停。 */
function onVisibilityChange(): void {
  if (document.hidden) {
    stopPolling()
    return
  }
  if (!pausedByTab) {
    void loadStatus()
    startPolling()
  }
}

onMounted(async () => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  await load()
  if (!document.hidden) startPolling()
})
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  stopPolling()
})

// KeepAlive 切走本屏时停掉 10s 心跳：组件不卸载，原定时器会继续打接口。
onDeactivated(() => {
  pausedByTab = true
  stopPolling()
})

onActivated(() => {
  if (!pausedByTab) return // 首次挂载已由 onMounted 启动
  pausedByTab = false
  void loadStatus()
  startPolling()
})

/* ------------------------------------------------------------ 展示 */

/**
 * 占用分档：**阈值只在这里出现一次**，模板里不再判。
 * `<70%` 正常、`70~90%` 告警、`>90%` 故障——与状态 pill 同一套语义（告警可继续跑，故障必须停）。
 */
const GAUGE_WARN_PERCENT = 70
const GAUGE_FAULT_PERCENT = 90

type GaugeTone = 'normal' | 'warn' | 'fault'

interface GaugeRow {
  key: string
  label: string
  /** 明细（人读的一句），如「16 核 · 使用率 12.5%」。 */
  detail: string
  /** 画条用的百分比（已裁到 0~100）；`null` = 没采到，条留空槽不画假条。 */
  bar: number | null
  /** 条内文字：没采到时是「—」，不是「0%」。 */
  text: string
  tone: GaugeTone | null
}

const MB_PER_GB = 1024

function clampPercent(value: number): number {
  return Math.min(100, Math.max(0, value))
}

function gaugeTone(percent: number): GaugeTone {
  if (percent > GAUGE_FAULT_PERCENT) return 'fault'
  if (percent >= GAUGE_WARN_PERCENT) return 'warn'
  return 'normal'
}

/** 去掉多余的尾零：`512.0` → `512`、`0.00` → `0`、`31.3` 原样。 */
function numText(value: number, digits = 1): string {
  const text = value.toFixed(digits)
  return text.includes('.') ? text.replace(/\.?0+$/, '') : text
}

/** 累计流量按量级换单位：够 1 GB 就说 GB，否则 MB。 */
function volumeText(mb: number): string {
  return mb >= MB_PER_GB ? `${numText(mb / MB_PER_GB)} GB` : `${numText(mb)} MB`
}

/** 速率单位是 **MB/s**（字节），不是 Mbps（比特）——与后端字段同名但含义写清。 */
function rateText(value: number | null | undefined): string {
  return typeof value === 'number' ? `${numText(value, 2)} MB/s` : '—'
}

function emptyGauge(key: string, label: string): GaugeRow {
  return { key, label, detail: '未采集', bar: null, text: '—', tone: null }
}

const cpuGauge = computed<GaugeRow>(() => {
  const cpu = payload.value?.cpu
  if (!cpu) return emptyGauge('cpu', 'CPU')
  const usage = typeof cpu.usage_percent === 'number' ? cpu.usage_percent : null
  // 首次采集算不出增量：后端**不给这个字段**，界面就显示「—」并留空槽，不补 0。
  const usageText = usage === null ? '—' : `${usage}%`
  // `cores` 是逻辑线程数：开超线程时是物理核的 2 倍，不能把它直接写成「40 核」。
  const coresText =
    typeof cpu.physical_cores === 'number' && cpu.physical_cores > 0 && cpu.physical_cores < cpu.cores
      ? `${cpu.physical_cores} 核 ${cpu.cores} 线程`
      : `${cpu.cores} 核`
  return {
    key: 'cpu',
    label: 'CPU',
    detail: `${coresText} · 使用率 ${usageText}`,
    bar: usage === null ? null : clampPercent(usage),
    text: usageText,
    tone: usage === null ? null : gaugeTone(usage),
  }
})

const memGauge = computed<GaugeRow>(() => {
  const mem = payload.value?.mem
  if (!mem) return emptyGauge('mem', '内存')
  return {
    key: 'mem',
    label: '内存',
    detail: `已用 ${numText((mem.total_mb - mem.avail_mb) / MB_PER_GB)} / ${numText(
      mem.total_mb / MB_PER_GB,
    )} GB · 可用 ${numText(mem.avail_mb / MB_PER_GB)} GB`,
    bar: clampPercent(mem.used_percent),
    // 百分比用后端算好的（与接收端口径一致），不在界面上重算。
    text: `${mem.used_percent}%`,
    tone: gaugeTone(mem.used_percent),
  }
})

/**
 * 分区明细：后端在 `disk.partitions` 里给各挂载点/盘符的用量（Linux 读 /proc/mounts，
 * Windows 遍历盘符）。老采集端没有这一项 → 空数组，界面按「只有主分区」降级。
 */
const diskPartitions = computed(() => payload.value?.disk?.partitions ?? [])
const diskIo = computed(() => payload.value?.disk?.io ?? null)

/** 上报行数被后端截断时（极端挂载表）说明真实总数，不能让列表静默少于真实分区数。 */
const partitionTruncatedHint = computed(() => {
  const total = payload.value?.disk?.partitions_total
  const shown = diskPartitions.value.length
  if (typeof total !== 'number' || total <= shown) return ''
  return `本机共 ${total} 个分区，这里列出 ${shown} 个（余下为只读镜像或读取失败）。`
})

/**
 * 「合计」把各分区相加，**按设备去重**（同一块盘挂两处只算一次）。
 * 主分区只代表清单所在的那块盘，机器上还有 /mnt/data 这种十几 TB 的盘时不加进来，
 * 看的人会以为整机只有几百 GB。
 */
const partitionTotals = computed(() => {
  const seen = new Set<string>()
  let total = 0
  let used = 0
  let count = 0
  for (const row of diskPartitions.value) {
    const key = row.device || row.mount
    if (seen.has(key)) continue
    seen.add(key)
    total += row.total_gb
    used += row.used_gb
    count += 1
  }
  return count ? { total, used, count } : null
})

const diskGauge = computed<GaugeRow>(() => {
  const disk = payload.value?.disk
  if (!disk) return emptyGauge('disk', '磁盘')
  // 有分区明细时用**全机分区合计**（按设备去重，与「磁盘分区」小节的合计同口径）：
  // 只看清单所在的主分区会把 14 TB 的数据盘漏掉，整机明明十几 TB 却显示 365 GB。
  // 单块盘快满的告警信号由下方「磁盘分区」逐条的阈值色承担，不再拿主分区的百分比冒充整机。
  const totals = partitionTotals.value
  if (totals && totals.total > 0) {
    const usedPercent = Math.round((1000 * totals.used) / totals.total) / 10
    const free = totals.total - totals.used
    return {
      key: 'disk',
      label: '磁盘',
      detail: `合计 ${totals.count} 个分区 · 已用 ${gbText(totals.used)} / ${gbText(totals.total)} · ${
        free >= 0 ? `可用 ${gbText(free)}` : '已用超过总容量'
      }`,
      bar: clampPercent(usedPercent),
      text: `${numText(usedPercent, 1)}%`,
      tone: gaugeTone(usedPercent),
    }
  }
  // 老采集端没有 partitions：退回主分区口径（与以前的展示一致）。
  const mount = disk.mount ? `${disk.mount} · ` : ''
  const free = disk.total_gb - disk.used_gb
  return {
    key: 'disk',
    label: '磁盘',
    detail: `${mount}已用 ${gbText(disk.used_gb)} / ${gbText(disk.total_gb)} · ${
      free >= 0 ? `可用 ${gbText(free)}` : '已用超过总容量'
    }`,
    bar: clampPercent(disk.used_percent),
    text: `${disk.used_percent}%`,
    tone: gaugeTone(disk.used_percent),
  }
})

const gauges = computed<GaugeRow[]>(() => [cpuGauge.value, memGauge.value, diskGauge.value])

/** 后端统一给 GB，上屏按量级换单位：1024 GB 起显示 TB（13.7 TB 比 14029.5 GB 好读）。 */
function gbText(value: number | null | undefined): string {
  // 老采集端 / 契约外的数据可能缺字段：显示「—」，不能让它把整张卡渲染打炸。
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  // 后端保留 1 位小数，/boot/efi 这种小分区的用量会被截成 0 —— 写成「<0.1」而不是谎报 0。
  if (value > 0 && value < 0.1) return '<0.1 GB'
  return value >= 1024 ? `${numText(value / 1024)} TB` : `${numText(value)} GB`
}

/** 百分比上屏：缺字段时显示「—」，不渲染一个孤零零的「%」。 */
function pctText(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${value}%` : '—'
}

/**
 * 分区「已用」：后端保留 1 位小数后 41 MB 会变成 0.0，而 `gbText` 的兜底要求 `>0`，
 * 于是页面会出现「0 GB / 0.3 GB」却标 13% 的自相矛盾 —— 有占用百分比就写「<0.1 GB」。
 */
function partitionUsedText(row: ResourcePartition): string {
  if (typeof row.used_gb !== 'number' || !Number.isFinite(row.used_gb)) return '—'
  if (row.used_gb === 0 && (row.used_percent ?? 0) > 0) return '<0.1 GB'
  return gbText(row.used_gb)
}

/**
 * 磁盘读写速率：`io` 缺席与「首次采样只有基线」是两件事，分别说清楚，都不拿 0 顶上去。
 * 缺席不只发生在 Windows：Linux 读不到 /proc/diskstats 或整盘设备名时同样没有。
 */
const diskIoText = computed(() => {
  const io = diskIo.value
  if (!io) {
    return '本机没有磁盘计数器：Windows 读不到 PDH 的 PhysicalDisk 计数器；Linux 读不到 /proc/diskstats 或整盘设备名时也报未采集。'
  }
  if (io.read_mbps === null || io.write_mbps === null) {
    return '首次采样只记了基线，下一轮（按上报周期）才有速率'
  }
  return `读 ${numText(io.read_mbps, 2)} · 写 ${numText(io.write_mbps, 2)} MB/s（近 ${numText(
    io.window_s,
  )} 秒平均）`
})

/** GPU 与网络是「尽力采集」：载荷里是 `null` 就是本机没采到，界面照此显示。 */
const gpu = computed(() => payload.value?.gpu ?? null)
const net = computed(() => payload.value?.net ?? null)
/** MIG 切分后的每个实例：实例级利用率驱动一般不给，显存是准的。 */
const gpuInstances = computed(() => gpu.value?.instances ?? [])

/**
 * 采不到的原因。
 *
 * 载荷契约里 `gpu` / `net` 只有「对象或 null」两种形态，
 * 没有地方放失败原因，所以这句话按后端的采集路径写死：**不猜具体是哪一步失败**，
 * 只把「本机为什么可能采不到」说清楚，不让一个空块没有解释。
 */
const GPU_MISSING_WHY =
  '本机没读到 GPU 计数：Linux 依次试 /sys/class/drm 与 nvidia-smi，Windows 试 NVML 与 nvidia-smi；都没读到就报未采集。单个指标驱动不支持时照实报空（MIG 实例的利用率就是这样）。'
const NET_MISSING_WHY =
  '本机没读到网卡计数器：Windows 走 iphlpapi.GetIfTable2，Linux 读 /proc/net/dev；连一块已连上的网卡都没有时也报未采集。'
const NET_WARMING_WHY = '首次采样只记了基线：速率要两次采样才差得出来，下一轮（5 秒后）就有。'

const gpuRows = computed(() => {
  const item = gpu.value
  if (!item) return []
  const currentUtil = typeof item.util_percent === 'number' ? item.util_percent : null
  const recentMax = typeof item.util_recent_max === 'number' ? item.util_recent_max : null
  const recentWindow = typeof item.util_window_s === 'number' ? Math.round(item.util_window_s) : null
  // 主口径用「近 N 秒最高」而不是瞬时值：瞬时值空闲时永远是 0%，看不出最近有没有被用过；
  // 滚动窗口能直接体现「刚跑过一次 94%」。老采集端没有窗口数据时才退回瞬时利用率。
  const hasRecent = recentMax !== null && recentWindow !== null
  const utilLabel = hasRecent ? `近 ${recentWindow} 秒最高` : '利用率'
  const util = hasRecent
    ? `${recentMax}%`
    : currentUtil === null
      ? '—'
      : `${currentUtil}%`
  const instances = gpuInstances.value
  let memory = '—'
  const measured = instances.filter(
    (row) => typeof row.used_mb === 'number' && typeof row.total_mb === 'number',
  )
  if (instances.length && measured.length === instances.length) {
    // MIG 下父卡显存还含非实例的预留与开销，与实例合计不是同一个数；
    // 这里报实例合计，避免被读成「父卡 767 MB、实例只有 248 MB，剩下几百 MB 去哪了」。
    // 必须**全部**实例都有数才报（部分缺失时把 null 当 0 相加会得出「76 / 10 MB」这种不可能的比值）。
    const used = measured.reduce((sum, row) => sum + (row.used_mb ?? 0), 0)
    const total = measured.reduce((sum, row) => sum + (row.total_mb ?? 0), 0)
    memory = `${used} / ${total} MB（实例合计）`
  } else if (typeof item.mem_used_mb === 'number' && typeof item.mem_total_mb === 'number') {
    memory = `${item.mem_used_mb} / ${item.mem_total_mb} MB`
  } else if (typeof item.mem_total_mb === 'number') {
    memory = `共 ${item.mem_total_mb} MB`
  }
  const rows = [
    { key: 'util', label: utilLabel, value: util },
    { key: 'memory', label: '显存', value: memory },
  ]
  // MIG 切分后逐实例列出显存：整卡显存是被切开的，只报总量看不出每个实例还剩多少。
  instances.forEach((instance, index) => {
    const used = typeof instance.used_mb === 'number' ? instance.used_mb : null
    const total = typeof instance.total_mb === 'number' ? instance.total_mb : null
    const value =
      used !== null && total !== null
        ? `${used} / ${total} MB`
        : typeof instance.util_percent === 'number'
          ? `${instance.util_percent}%`
          : '—'
    rows.push({ key: `mig-${index}`, label: `MIG ${instance.name}`, value })
  })
  return rows
})

/** 近 N 秒没算过（最高值 0）而显存被占着：说明「显存常驻 ≠ 正在计算」。 */
const gpuIdleHint = computed(() => {
  const item = gpu.value
  if (!item) return ''
  const usedMb = item.mem_used_mb
  if (typeof usedMb !== 'number' || usedMb <= 0) return ''
  const recentMax = typeof item.util_recent_max === 'number' ? item.util_recent_max : null
  const recentWindow = typeof item.util_window_s === 'number' ? Math.round(item.util_window_s) : null
  if (recentMax !== null && recentWindow !== null) {
    if (recentMax > 0) return ''
    return `近 ${recentWindow} 秒无计算任务；显存 ${usedMb} MB 是常驻占用（如已加载的模型）。`
  }
  if (item.util_percent === 0) {
    return `当前空闲：显存 ${usedMb} MB 是常驻占用（如已加载的模型），没有计算任务时利用率为 0% 属正常。`
  }
  return ''
})

const netRows = computed(() => {
  const item = net.value
  if (!item) return []
  return [
    { key: 'rx', label: '接收', value: rateText(item.rx_mbps) },
    { key: 'tx', label: '发送', value: rateText(item.tx_mbps) },
    {
      key: 'total',
      label: '累计',
      value: `收 ${volumeText(item.rx_mb)} · 发 ${volumeText(item.tx_mb)}`,
    },
  ]
})

/** 速率是「近 N 秒的平均」：N 随轮询间隔浮动，写出来免得把一次尖峰当成常态。 */
const netWindowText = computed(() =>
  typeof net.value?.window_s === 'number' ? numText(net.value.window_s) : '—',
)

const lastAtText = computed(() => {
  const at = report.value?.last_at
  if (typeof at !== 'number') return '还没上报过'
  return `${formatClock(at)}（${formatRelative(at, Math.floor(Date.now() / 1000))}）`
})

/** 三态而不是布尔：`last_ok` 为 null 是「一次都没试过」，与「失败」不是一回事。 */
const lastResult = computed<{ tone: Tone; text: string }>(() => {
  const value = report.value?.last_ok
  if (value === null || value === undefined) return { tone: 'plain', text: '还没上报过' }
  return value ? { tone: 'normal', text: '成功' } : { tone: 'fault', text: '失败' }
})

const targetText = computed(() => report.value?.last_target || config.value?.url || '—')
const consecutive = computed(() => report.value?.consecutive_failures ?? 0)
</script>

<template>
  <div class="page">
    <PageHead
      title="资源"
      sub="把本机资源与条目摘要推给外部资源接收端（HTTP 心跳接口）；关闭时后端一个字节都不发"
    >
      <template #actions>
        <button class="btn" type="button" @click="load">
          <Icon name="refresh" :size="14" />刷新
        </button>
      </template>
    </PageHead>

    <div v-if="lastError" class="finding bad">
      <Icon name="alert" :size="14" />最近一次读取失败：{{ lastError }}
    </div>

    <div v-if="!view" class="empty">
      {{ lastError ? '读不到资源上报配置：看上面的失败原因。' : '正在读取资源上报配置…' }}
    </div>

    <div v-else class="stack">
      <!-- 配置表单与「立即上报」抽成可复用组件（设置 Tab 共用同一份状态源） -->
      <ResourceReportForm ref="reportForm" :view="view" :on-changed="applyFacts" />

      <!-- ---------------------------------------------------------- 快照 -->
      <Card
        title="资源快照"
        :note="payload ? `即将上报：${payload.node_id}（${payload.role}）` : '等待读取'"
      >
        <!-- 一行一条：条内是百分比，条下是「这一条到底是多少」的明细。
             条的颜色随分档走（normal/warn/fault），取不到百分比就留空槽：
             画一条 0% 的条等于告诉人「空闲」，那是编出来的。 -->
        <div class="res-gauges">
          <div
            v-for="row in gauges"
            :key="row.key"
            class="res-gauge"
            :class="row.tone ? `is-${row.tone}` : 'is-empty'"
          >
            <div
              class="res-gauge-track"
              role="progressbar"
              :aria-label="`${row.label} 占用`"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-valuenow="row.bar === null ? undefined : Math.round(row.bar)"
              :aria-valuetext="row.bar === null ? '未采集' : row.text"
            >
              <span class="res-gauge-slot">
                <span
                  v-if="row.bar !== null"
                  class="res-gauge-fill"
                  :style="{ width: `${numText(row.bar, 1)}%` }"
                />
              </span>
              <span class="res-gauge-pct">{{ row.text }}</span>
            </div>
            <div class="res-gauge-meta">
              <span class="res-gauge-name">{{ row.label }}</span>
              <span class="res-gauge-detail">{{ row.detail }}</span>
            </div>
          </div>
        </div>

        <!-- 分区明细：主分区只代表清单所在的那块盘，整机还有哪些盘、各剩多少要点明。
             老采集端没有 partitions 就明说，不拿主分区的数字冒充全机。 -->
        <div class="res-sub">磁盘分区</div>
        <div v-if="diskPartitions.length" class="res-partitions" data-ui="res_partitions">
          <div v-for="row in diskPartitions" :key="row.mount" class="res-partition">
            <span
              class="res-partition-mount mono"
              :title="row.device ? `${row.mount}（${row.device}）` : row.mount"
              >{{ row.mount }}</span
            >
            <span
              class="res-partition-bar"
              :class="{
                'is-warn': row.used_percent >= GAUGE_WARN_PERCENT,
                'is-fault': row.used_percent > GAUGE_FAULT_PERCENT,
              }"
            >
              <span
                class="res-partition-fill"
                :style="{ width: `${numText(clampPercent(row.used_percent ?? 0), 1)}%` }"
              />
            </span>
            <span class="res-partition-text mono"
              >{{ partitionUsedText(row) }} / {{ gbText(row.total_gb) }}</span
            >
            <span class="res-partition-pct mono dim">{{ pctText(row.used_percent) }}</span>
          </div>
          <div v-if="partitionTotals" class="res-partition-sum">
            合计 {{ gbText(partitionTotals.used) }} / {{ gbText(partitionTotals.total) }} ·
            {{ partitionTotals.count }} 个分区
          </div>
          <p v-if="partitionTruncatedHint" class="res-tile-why">{{ partitionTruncatedHint }}</p>
        </div>
        <div v-else class="field-hint">
          本机只报了主分区，没有分区明细（采集端版本较旧，或一个分区都没读到）。
        </div>
        <!-- 速率与分区明细相互独立：分区表读不到（容器/权限）不该连带把速率一起藏起来。 -->
        <p class="res-tile-why">磁盘读写：{{ diskIoText }}</p>

        <div class="res-tiles">
          <div class="res-tile">
            <div class="res-tile-head">
              <span class="res-tile-title">GPU</span>
              <span class="res-tile-tag">{{ gpu ? gpu.source : '未采集' }}</span>
            </div>
            <template v-if="gpu">
              <div class="res-tile-name">{{ gpu.name }}</div>
              <div class="res-tile-rows">
                <div v-for="item in gpuRows" :key="item.key" class="res-tile-row">
                  <span>{{ item.label }}</span><b>{{ item.value }}</b>
                </div>
              </div>
              <p v-if="gpuIdleHint" class="res-tile-why">{{ gpuIdleHint }}</p>
            </template>
            <p v-else class="res-tile-why">{{ GPU_MISSING_WHY }}</p>
          </div>

          <div class="res-tile">
            <div class="res-tile-head">
              <span class="res-tile-title">网络</span>
              <span class="res-tile-tag">{{ net ? net.iface : '未采集' }}</span>
            </div>
            <template v-if="net">
              <div class="res-tile-rows">
                <div v-for="item in netRows" :key="item.key" class="res-tile-row">
                  <span>{{ item.label }}</span><b>{{ item.value }}</b>
                </div>
              </div>
              <p v-if="net.rx_mbps === null || net.tx_mbps === null" class="res-tile-why">
                {{ NET_WARMING_WHY }}
              </p>
              <p v-else class="res-tile-why">速率取近 {{ netWindowText }} 秒的平均。</p>
            </template>
            <p v-else class="res-tile-why">{{ NET_MISSING_WHY }}</p>
          </div>
        </div>

        <div class="res-sub">扩展监视</div>
        <div v-if="extensions.length" class="kpi-strip">
          <div v-for="item in extensions" :key="item.key" class="kpi">
            <div class="kpi-label">{{ item.label }}</div>
            <div class="kpi-value">{{ item.value }}<small>{{ item.unit }}</small></div>
          </div>
        </div>
        <div v-else class="field-hint">
          未上报扩展监视：payload 里没有 extensions（关掉了上面的「扩展监视」，或后端未装配上报线程）。
        </div>
      </Card>

      <!-- ---------------------------------------------------------- 上报 -->
      <Card title="上报状态" :note="`本屏每 ${POLL_MS / 1000} 秒刷新一次；上报周期 ${config?.interval_s} 秒`">
        <dl class="kv">
          <dt>上报线程</dt>
          <dd>
            <StatusPill
              :tone="report?.running ? 'normal' : 'off'"
              :text="report?.running ? '运行中' : '未运行'"
            />
          </dd>
          <dt>最近上报</dt>
          <dd>{{ lastAtText }}</dd>
          <dt>最近结果</dt>
          <dd><StatusPill :tone="lastResult.tone" :text="lastResult.text" /></dd>
          <dt>累计</dt>
          <dd>成功 {{ report?.ok }} · 失败 {{ report?.fail }}</dd>
          <dt>连续失败</dt>
          <dd :class="{ 'is-fault': consecutive > 0 }">{{ consecutive }} 次</dd>
          <dt>目标地址</dt>
          <dd class="mono res-url">{{ targetText }}</dd>
        </dl>

        <div v-if="report?.last_error" class="res-error">最近失败原因：{{ report.last_error }}</div>
      </Card>
    </div>
  </div>
</template>

<style scoped>
/* 分区明细只在本屏用：放 scoped 里，避免往被多人并发追加的 console.css 里抢占位置。
   颜色只用设计令牌（--rule / --accent / --muted），深浅色主题自动跟随。 */
.res-partitions {
  display: grid;
  gap: 6px;
  margin: 4px 0 10px;
  font-size: 12px;
}
.res-partition {
  display: grid;
  grid-template-columns: minmax(88px, 170px) minmax(48px, 1fr) auto auto;
  align-items: center;
  gap: 10px;
}
.res-partition-mount {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.res-partition-bar {
  position: relative;
  height: 6px;
  border-radius: 3px;
  background: var(--rule);
  overflow: hidden;
}
.res-partition-fill {
  position: absolute;
  inset: 0 auto 0 0;
  background: var(--accent);
}
/* 分区条与上面的三根 gauge 同一套阈值：70% 起告警、90% 以上故障，
   不然「磁盘还剩多少」在两张图上会是两套颜色语义。 */
.res-partition-bar.is-warn .res-partition-fill {
  background: var(--warn);
}
.res-partition-bar.is-fault .res-partition-fill {
  background: var(--fault);
}
.res-partition-text,
.res-partition-pct {
  white-space: nowrap;
}
.res-partition-pct {
  min-width: 38px;
  text-align: right;
}
.res-partition-sum {
  color: var(--muted);
}
</style>
