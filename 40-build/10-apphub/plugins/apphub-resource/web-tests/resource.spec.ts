import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessage, ElSwitch } from 'element-plus'
import type { ResourceConfig, ResourcePayload, ResourceReport, ResourceView } from '../web-src/api/resource'
import { fetchResource, reportNow, updateResourceConfig } from '../web-src/api/resource'
import { ApiError } from '@apphub/sdk'
import Resource from '../web-src/Resource.vue'
import Settings from '../web-src/Settings.vue'

/**
 * 资源屏挂载测试。
 *
 * 后端接口真跑一遍就得起 5100 + api-server 的 8008，这里按纪律用 mock：
 * 断言的是「开关切了会 PUT」和「快照按 payload 渲染出数字」——
 * 这两条正是模板绑定错了才会出问题的地方（纯函数测不到）。
 */

vi.mock('../web-src/api/resource', () => ({
  fetchResource: vi.fn(),
  updateResourceConfig: vi.fn(),
  reportNow: vi.fn(),
}))

/** 只给要改的那几段：整份契约写两遍，改一处就要改两处。 */
interface ViewPatch {
  config?: Partial<ResourceConfig>
  payload?: Partial<ResourcePayload>
  report?: Partial<ResourceReport>
}

function makeView(patch: ViewPatch = {}): ResourceView {
  const base: ResourceView = {
    config: {
      enabled: false,
      url: 'http://127.0.0.1:8008/api/resources/heartbeat',
      node_id: 'PC-DEV-01',
      role: '部署中枢',
      interval_s: 10,
      include_services: true,
      token_set: false,
    },
    payload: {
      node_id: 'PC-DEV-01',
      role: '部署中枢',
      cpu: { cores: 16, usage_percent: 12.5 },
      mem: { total_mb: 32000, avail_mb: 20000, used_percent: 38 },
      disk: { total_gb: 512, used_gb: 210.5, used_percent: 41 },
      gpu: null,
      net: null,
      extensions: [
        { key: 'deploy_summary', label: '条目', unit: '', value: '8 个条目 · 5 运行 · 1 失败 · 4 值守' },
      ],
    },
    report: {
      running: true,
      last_at: 1800000000,
      last_ok: true,
      last_error: '',
      ok: 12,
      fail: 1,
      consecutive_failures: 0,
      last_target: 'http://127.0.0.1:8008/api/resources/heartbeat',
    },
  }
  return {
    config: { ...base.config, ...(patch.config ?? {}) },
    payload: { ...base.payload, ...(patch.payload ?? {}) },
    report: { ...base.report, ...(patch.report ?? {}) },
  }
}

function mountScreen() {
  // el-switch 在主工程由 main.ts 全局注册，测试里要显式挂上。
  return mount(Resource, { global: { plugins: [ElSwitch] } })
}

beforeEach(() => {
  vi.clearAllMocks()
  // 提示框会往 body 插节点，jsdom 里没意义；桩掉以免干扰断言。
  vi.spyOn(ElMessage, 'success').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => undefined as never)
})

describe('资源屏：资源快照', () => {
  it('按 payload 渲染核数、内存、磁盘，GPU 与网络标「未采集」', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    const wrapper = mountScreen()
    await flushPromises()

    const text = wrapper.text()
    // 有使用率就带上，「核心数」不能只显示成一个裸数字
    expect(text).toContain('16 核 · 使用率 12.5%')
    // 内存按 MB→GB 折算（12000 / 32000 / 20000 MB → 11.7 / 31.3 / 19.5 GB）；
    // 百分比用后端算好的（不在这里重算，免得与 api-server 口径不一）
    expect(text).toContain('已用 11.7 / 31.3 GB · 可用 19.5 GB')
    expect(text).toContain('已用 210.5 GB / 512 GB · 可用 301.5 GB')
    // api-server 允许这两个为 null：界面必须说「未采集」而不是画一条 0%
    expect(text).toContain('未采集')
    // 扩展监视：条目摘要是**一条**文本
    expect(text).toContain('8 个条目 · 5 运行 · 1 失败 · 4 值守')
    // 上报状态
    expect(text).toContain('运行中')
    expect(text).toContain('成功 12 · 失败 1')

    wrapper.unmount()
  })

  it('没有 usage_percent 时使用率显示「—」，不补一个 0', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({ payload: { cpu: { cores: 8 } } }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.text()).toContain('8 核 · 使用率 —')
    // 空槽：连填充元素都不渲染，就不会被读成「0% 占用」
    const cpu = wrapper.findAll('.res-gauge')[0]
    expect(cpu.classes()).toContain('is-empty')
    expect(cpu.find('.res-gauge-fill').exists()).toBe(false)
    expect(cpu.find('.res-gauge-pct').text()).toBe('—')
    wrapper.unmount()
  })

  it('关掉扩展监视时 payload 里没有 extensions：说清楚，而不是显示空数组', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({ config: { include_services: false }, payload: { extensions: undefined } }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.text()).toContain('未上报扩展监视')
    expect(wrapper.text()).not.toContain('部署中枢 · 5 个条目')
    wrapper.unmount()
  })

  it('CPU 带物理核数时写「20 核 40 线程」，不把逻辑线程数说成 40 核', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({ payload: { cpu: { cores: 40, physical_cores: 20, usage_percent: 1.3 } } }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.text()).toContain('20 核 40 线程 · 使用率 1.3%')
    wrapper.unmount()
  })

  it('扩展监视带 IP 与网速：一眼看出是哪台机器、跑得多快', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          net: {
            iface: 'eth0',
            ip: '192.0.2.10',
            rx_mbps: 1.2,
            tx_mbps: 0.3,
            window_s: 10,
            rx_mb: 100,
            tx_mb: 20,
          },
          extensions: [
            { key: 'deploy_summary', label: '条目', unit: '', value: '5 个条目 · 4 运行 · 1 值守' },
            { key: 'net_ip', label: 'IP', unit: '', value: '192.0.2.10' },
            { key: 'net_iface', label: '网卡', unit: '', value: 'eth0' },
            { key: 'net_rate', label: '网速', unit: 'MB/s', value: '收 1.20 · 发 0.30' },
          ],
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('5 个条目 · 4 运行 · 1 值守')
    expect(text).toContain('192.0.2.10')
    expect(text).toContain('收 1.20 · 发 0.30')
    wrapper.unmount()
  })
})

describe('资源屏：占用条', () => {
  it('三条各画一条：条内百分比与后端一致，填充宽度就是那个百分比', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    const wrapper = mountScreen()
    await flushPromises()

    const rows = wrapper.findAll('.res-gauge')
    expect(rows).toHaveLength(3)
    // 顺序固定：CPU / 内存 / 磁盘，百分比一律用后端算好的值
    expect(rows.map((row) => row.find('.res-gauge-name').text())).toEqual(['CPU', '内存', '磁盘'])
    expect(rows.map((row) => row.find('.res-gauge-pct').text())).toEqual([
      '12.5%',
      '38%',
      '41%',
    ])
    expect(rows[0].find('.res-gauge-fill').attributes('style')).toContain('width: 12.5%')
    // 三条都在正常档（< 70%）
    expect(rows.every((row) => row.classes().includes('is-normal'))).toBe(true)
    wrapper.unmount()
  })

  it('分档阈值：69 正常、70 与 90 告警、91 故障', async () => {
    const cases = [
      { percent: 69, tone: 'is-normal' },
      { percent: 70, tone: 'is-warn' },
      { percent: 90, tone: 'is-warn' },
      { percent: 91, tone: 'is-fault' },
    ]
    for (const item of cases) {
      vi.mocked(fetchResource).mockResolvedValue(
        makeView({
          payload: {
            disk: { total_gb: 512, used_gb: 300, used_percent: item.percent },
          },
        }),
      )
      const wrapper = mountScreen()
      await flushPromises()

      // 磁盘是第三条；分档只换颜色类，宽度还是那个百分比
      const disk = wrapper.findAll('.res-gauge')[2]
      expect(disk.classes()).toContain(item.tone)
      expect(disk.find('.res-gauge-fill').attributes('style')).toContain(
        `width: ${item.percent}%`,
      )
      wrapper.unmount()
    }
  })

  it('整项采不到时留空槽：不画假条、不写 0%', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView({ payload: { mem: null } }))
    const wrapper = mountScreen()
    await flushPromises()

    const mem = wrapper.findAll('.res-gauge')[1]
    expect(mem.classes()).toContain('is-empty')
    expect(mem.find('.res-gauge-fill').exists()).toBe(false)
    expect(mem.find('.res-gauge-pct').text()).toBe('—')
    expect(mem.find('.res-gauge-detail').text()).toBe('未采集')
    wrapper.unmount()
  })
})

describe('资源屏：GPU 与网络', () => {
  it('采到就照实写：名字、利用率、显存、网卡与收发速率（真是 0 就写 0%）', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          gpu: {
            name: 'GeForce GTX 1650 Ti',
            util_percent: 0,
            mem_used_mb: 134,
            mem_total_mb: 4096,
            source: 'nvidia-smi',
          },
          net: {
            iface: '以太网',
            rx_mbps: 0.078,
            tx_mbps: 0,
            window_s: 2.6,
            rx_mb: 2914.6,
            tx_mb: 11.9,
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('GeForce GTX 1650 Ti')
    expect(text).toContain('nvidia-smi')
    // 采样到的 0% 与「采不到」是两件事：这里必须出现 0%
    expect(text).toContain('0%')
    // 老采集端没有 util_recent_max：退回瞬时利用率口径（label 叫「利用率」）
    expect(wrapper.findAll('.res-tile')[0].findAll('.res-tile-row')[0].text()).toContain('利用率')
    expect(text).toContain('134 / 4096 MB')
    expect(text).toContain('以太网')
    expect(text).toContain('0.08 MB/s')
    expect(text).toContain('收 2.8 GB · 发 11.9 MB')
    expect(text).toContain('速率取近 2.6 秒的平均')
    wrapper.unmount()
  })

  it('首次采样只有基线：速率写「—」，并说明下一轮才有', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          net: {
            iface: '以太网',
            rx_mbps: null,
            tx_mbps: null,
            window_s: 0,
            rx_mb: 2914.6,
            tx_mb: 11.9,
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const tile = wrapper.findAll('.res-tile')[1]
    expect(tile.find('.res-tile-tag').text()).toBe('以太网')
    // 速率两行都是「—」，不能拿 0 顶上去
    expect(tile.findAll('.res-tile-row')[0].text()).toContain('—')
    expect(tile.findAll('.res-tile-row')[1].text()).toContain('—')
    // 累计量还是照实给，便于判断是刚起来还是跑了很久
    expect(wrapper.text()).toContain('收 2.8 GB · 发 11.9 MB')
    expect(wrapper.text()).toContain('首次采样')
    wrapper.unmount()
  })

  it('利用率主口径为「近 10 秒最高」：刚跑过显示 93%，不被瞬时 0% 误导，也不再多一行说明', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          gpu: {
            name: 'NVIDIA A100-PCIE-40GB',
            util_percent: 0,
            util_recent_max: 93,
            util_window_s: 10,
            mem_used_mb: 32983,
            mem_total_mb: 40960,
            source: 'nvidia-smi',
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const tile = wrapper.findAll('.res-tile')[0]
    const rows = tile.findAll('.res-tile-row').map((row) => row.text())
    expect(rows[0]).toContain('近 10 秒最高')
    expect(rows[0]).toContain('93%')
    // 不再把瞬时 0% 混进主值
    expect(rows[0]).not.toContain('0%（')
    // 最近 10 秒有负载 → 不需要「空闲」说明
    expect(tile.find('.res-tile-why').exists()).toBe(false)
    wrapper.unmount()
  })

  it('近 10 秒都没算过但显存被占着：主值 0% 并说明「显存常驻不代表在计算」', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          gpu: {
            name: 'NVIDIA A100-PCIE-40GB',
            util_percent: 0,
            util_recent_max: 0,
            util_window_s: 10,
            mem_used_mb: 32983,
            mem_total_mb: 40960,
            source: 'nvidia-smi',
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const tile = wrapper.findAll('.res-tile')[0]
    const utilRow = tile.findAll('.res-tile-row')[0].text()
    expect(utilRow).toContain('近 10 秒最高')
    expect(utilRow).toContain('0%')
    expect(tile.find('.res-tile-why').text()).toBe(
      '近 10 秒无计算任务；显存 32983 MB 是常驻占用（如已加载的模型）。',
    )
    wrapper.unmount()
  })

  it('两样都没采到：各给一句「为什么」，不出现任何编出来的 0', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    const wrapper = mountScreen()
    await flushPromises()

    const tiles = wrapper.findAll('.res-tile')
    expect(tiles).toHaveLength(2)
    // 结论是「未采集」，后面跟一句为什么；两块都不出数字行
    for (const tile of tiles) {
      expect(tile.find('.res-tile-tag').text()).toBe('未采集')
      expect(tile.find('.res-tile-row').exists()).toBe(false)
    }
    expect(tiles[0].find('.res-tile-why').text()).toContain('nvidia-smi')
    expect(tiles[1].find('.res-tile-why').text()).toContain('/proc/net/dev')
    // 没有速率就没有 MB/s：未采集不能伪装成「0 MB/s」
    expect(wrapper.text()).not.toContain('MB/s')
    wrapper.unmount()
  })
})

describe('资源屏：开关与动作', () => {
  it('切换上报开关立刻 PUT {enabled}，不等保存按钮', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    vi.mocked(updateResourceConfig).mockResolvedValue(makeView({ config: { enabled: true } }))

    const wrapper = mountScreen()
    await flushPromises()

    // 第一颗开关是「开启上报」，第二颗（表单里）是扩展监视
    const toggle = wrapper.findAllComponents(ElSwitch)[0]
    await toggle.vm.$emit('change', true)
    await flushPromises()

    expect(updateResourceConfig).toHaveBeenCalledTimes(1)
    // 只送这一个字段：后端「没给的字段不变」，多送会把用户正在改的表单一起提交
    expect(updateResourceConfig).toHaveBeenCalledWith({ enabled: true })
    expect(wrapper.text()).toContain('已开启')
    wrapper.unmount()
  })

  it('切开关只写服务端事实：不冲掉用户还没保存的表单内容', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    vi.mocked(updateResourceConfig).mockResolvedValue(makeView({ config: { enabled: true } }))

    const wrapper = mountScreen()
    await flushPromises()

    // 第二支 text input 是「本机角色」
    const role = wrapper.findAll('input[type="text"]')[1]
    await role.setValue('部署中枢-改过')

    await wrapper.findAllComponents(ElSwitch)[0].vm.$emit('change', true)
    await flushPromises()

    // 开关的回包会把 config 写回来；表单里没保存的内容必须原地不动
    expect((role.element as HTMLInputElement).value).toBe('部署中枢-改过')
    expect(wrapper.text()).toContain('已开启')
    wrapper.unmount()
  })

  it('保存只提交表单字段，令牌留空时不提交 token（= 不改）', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    vi.mocked(updateResourceConfig).mockResolvedValue(makeView())

    const wrapper = mountScreen()
    await flushPromises()

    const save = wrapper.findAll('button').find((item) => item.text().includes('保存'))
    expect(save).toBeTruthy()
    await save!.trigger('click')
    await flushPromises()

    const patch = vi.mocked(updateResourceConfig).mock.calls[0][0]
    expect(patch).toMatchObject({
      node_id: 'PC-DEV-01',
      role: '部署中枢',
      interval_s: 10,
      include_services: true,
    })
    expect('token' in patch).toBe(false)
    wrapper.unmount()
  })

  it('周期越界时不发请求，只提示范围', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    const wrapper = mountScreen()
    await flushPromises()

    const interval = wrapper.find('input[type="number"]')
    await interval.setValue('0')
    const save = wrapper.findAll('button').find((item) => item.text().includes('保存'))
    await save!.trigger('click')
    await flushPromises()

    expect(updateResourceConfig).not.toHaveBeenCalled()
    expect(ElMessage.warning).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('立即上报失败时把后端的 message 显示出来', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    vi.mocked(reportNow).mockRejectedValue(new ApiError(6010, '未配置服务令牌', 200))

    const wrapper = mountScreen()
    await flushPromises()

    const button = wrapper.findAll('button').find((item) => item.text().includes('立即上报'))
    expect(button).toBeTruthy()
    await button!.trigger('click')
    await flushPromises()

    expect(reportNow).toHaveBeenCalledTimes(1)
    expect(ElMessage.error).toHaveBeenCalled()
    const shown = String(vi.mocked(ElMessage.error).mock.calls[0][0])
    expect(shown).toContain('未配置服务令牌')
    wrapper.unmount()
  })
})

/**
 * 分区明细：主分区只代表清单所在的那块盘，整机还有 /mnt/data 这种十几 TB 的盘时，
 * 只报 365.6 GB 会让人以为整机就这么大。这里断言「各分区都上屏 + 合计 + 速率」。
 */
describe('资源屏：磁盘分区与 GPU 实例', () => {
  const PARTITIONS = [
    { mount: '/mnt/data', total_gb: 14029.5, used_gb: 0.5, used_percent: 0, device: '/dev/sda4' },
    { mount: '/', total_gb: 365.6, used_gb: 29, used_percent: 8, device: '/dev/sda3' },
    { mount: '/boot/efi', total_gb: 0.3, used_gb: 0, used_percent: 13, device: '/dev/sda1' },
    // 95% 用来验证分区条与三根 gauge 同一套阈值（90% 以上故障）
    { mount: '/data2', total_gb: 100, used_gb: 95, used_percent: 95, device: '/dev/sdb1' },
  ]

  it('各分区都上屏：GB/TB 按量级换算，并给出合计与读写速率', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          disk: {
            total_gb: 365.6,
            used_gb: 29,
            used_percent: 8,
            mount: '/',
            partitions: PARTITIONS,
            io: { read_mbps: 0, write_mbps: 0.05, window_s: 10.2 },
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const box = wrapper.find('[data-ui="res_partitions"]')
    expect(box.exists()).toBe(true)
    const rows = box.findAll('.res-partition')
    expect(rows).toHaveLength(4)
    // TB：14029.5 GB → 13.7 TB；GB 保持
    expect(rows[0].text()).toContain('/mnt/data')
    expect(rows[0].text()).toContain('0.5 GB / 13.7 TB')
    expect(rows[1].text()).toContain('29 GB / 365.6 GB')
    // 合计把四块加在一起（不是主分区那 365.6）
    expect(box.text()).toContain('合计 124.5 GB / 14.2 TB · 4 个分区')
    // 速率与分区明细相互独立：分区小节不渲染速率的话它也不能消失
    expect(wrapper.text()).toContain('读 0 · 写 0.05 MB/s')
    // 小分区被 1 位小数截成 0 时写「<0.1」，不谎报 0
    expect(rows[2].text()).toContain('<0.1 GB / 0.3 GB')
    // 95% 的那块与 gauge 同阈值：故障色
    expect(box.find('.res-partition-bar.is-fault').exists()).toBe(true)
    // 设备名进 title，便于和 lsblk 对照
    expect(rows[0].find('.res-partition-mount').attributes('title')).toContain('/dev/sda4')
    wrapper.unmount()
  })

  it('老采集端没有 partitions/io：明说没有明细，不拿主分区数字冒充全机', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.find('[data-ui="res_partitions"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('本机只报了主分区，没有分区明细')
    wrapper.unmount()
  })

  it('首次采样只有基线：速率说明下一轮才有，不写 0', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          disk: {
            total_gb: 365.6,
            used_gb: 29,
            used_percent: 8,
            mount: '/',
            partitions: PARTITIONS,
            io: { read_mbps: null, write_mbps: null, window_s: 0 },
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const box = wrapper.find('[data-ui="res_partitions"]')
    expect(wrapper.text()).toContain('首次采样只记了基线')
    expect(wrapper.text()).not.toContain('读 0 · 写 0 MB/s')
    wrapper.unmount()
  })

  it('MIG 切分实例逐个列出显存（整卡显存被切开了，只报总量看不出每实例）', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          gpu: {
            name: 'NVIDIA A100-PCIE-40GB',
            util_percent: null,
            mem_used_mb: 767,
            mem_total_mb: 40960,
            source: 'nvml',
            instances: [
              { name: '3g.20gb', used_mb: 106, total_mb: 20096, util_percent: null },
              { name: '2g.10gb', used_mb: 71, total_mb: 9984, util_percent: null },
            ],
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const tile = wrapper.findAll('.res-tile')[0]
    const rows = tile.findAll('.res-tile-row').map((row) => row.text())
    expect(rows[0]).toContain('利用率')
    expect(rows[0]).toContain('—')
    // MIG 下父卡显存含实例预留与开销，与实例合计不是同一个数：这一行报实例合计，别混两种定义
    expect(rows[1]).toContain('177 / 30080 MB（实例合计）')
    expect(rows[1]).not.toContain('767')
    expect(rows[2]).toContain('MIG 3g.20gb')
    expect(rows[2]).toContain('106 / 20096 MB')
    expect(rows[3]).toContain('MIG 2g.10gb')
    wrapper.unmount()
  })

  it('分区有多少显示多少：不截断成「另有 N 个」', async () => {
    const many = Array.from({ length: 9 }, (_, index) => ({
      mount: `D${index}:`,
      total_gb: 100 - index,
      used_gb: 10,
      used_percent: 10,
    }))
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          disk: { total_gb: 100, used_gb: 10, used_percent: 10, mount: 'D0:', partitions: many },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const box = wrapper.find('[data-ui="res_partitions"]')
    expect(box.findAll('.res-partition')).toHaveLength(9)
    expect(box.text()).not.toContain('另有')
    expect(box.text()).toContain('9 个分区')
    wrapper.unmount()
  })

  it('磁盘 gauge 用全机分区合计：14 TB 的数据盘要算进来，不再只看主分区', async () => {
    // 设备真实形态：主分区 / 365.6 GB，但整机还有 13.7 TB 的 /mnt/data。
    // gauge 报 4 个分区的合计（14.2 TB），不再把整机说成 365.6 GB；
    // 单块盘快满由上方「磁盘分区」逐条的阈值色承担。
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          disk: {
            total_gb: 365.6,
            used_gb: 29,
            used_percent: 8,
            mount: '/',
            partitions: PARTITIONS,
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    const gauge = wrapper.findAll('.res-gauge')[2]
    expect(gauge.find('.res-gauge-pct').text()).toBe('0.9%')
    expect(gauge.find('.res-gauge-detail').text()).toBe(
      '合计 4 个分区 · 已用 124.5 GB / 14.2 TB · 可用 14 TB',
    )
    // 全机口径下占用 0.9%：正常档（不再是主分区的 8%）
    expect(gauge.classes()).toContain('is-normal')
    wrapper.unmount()
  })

  it('分区表读不到但有计数器：读写速率仍显示，不被连带藏起来', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          disk: {
            total_gb: 100,
            used_gb: 1,
            used_percent: 1,
            partitions: [],
            io: { read_mbps: 1, write_mbps: 2, window_s: 9.5 },
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.find('[data-ui="res_partitions"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('读 1 · 写 2 MB/s（近 9.5 秒平均）')
    wrapper.unmount()
  })

  it('已用不足 0.1 GB 时写「<0.1 GB」，不显示 0', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          disk: {
            total_gb: 10,
            used_gb: 0.05,
            used_percent: 0,
            partitions: [{ mount: '/x', total_gb: 10, used_gb: 0.05, used_percent: 0 }],
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.find('[data-ui="res_partitions"]').text()).toContain('<0.1 GB / 10 GB')
    wrapper.unmount()
  })

  it('同一块盘挂两处：合计按设备去重，只算一次', async () => {
    vi.mocked(fetchResource).mockResolvedValue(
      makeView({
        payload: {
          disk: {
            total_gb: 500,
            used_gb: 20,
            used_percent: 4,
            partitions: [
              { mount: '/a', total_gb: 500, used_gb: 20, used_percent: 4, device: '/dev/sdz' },
              { mount: '/b', total_gb: 500, used_gb: 20, used_percent: 4, device: '/dev/sdz' },
            ],
          },
        },
      }),
    )
    const wrapper = mountScreen()
    await flushPromises()

    expect(wrapper.find('[data-ui="res_partitions"]').text()).toContain(
      '合计 20 GB / 500 GB · 1 个分区',
    )
    wrapper.unmount()
  })
})

/**
 * 「资源监控」设置 Tab：不走通用 settings 端点，直接复用原 `/api/resource*`；
 * 组件不传 view 时内部自取（设置 Tab 的用法）。
 */
describe('资源监控设置 Tab', () => {
  it('自取 GET /api/resource 渲染同一份配置表单，并显示落盘与端点说明', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    const wrapper = mount(Settings, { global: { plugins: [ElSwitch] } })
    await flushPromises()

    expect(fetchResource).toHaveBeenCalledTimes(1)
    const text = wrapper.text()
    expect(text).toContain('资源监控')
    expect(text).toContain('/api/resource')
    expect(text).toContain('config/resource-report.json')
    // 表单按服务端值回填（本机名称 / 角色）
    const inputs = wrapper.findAll('input[type="text"]')
    expect((inputs[0].element as HTMLInputElement).value).toBe('PC-DEV-01')
    expect((inputs[1].element as HTMLInputElement).value).toBe('部署中枢')
    wrapper.unmount()
  })

  it('设置 Tab 里切开关同样立刻 PUT {enabled}、保存时令牌留空不传 token', async () => {
    vi.mocked(fetchResource).mockResolvedValue(makeView())
    vi.mocked(updateResourceConfig).mockResolvedValue(makeView({ config: { enabled: true } }))
    const wrapper = mount(Settings, { global: { plugins: [ElSwitch] } })
    await flushPromises()

    await wrapper.findAllComponents(ElSwitch)[0].vm.$emit('change', true)
    await flushPromises()
    expect(updateResourceConfig).toHaveBeenLastCalledWith({ enabled: true })

    const save = wrapper.findAll('button').find((item) => item.text().includes('保存'))
    expect(save).toBeTruthy()
    await save!.trigger('click')
    await flushPromises()
    const patch = vi.mocked(updateResourceConfig).mock.calls.at(-1)![0]
    expect(patch).toMatchObject({ node_id: 'PC-DEV-01', role: '部署中枢', include_services: true })
    expect('token' in patch).toBe(false)
    wrapper.unmount()
  })
})
