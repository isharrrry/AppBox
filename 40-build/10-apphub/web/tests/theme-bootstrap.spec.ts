import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

/**
 * 壳入口页的首帧约定（主题三态本身随 apphub-theme 插件迁出，这里只守壳的 index.html）：
 * - 主题脚本必须在 <body> 之前用同一个键落 data-theme，避免深色用户先闪一帧白；
 * - 兼容旧键 `as.deployhub.theme`，但新键仍是 `as.apphub.theme`；
 * - 局域网 http 访问没有 secure context 时补 `crypto.randomUUID`；
 * - 内置 favicon 是内联 SVG data URI（# 必须转义成 %23）。
 */

const html = readFileSync(resolve(process.cwd(), 'index.html'), 'utf8')

describe('index.html：首帧主题与浏览器兼容', () => {
  it('首帧内联主题脚本先于 <body> 落 data-theme，键名兼容旧名并跟随系统深色', () => {
    expect(html).toContain('as.apphub.theme')
    expect(html).toContain('as.deployhub.theme')
    expect(html).toContain('(prefers-color-scheme: dark)')
    expect(html).toContain('document.documentElement.dataset.theme')
    expect(html.indexOf('as.apphub.theme')).toBeLessThan(html.indexOf('<body'))
  })

  it('没有 crypto.randomUUID 时用 getRandomValues 补齐 UUID v4', () => {
    expect(html).toContain('randomUUID')
    expect(html).toContain('getRandomValues')
    expect(html).toContain('Uint8Array')
    expect(html.indexOf('randomUUID')).toBeLessThan(html.indexOf('<body'))
  })

  it('内置 favicon 是内联 SVG data URI，# 已转义避免被当成锚点截断', () => {
    expect(html).toContain('<title>部署中枢</title>')
    expect(html).toContain('rel="icon"')
    expect(html).toContain('type="image/svg+xml"')
    expect(html).toContain('href="data:image/svg+xml,')
    expect(html).not.toMatch(/href="data:image\/svg\+xml,[^"]*#[0-9a-f]{3,6}/i)
  })
})
