import { describe, expect, it } from 'vitest'
import type { Service } from '../web-src/api/services'
import {
  canRestart,
  canStart,
  canStop,
  canSwitchMode,
  eventLabel,
  eventTone,
  groupCanStart,
  groupCanStop,
  groupServices,
  isWatching,
  statusLabel,
  statusTone,
  watchView,
} from '../web-src/lib/status'
import { formatClock, formatPorts, formatRelative, formatUptime } from '@apphub/sdk'

/** 造一个字段齐全的条目：契约字段一个不少，缺字段的用例会掩盖「后端加了字段前端没接」。 */
function makeService(patch: Partial<Service> = {}): Service {
  return {
    id: 'demo-web',
    label: '示例服务',
    group: '示例分组',
    note: '备注',
    mode: 'server',
    mode_label: '浏览器宿主（Demo.Server）',
    default_mode: 'server',
    modes: [],
    status: 'stopped',
    pid: null,
    started_at: null,
    stopped_at: null,
    exit_code: null,
    last_error: '',
    starts: 0,
    failures: 0,
    watchdog: false,
    watch_suppressed: false,
    interval_s: 5,
    startup_timeout_s: 150,
    last_watch_at: null,
    last_watch_reason: '',
    listen: [],
    ready: false,
    ...patch,
  }
}

describe('lib/status：状态到 tone / label', () => {
  it('running 是唯一给正常色的状态', () => {
    expect(statusTone('running')).toBe('normal')
    expect(statusLabel('running')).toBe('运行中')
  })

  it('starting / stopping 都是告警色：它们已经有进程在手', () => {
    expect(statusTone('starting')).toBe('warn')
    expect(statusTone('stopping')).toBe('warn')
    expect(statusLabel('starting')).toBe('启动中')
  })

  it('failed 是故障色、stopped 是离线色', () => {
    expect(statusTone('failed')).toBe('fault')
    expect(statusTone('stopped')).toBe('off')
    expect(statusLabel('stopped')).toBe('未运行')
  })

  it('后端将来多给一个状态时原样显示，不冒出一个白块', () => {
    expect(statusTone('restarting')).toBe('plain')
    expect(statusLabel('restarting')).toBe('restarting')
  })

  it('动作可用性按状态与进程判断', () => {
    expect(canStart(makeService({ status: 'stopped' }))).toBe(true)
    expect(canStart(makeService({ status: 'failed' }))).toBe(true)
    expect(canStart(makeService({ status: 'running' }))).toBe(false)
    // 失败但进程还挂着的条目必须能停掉
    expect(canStop(makeService({ status: 'failed', pid: 4242 }))).toBe(true)
    expect(canStop(makeService({ status: 'stopped', pid: null }))).toBe(false)
    expect(canRestart(makeService({ status: 'starting' }))).toBe(false)
    expect(canSwitchMode(makeService({ status: 'running' }))).toBe(false)
    expect(canSwitchMode(makeService({ status: 'stopped' }))).toBe(true)
  })

  it('整组动作的可用性：组内还有一条能起 / 该停，按钮才不该是禁用的', () => {
    const running = [makeService({ status: 'running' }), makeService({ status: 'starting' })]
    const mixed = [makeService({ status: 'running' }), makeService({ status: 'failed' })]
    const idle = [makeService({ status: 'stopped' }), makeService({ status: 'stopped' })]

    // 全组在跑或在起：没有可起的，但有该停的
    expect(groupCanStart(running)).toBe(false)
    expect(groupCanStop(running)).toBe(true)
    // failed 与 stopped 一样算「可以起」——与单条目 canStart 同一条判据
    expect(groupCanStart(mixed)).toBe(true)
    expect(groupCanStop(mixed)).toBe(true)
    // 全组都停着：正好反过来
    expect(groupCanStart(idle)).toBe(true)
    expect(groupCanStop(idle)).toBe(false)
    expect(groupCanStart([])).toBe(false)
    expect(groupCanStop([])).toBe(false)
  })

  it('值守三态要把「开着但还没拉起」与「真的在值守」分开', () => {
    expect(watchView(makeService({ watchdog: false }))).toMatchObject({ tone: 'plain', text: '值守未开' })
    expect(watchView(makeService({ watchdog: true, status: 'stopped' }))).toMatchObject({
      tone: 'warn',
      text: '值守中·待拉起',
    })
    expect(watchView(makeService({ watchdog: true, status: 'running' }))).toMatchObject({
      tone: 'normal',
      text: '值守中',
    })
    expect(watchView(makeService({ watchdog: true, status: 'failed', interval_s: 7 })).hint).toContain('7s')
  })

  it('手动停止压住看门狗：开关仍是开，但必须显示「已暂停」而不是「值守中」', () => {
    // 这正是后端 watch_suppressed 的场景：用户点了停止，没关值守开关。
    const paused = watchView(makeService({ watchdog: true, watch_suppressed: true, status: 'stopped' }))
    expect(paused).toMatchObject({ tone: 'warn', text: '值守已暂停（手动停止）' })
    expect(paused.hint).toContain('不会自动拉起')

    // 抑制优先于「待拉起」：状态是 stopped 时也不能说成「下一轮会拉起」。
    expect(watchView(makeService({ watchdog: true, watch_suppressed: true, status: 'failed' })).text).toBe(
      '值守已暂停（手动停止）',
    )
    // 压住标记只在开关开着时才有意义；开关关掉就是「未开」，不是「暂停」。
    expect(watchView(makeService({ watchdog: false, watch_suppressed: true })).text).toBe('值守未开')
  })

  it('接续进程未就绪也压住了看门狗，但原因不是「手动停止」', () => {
    // 后端对 adopted 的启动超时只转 failed 并暂停值守（那种进程不许杀）。
    // 若这里仍写「手动停止」，等于把「系统替你暂停了」说成「你自己停的」。
    const view = watchView(
      makeService({ watchdog: true, watch_suppressed: true, status: 'failed', adopted: true }),
    )
    expect(view).toMatchObject({ tone: 'warn', text: '值守已暂停（接续进程未就绪）' })
    expect(view.hint).toContain('重启前拉起')

    // 同一个暂停标记，没有 adopted 时才是手动停止。
    expect(watchView(makeService({ watchdog: true, watch_suppressed: true, status: 'failed' })).text).toBe(
      '值守已暂停（手动停止）',
    )
  })

  it('是否在真值守：开关开着且没被压住才算', () => {
    expect(isWatching(makeService({ watchdog: true, watch_suppressed: false }))).toBe(true)
    expect(isWatching(makeService({ watchdog: true, watch_suppressed: true }))).toBe(false)
    expect(isWatching(makeService({ watchdog: false, watch_suppressed: false }))).toBe(false)
  })

  it('事件类型映射成中文标签与状态色', () => {
    expect(eventTone('error')).toBe('fault')
    expect(eventLabel('error')).toBe('错误')
    expect(eventTone('watchdog')).toBe('warn')
    expect(eventLabel('ready')).toBe('就绪')
    expect(eventLabel('somethingNew')).toBe('somethingNew')
  })

  it('分组按清单首次出现顺序，不打乱作者的意图', () => {
    const groups = groupServices([
      makeService({ id: 'a', group: '示例分组' }),
      makeService({ id: 'b', group: '任务分组' }),
      makeService({ id: 'c', group: '示例分组' }),
      makeService({ id: 'd', group: '' }),
    ])
    expect(groups.map((item) => item.name)).toEqual(['示例分组', '任务分组', '未分组'])
    expect(groups[0].items.map((item) => item.id)).toEqual(['a', 'c'])
  })
})
