import { describe, expect, it } from 'vitest'
import { formatClock, formatPorts, formatRelative, formatUptime } from '@/lib/format'

describe('lib/format：时刻 / 时长 / 端口', () => {
  it('时刻按本机时区补零', () => {
    const at = new Date(2026, 10, 20, 9, 5, 7).getTime() / 1000
    expect(formatClock(at)).toBe('2026-11-20 09:05:07')
    expect(formatClock(null)).toBe('—')
    expect(formatClock(Number.NaN)).toBe('—')
  })

  it('时长分档：秒 / 分 / 小时 / 天', () => {
    expect(formatUptime(45)).toBe('45 秒')
    expect(formatUptime(90)).toBe('1 分 30 秒')
    expect(formatUptime(120)).toBe('2 分')
    expect(formatUptime(3600)).toBe('1 小时')
    expect(formatUptime(3900)).toBe('1 小时 5 分')
    expect(formatUptime(93600)).toBe('1 天 2 小时')
    expect(formatUptime(-1)).toBe('—')
  })

  it('相对时间以传入的 now 为基准（同屏十几行共用一个基准）', () => {
    const now = 1800000000
    expect(formatRelative(now, now)).toBe('刚刚')
    expect(formatRelative(now - 5, now)).toBe('5 秒前')
    expect(formatRelative(now - 90, now)).toBe('1 分前')
    expect(formatRelative(now - 7200, now)).toBe('2 小时前')
    expect(formatRelative(now - 86400 * 3, now)).toBe('3 天前')
    expect(formatRelative(null, now)).toBe('—')
  })

  it('端口串：空数组是「端口不自定」而不是空白', () => {
    expect(formatPorts([])).toBe('端口不自定')
    expect(formatPorts([5085])).toBe('5085')
    expect(formatPorts([5085, 5087])).toBe('5085 · 5087')
  })
})
