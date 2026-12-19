import { describe, expect, it } from 'vitest'

import { escapeHtml, renderMarkdown, safeHref } from '../web-src/lib/markdown'

/**
 * 笔记正文是「不可信输入」：它可能是从别处贴来的。
 * 这些用例盯的就是「渲染但不执行」这条线。
 *
 * 从 `web/tests/markdown.spec.ts` 迁入：被测函数与 `marked` 依赖都随笔记插件走。
 */
describe('renderMarkdown', () => {
  it('basic markdown becomes tags', () => {
    const html = renderMarkdown('# 标题\n\n- 一\n- 二\n')
    expect(html).toContain('<h1')
    expect(html).toContain('标题')
    expect(html).toContain('<li>一</li>')
  })

  it('raw html is escaped, never executed', () => {
    const html = renderMarkdown('<script>alert(1)</script>\n\n<img src=x onerror="alert(2)">')
    expect(html).not.toContain('<script>')
    expect(html).not.toContain('onerror="alert')
    expect(html).toContain('&lt;script&gt;')
  })

  it('dropped inline html keeps the text visible', () => {
    const html = renderMarkdown('前后 <b>中间</b> 之后')
    expect(html).not.toContain('<b>')
    expect(html).toContain('&lt;b&gt;')
    expect(html).toContain('中间')
  })

  it('javascript: links degrade to plain text', () => {
    const html = renderMarkdown('[点我](javascript:alert(1))')
    expect(html).not.toContain('javascript:')
    expect(html).not.toContain('<a ')
    expect(html).toContain('点我')
  })

  it('data:text/html links are dropped too', () => {
    const html = renderMarkdown('[x](data:text/html;base64,PHNjcmlwdD4=)')
    expect(html).not.toContain('data:text/html')
  })

  it('protocol-relative links are dropped', () => {
    const html = renderMarkdown('[x](//evil.example.com/a)')
    expect(html).not.toContain('//evil.example.com')
  })

  it('backslash-smuggled external links are dropped too', () => {
    /**
     * 浏览器按 WHATWG 规范把 `\` 当 `/`：`/\evil.com` 会被解析成
     * `http://evil.com/`。纯字符串比 `//` 挡不住，必须先归一化再判。
     *
     * 注意只有「斜杠 + 反斜杠」这一种才有害：单个 `\` 开头在浏览器里
     * 就是本站路径（等价于 `/evil.com`），不构成外部跳转。
     */
    expect(renderMarkdown('[x](/\\evil.example.com)')).not.toContain('<a ')
  })

  it('http links are kept and opened safely', () => {
    const html = renderMarkdown('[官网](https://example.com/a)')
    expect(html).toContain('href="https://example.com/a"')
    expect(html).toContain('rel="noreferrer noopener"')
  })

  it('attachment links (relative path) survive', () => {
    const html = renderMarkdown('![图](/api/notes/0123456789ab/files/abcd-1.png)')
    expect(html).toContain('src="/api/notes/0123456789ab/files/abcd-1.png"')
  })

  it('javascript: inside an image is not rendered as src', () => {
    const html = renderMarkdown('![x](javascript:alert(1))')
    expect(html).not.toContain('javascript:')
    expect(html).not.toContain('<img')
  })

  it('data:image is allowed for pasted inline pictures', () => {
    const html = renderMarkdown('![x](data:image/png;base64,iVBORw0KGgo=)')
    expect(html).toContain('src="data:image/png;base64,iVBORw0KGgo="')
  })

  it('empty source renders empty', () => {
    expect(renderMarkdown('')).toBe('')
    expect(renderMarkdown('   \n  ')).toBe('')
  })
})

describe('safeHref', () => {
  it.each([
    ['https://a.example/x', 'https://a.example/x'],
    ['http://a.example', 'http://a.example'],
    ['mailto:a@b.c', 'mailto:a@b.c'],
    ['#section', '#section'],
    ['/api/notes/0123456789ab/files/x.png', '/api/notes/0123456789ab/files/x.png'],
    ['./local.md', './local.md'],
  ])('keeps %s', (input, expected) => {
    expect(safeHref(input)).toBe(expected)
  })

  it.each([
    ['javascript:alert(1)'],
    ['JavaScript:alert(1)'],
    ['data:text/html;base64,PHNjcmlwdD4='],
    ['//evil.example/x'],
    ['file:///etc/passwd'],
    ['  '],
  ])('rejects %s', (input) => {
    expect(safeHref(input)).toBe('')
  })

  it('only base64 image data URIs are allowed when opted in', () => {
    expect(safeHref('data:image/png;base64,iVBORw0KGgo=', { allowDataImage: true })).not.toBe('')
    expect(safeHref('data:text/html;base64,PHNjcmlwdD4=', { allowDataImage: true })).toBe('')
  })
})

describe('escapeHtml', () => {
  it('escapes the five dangerous characters', () => {
    expect(escapeHtml(`<>&"'`)).toBe('&lt;&gt;&amp;&quot;&#39;')
  })
})
