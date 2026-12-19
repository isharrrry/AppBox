import { Marked } from 'marked'

/**
 * 笔记里的 Markdown 渲染。
 *
 * **只渲染、不执行**：笔记内容最终是用户自己写的，但它会被贴来贴去（截图里的
 * 文本、别人发给你的段落），所以一律按「不可信输入」处理：
 * - 原生 HTML 转义显示，不让 `<script>` / `onclick` 生效；
 * - 链接与图片只放行 `http(s)` / `mailto` / 锚点 / 相对路径，`javascript:` 与
 *   `data:text/html` 直接丢弃。
 *
 * 不引 DOMPurify：它要额外一个依赖，而这里只要「白名单渲染器」就够——
 * 所有输出都是我们自己拼的标签，没有透传进来的 HTML。
 *
 * 注意：`marked` 不放进壳的共享运行时，而是作为本插件自己的依赖打进插件 bundle
 * （§4.8：单插件专用库直接打包，壳不再背 markdown 体积）。
 */

const ALLOWED_HREF = /^(?:https?:\/\/|mailto:|#|\/(?!\/)|\.{0,2}\/)/i
const DATA_IMAGE = /^data:image\/(?:png|jpe?g|gif|webp);base64,[a-z0-9+/=\s]+$/i

export function escapeHtml(text: string): string {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

/** 链接地址白名单；丢掉的一律返回空串（渲染侧据此降级成纯文本）。 */
export function safeHref(raw: string, options: { allowDataImage?: boolean } = {}): string {
  const href = String(raw ?? '').trim()
  if (!href) return ''
  // 反斜杠在浏览器眼里等于斜杠（WHATWG 规范）：`/\evil.com` 会被解析成
  // `http://evil.com/`，纯字符串比较 `//` 挡不住。所以先归一化再判。
  const normalized = href.replace(/\\/g, '/')
  // 协议相对地址（`//evil.com/x`）绕过了 scheme 检查，单独挡掉。
  if (normalized.startsWith('//')) return ''
  if (options.allowDataImage && DATA_IMAGE.test(href)) return href
  return ALLOWED_HREF.test(normalized) ? href : ''
}

const marked = new Marked({
  gfm: true,
  breaks: true,
  renderer: {
    // 原生 HTML 不直出：转义后当普通文字显示。
    html({ text }) {
      return escapeHtml(text)
    },
    link({ href, title, tokens }) {
      const safe = safeHref(href)
      const label = this.parser.parseInline(tokens)
      // 不安全的目标只留文字，不给可点的壳。
      if (!safe) return label
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : ''
      return `<a href="${escapeHtml(safe)}"${titleAttr} target="_blank" rel="noreferrer noopener">${label}</a>`
    },
    image({ href, title, text }) {
      const safe = safeHref(href, { allowDataImage: true })
      if (!safe) return escapeHtml(text || href)
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : ''
      return `<img src="${escapeHtml(safe)}" alt="${escapeHtml(text || '')}"${titleAttr} loading="lazy" />`
    },
  },
})

/** Markdown → HTML。同步返回；空输入给空串。 */
export function renderMarkdown(source: string): string {
  const text = String(source ?? '')
  if (!text.trim()) return ''
  return marked.parse(text, { async: false }) as string
}

/** 笔记里的附件在 md 里以 `/api/notes/<id>/files/<name>` 引用（见 `notes.ts`）。 */
export const NOTE_FILE_SRC = /\/api\/notes\/([0-9a-f]{12})\/files\/([^\s)?"']+)/i
