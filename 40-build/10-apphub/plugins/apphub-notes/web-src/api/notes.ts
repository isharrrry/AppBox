import { getToken, request, toUrl } from '@apphub/sdk'

/**
 * 笔记接口的类型化封装。
 *
 * 契约来自插件后端 `apphub_notes_lib/http.py`（挂在 `/api/notes` 槽前缀下）：
 * - 元数据与正文走统一信封（`request`）；
 * - **附件上传不走 `request`**：它强制 JSON，而这里要发原始字节。文件名放在
 *   `X-Filename` 里并且**必须先 `encodeURIComponent`**——HTTP 头只能放 ASCII，
 *   中文名直接塞会被客户端拒掉（后端对应地 `unquote` 解回来）。
 */

export interface NoteFile {
  /** 落盘名（带随机前缀，唯一）。 */
  name: string
  /** 展示名（用户原来的文件名）。 */
  title: string
  size: number
  mime: string
  /** 后端给的相对地址；带令牌取二进制要走 `fetchFileBlob`。 */
  url: string
}

export interface NoteSummary {
  id: string
  title: string
  created_at: number
  updated_at: number
  excerpt: string
  /** 附件个数（列表上显示，不必再拉一遍详情）。 */
  files: number
}

export interface Note {
  id: string
  title: string
  content: string
  created_at: number
  updated_at: number
  files: NoteFile[]
}

export async function listNotes(): Promise<NoteSummary[]> {
  const data = await request<{ notes: NoteSummary[] }>('/api/notes')
  return data.notes ?? []
}

export async function createNote(title = ''): Promise<Note> {
  const data = await request<{ note: Note }>('/api/notes', { method: 'POST', body: { title } })
  return data.note
}

export async function getNote(id: string): Promise<Note> {
  const data = await request<{ note: Note }>(`/api/notes/${id}`)
  return data.note
}

export async function saveNote(
  id: string,
  patch: { title?: string; content?: string },
): Promise<Note> {
  const data = await request<{ note: Note }>(`/api/notes/${id}`, { method: 'PUT', body: patch })
  return data.note
}

export async function deleteNote(id: string): Promise<{ id: string; files_removed: number }> {
  return request<{ id: string; files_removed: number }>(`/api/notes/${id}`, { method: 'DELETE' })
}

export async function deleteNoteFile(id: string, name: string): Promise<void> {
  await request(`/api/notes/${id}/files/${encodeURIComponent(name)}`, { method: 'DELETE' })
}

function uploadUrl(id: string): string {
  return toUrl(`/api/notes/${id}/files`)
}

/** 上传一个附件（粘贴的截图、拖进来的文件）。 */
export async function uploadNoteFile(id: string, file: File): Promise<NoteFile> {
  const headers: Record<string, string> = {
    // 头里只能放 ASCII，所以这里编码、后端 unquote。
    'X-Filename': encodeURIComponent(file.name || 'file'),
    'Content-Type': 'application/octet-stream',
  }
  const token = getToken()
  if (token) headers['X-AppHub-Token'] = token

  const response = await fetch(uploadUrl(id), { method: 'POST', headers, body: file })
  const payload = await response.json().catch(() => null)
  if (!payload || typeof payload !== 'object' || !('code' in payload)) {
    throw new Error(`上传失败（HTTP ${response.status}）`)
  }
  if (payload.code !== 0) throw new Error(payload.message || `上传失败（${payload.code}）`)
  return (payload as { data: { file: NoteFile } }).data.file
}

/**
 * 取附件二进制。
 *
 * 为什么不用 `<img src>` 直接指向后端：那样必须把令牌放进 URL（浏览器不会给
 * `<img>` 加自定义请求头），而 URL 会进历史记录、截图和随手分享的链接。
 * 这里用 `fetch` 带上令牌，再由调用方转成 blob URL。
 */
export async function fetchNoteFileBlob(url: string): Promise<Blob> {
  const headers: Record<string, string> = {}
  const token = getToken()
  if (token) headers['X-AppHub-Token'] = token
  const response = await fetch(toUrl(url), { headers })
  if (!response.ok) throw new Error(`读取附件失败（HTTP ${response.status}）`)
  return response.blob()
}

/** 附件在 Markdown 里的引用写法。 */
export function markdownForFile(file: NoteFile): string {
  const label = file.title || file.name
  if (file.mime.startsWith('image/')) return `\n\n![${label}](${file.url})\n\n`
  return `\n\n[${label}](${file.url})\n\n`
}
