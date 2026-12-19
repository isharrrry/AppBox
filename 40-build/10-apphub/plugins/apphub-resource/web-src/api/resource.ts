import { request } from '@apphub/sdk'

/**
 * 资源上报端点的类型化封装（把本机资源推给资源接收端的心跳接口）。
 *
 * 字段名即契约，来源是三处后端实现：
 * - `application/resource.py::ResourceReportConfig.to_dict`（config，`token` 换成 `token_set`）；
 * - `application/resource.py::build_payload`（payload）；
 * - `adapters/resource_reporter.py::ResourceReporter.state`（report）。
 *
 * 与 `services.ts` 同一条规矩：只声明，不改名、不补默认值——
 * 「后端没给」与「后端给了空值」在界面上不是一回事（`extensions` 就是这种情况）。
 */

export interface ResourceConfig {
  /** 是否开启周期推送；默认 false，关闭时后端一个字节都不发。 */
  enabled: boolean
  url: string
  /** 后端已把空串解析成主机名，所以这里拿到的是实际值，不会是空串。 */
  node_id: string
  role: string
  /** 后端限制 1~300。 */
  interval_s: number
  include_services: boolean
  /** 只回报「配没配」：明文永不出后端（`to_dict` 里 `token` 被 pop 掉）。 */
  token_set: boolean
}

export interface ResourceCpu {
  /** 逻辑线程数（`os.cpu_count()`）。 */
  cores: number
  /** 物理核数（Linux 采得到时给）：`cores` 开超线程时是它的 2 倍；缺省时按只有逻辑数展示。 */
  physical_cores?: number
  /** 首次采集算不出增量，此时后端不给这个字段（不是给了 0）。 */
  usage_percent?: number
}

export interface ResourceMem {
  total_mb: number
  avail_mb: number
  used_percent: number
}

/** 单个分区（Linux 一个挂载点、Windows 一个盘符）。 */
export interface ResourcePartition {
  /** 挂载点：`/`、`/mnt/data` 或 `C:\`。 */
  mount: string
  total_gb: number
  used_gb: number
  used_percent: number
  /** Linux 上给设备名（`/dev/sda4`）；Windows 没有这一项。 */
  device?: string
}

/** 磁盘读写速率：两次采样的差值 ÷ 间隔（Windows 用 PDH 计数器，本身就是每秒字节）。 */
export interface ResourceDiskIo {
  /** 首次采样没有参照区间，此时为 null（不是 0）。 */
  read_mbps: number | null
  write_mbps: number | null
  /** 速率基于的采样间隔（秒）；首次为 0。 */
  window_s: number
}

export interface ResourceDisk {
  total_gb: number
  used_gb: number
  used_percent: number
  /** 主分区挂载点（清单所在的那块盘），老采集端没有这一项。 */
  mount?: string
  /** 本机各真实分区；采不到就整项不给，界面按「只有主分区」降级。 */
  partitions?: ResourcePartition[]
  /**
   * 本机真实分区总数：`partitions` 有上限会被截断（快满的优先保留），
   * 界面的「另有 N 个分区」要用这个数，不能拿数组长度算。老采集端没有这一项。
   */
  partitions_total?: number
  /** 采不到（Windows）就整项不给。 */
  io?: ResourceDiskIo
}

/** MIG 切分实例：实例级利用率驱动通常不给（null），显存是准的。 */
export interface ResourceGpuInstance {
  name: string
  used_mb: number | null
  total_mb: number | null
  /** 实例级利用率：NVML 对 MIG 实例返回 NOT_SUPPORTED，一般是 null。 */
  util_percent: number | null
}

/**
 * GPU：`adapters/resource_probe.py::_gpu` 尽力采集的结果。
 *
 * 采不到的时候后端给的是 `null`（整个字段），**不是给 0**；采到了也可能有个别字段
 * 为 `null`（nvidia-smi 对不支持的项回 `[N/A]`，后端把它当「没有这一项」）。
 */
export interface ResourceGpu {
  name: string
  /** 利用率（%）；采不到是 null。 */
  util_percent: number | null
  mem_used_mb: number | null
  mem_total_mb: number | null
  /** 数字从哪来：`nvml`（libnvidia-ml）、`nvidia-smi` 或 Linux 的 `sysfs`。 */
  source: string
  /**
   * 近 `util_window_s` 秒内的最高利用率（Linux 后台每秒采样）。
   * `util_percent` 是瞬时值（空闲就是 0），这项用来区分「此刻空闲」与「刚刚用过」。
   */
  util_recent_max?: number | null
  /** `util_recent_max` 的滚动窗口长度（秒）；后台采样未启动/平台不支持时没有。 */
  util_window_s?: number
  /** 启用 MIG 时才有：每个切分实例的显存用量。 */
  instances?: ResourceGpuInstance[]
}

/** 网络：主用网卡的收发速率（**MB/s**，不是 Mbps 比特）与累计量。 */
export interface ResourceNet {
  /** 主用网卡：已连上、非环回、累计收发字节最多的那一块。 */
  iface: string
  /** 该网卡的出站 IPv4；老采集端没有这一项。 */
  ip?: string
  /** 首次采样（或刚换了网卡）算不出速率，此时后端给 null —— 不是 0。 */
  rx_mbps: number | null
  tx_mbps: number | null
  /** 速率基于的两次采样间隔（秒）；首次为 0。 */
  window_s: number
  /** 该网卡的累计收发量（MB），用来判断它是刚起来还是跑了很久。 */
  rx_mb: number
  tx_mb: number
}

/** api-server `extensions` 的一项：`value` 只能是字符串或数值。 */
export interface ResourceExtension {
  key: string
  label: string
  unit: string
  value: string | number
}

export interface ResourcePayload {
  node_id: string
  role: string
  cpu: ResourceCpu | null
  mem: ResourceMem | null
  disk: ResourceDisk | null
  /** 尽力采集：Windows 先 NVML 再退 nvidia-smi；Linux 先 amdgpu sysfs 再退 nvidia-smi；采不到就是 null（见 `ResourceGpu`）。 */
  gpu: ResourceGpu | null
  /** 尽力采集：Windows 走 iphlpapi，Linux 读 /proc/net/dev，采不到就是 null。 */
  net: ResourceNet | null
  /**
   * 条目摘要。`include_services=false` 时后端**整个字段都不给**
   * （`build_payload` 里条件写键），所以是可选的：按必填声明会让界面读到 undefined 才炸。
   */
  extensions?: ResourceExtension[]
}

export interface ResourceReport {
  /** 上报线程是否在跑（启动后为 true，与「开关开没开」是两件事）。 */
  running: boolean
  /** 最近一次上报尝试的时刻（秒，成功与失败都记）。从没试过就是 null。 */
  last_at: number | null
  last_ok: boolean | null
  last_error: string
  ok: number
  fail: number
  consecutive_failures: number
  last_target: string
}

export interface ResourceView {
  config: ResourceConfig
  payload: ResourcePayload
  report: ResourceReport
}

/**
 * `PUT /api/resource/config` 的 body：**只改给了的字段**，没给的保持原值。
 * 想让令牌生效就传明文，传空串表示清空。
 */
export interface ResourceConfigPatch {
  enabled?: boolean
  url?: string
  node_id?: string
  role?: string
  interval_s?: number
  include_services?: boolean
  token?: string
}

/** `POST /api/resource/report` 的成功回包（后端还多给一个 `data`，这里用不到）。 */
export interface ReportOnceResult {
  ok: boolean
  node_id: string
  role: string
}

export const fetchResource = () => request<ResourceView>('/api/resource')

export const updateResourceConfig = (patch: ResourceConfigPatch) =>
  request<ResourceView>('/api/resource/config', { method: 'PUT', body: patch })

/** 立刻上报一次：开关关着也发，失败由后端回 6010 与可读的 message。 */
export const reportNow = () =>
  request<ReportOnceResult>('/api/resource/report', { method: 'POST' })
