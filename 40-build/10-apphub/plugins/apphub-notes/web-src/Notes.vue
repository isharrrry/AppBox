<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Icon,
  PageHead,
  PLUGIN_CTX_KEY,
  formatRelative,
  type PluginCtx,
} from '@apphub/sdk'
import { NOTE_FILE_SRC, renderMarkdown } from './lib/markdown'
import {
  createNote,
  deleteNote,
  deleteNoteFile,
  fetchNoteFileBlob,
  getNote,
  listNotes,
  markdownForFile,
  saveNote,
  uploadNoteFile,
  type Note,
  type NoteFile,
  type NoteSummary,
} from './api/notes'

/* ------------------------------------------------------------ 插件偏好（可选） */

// 用 inject 而不是 usePluginCtx：组件也可能在单测里被直接 mount（没有 PluginView
// 提供的上下文），此时应当回退默认视图而不是抛错阻断整页。
const pluginCtx = inject(PLUGIN_CTX_KEY, null) as PluginCtx | null
const defaultView = ref<'list' | 'split'>('split')
const fontScale = ref(1)
let settingsOff: (() => void) | undefined

function applyPreferences(values: Record<string, unknown> | null | undefined): void {
  if (!values) return
  if (values.default_view === 'list' || values.default_view === 'split') {
    defaultView.value = values.default_view
  }
  const scale = Number(values.font_scale)
  if (Number.isFinite(scale)) {
    // 与 manifest schema 一致：0.8 ~ 1.5
    fontScale.value = Math.min(1.5, Math.max(0.8, scale))
  }
}

async function loadPreferences(): Promise<void> {
  if (!pluginCtx) return
  try {
    const snapshot = await pluginCtx.settings.get()
    applyPreferences(snapshot?.values)
    // 设置 Tab 保存后同步刷新本页（保存回调会广播 values）。
    settingsOff = pluginCtx.settings.onChange((values) => applyPreferences(values))
  } catch {
    // 设置读取失败不影响笔记主流程：保持默认视图与默认字号。
  }
}

/* ------------------------------------------------------------ 列表 */

const notes = ref<NoteSummary[]>([])
const keyword = ref('')
const busy = ref(false)

const filteredNotes = computed(() => {
  const word = keyword.value.trim().toLowerCase()
  if (!word) return notes.value
  return notes.value.filter(
    (item) =>
      item.title.toLowerCase().includes(word) || item.excerpt.toLowerCase().includes(word),
  )
})

async function reload(): Promise<void> {
  busy.value = true
  try {
    notes.value = await listNotes()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '读取笔记列表失败')
  } finally {
    busy.value = false
  }
}

/* ------------------------------------------------------------ 编辑与保存 */

const activeId = ref('')
const active = ref<Note | null>(null)
const draftTitle = ref('')
const draftContent = ref('')
const saving = ref<'idle' | 'saving' | 'saved' | 'error'>('idle')

const savingLabel = computed(
  () =>
    ({ idle: '', saving: '保存中…', saved: '已保存', error: '保存失败' })[saving.value],
)

let saveTimer: number | undefined
/** 攒着待保存的那一版。**必须带 id**：否则切笔记时会把旧正文写进新笔记。 */
let pending: { id: string; title: string; content: string } | null = null

function scheduleSave(): void {
  if (!active.value) return
  pending = { id: active.value.id, title: draftTitle.value, content: draftContent.value }
  if (saving.value !== 'saving') saving.value = 'idle'
  window.clearTimeout(saveTimer)
  // 800ms：打字时不要每键一次请求，但停手后要很快落盘。
  saveTimer = window.setTimeout(() => void flush(), 800)
}

async function flush(): Promise<void> {
  window.clearTimeout(saveTimer)
  const job = pending
  if (!job) return
  pending = null
  saving.value = 'saving'
  try {
    const saved = await saveNote(job.id, { title: job.title, content: job.content })
    saving.value = 'saved'
    // 只有还停在这篇上时才回填，避免把别篇的响应写进当前草稿。
    if (active.value?.id === saved.id) {
      active.value = saved
      // 回填标题会覆盖用户在「保存请求在途」这段时间里继续敲的字，
      // 所以只在没有更新的待存版本时才写。
      if (!pending) draftTitle.value = saved.title
    }
    const row = notes.value.find((item) => item.id === saved.id)
    if (row) {
      row.title = saved.title
      row.updated_at = saved.updated_at
    }
  } catch (error) {
    saving.value = 'error'
    // 失败了就把这一版**还回去**：否则用户写的字在内存里没有任何副本，
    // 一关页面或切走笔记就永久丢了（后端根本没拿到）。
    // 不要覆盖 `pending` 里已有的值——那是更晚的一版，比这一版新。
    if (!pending) pending = job
    ElMessage.error(error instanceof Error ? error.message : '保存失败')
  }
}

async function open(id: string): Promise<void> {
  if (id === activeId.value) return
  await flush()
  try {
    const note = await getNote(id)
    activeId.value = note.id
    active.value = note
    draftTitle.value = note.title
    draftContent.value = note.content
    saving.value = 'idle'
    revokeBlobs()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '打开笔记失败')
  }
}

async function startNew(): Promise<void> {
  await flush()
  try {
    const note = await createNote()
    notes.value = [toSummary(note), ...notes.value]
    activeId.value = note.id
    active.value = note
    draftTitle.value = note.title
    draftContent.value = ''
    saving.value = 'idle'
    await nextTick()
    editorEl.value?.focus()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '新建笔记失败')
  }
}

async function remove(note: Note | NoteSummary): Promise<void> {
  const attached = 'files' in note && typeof note.files === 'number' ? note.files : active.value?.files.length ?? 0
  const extra = attached ? `（含 ${attached} 个附件，会一起删除）` : ''
  try {
    await ElMessageBox.confirm(`删除「${note.title}」？${extra}`, '删除笔记', {
      confirmButtonText: '删除',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return // 用户取消
  }
  try {
    window.clearTimeout(saveTimer)
    pending = null
    const result = await deleteNote(note.id)
    notes.value = notes.value.filter((item) => item.id !== note.id)
    if (activeId.value === note.id) {
      activeId.value = ''
      active.value = null
      draftTitle.value = ''
      draftContent.value = ''
      revokeBlobs()
      // 删完自动落到下一篇，省一次点击。
      const next = notes.value[0]
      if (next) await open(next.id)
    }
    ElMessage.success(
      result.files_removed ? `已删除，含 ${result.files_removed} 个附件` : '已删除',
    )
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '删除笔记失败')
  }
}

function toSummary(note: Note): NoteSummary {
  return {
    id: note.id,
    title: note.title,
    created_at: note.created_at,
    updated_at: note.updated_at,
    excerpt: '',
    files: note.files.length,
  }
}

/* ------------------------------------------------------------ 附件 */

const editorEl = ref<HTMLTextAreaElement | null>(null)
const uploading = ref(0)

async function handleFiles(files: File[]): Promise<void> {
  const note = active.value
  if (!note || !files.length) return
  const noteId = note.id
  for (const file of files) {
    uploading.value += 1
    try {
      const stored = await uploadNoteFile(noteId, file)
      // 上传期间用户可能已经切到另一篇：此时绝不能把引用插进当前草稿，
      // 那会写进**另一篇笔记**并顺带自动保存（数据错乱，且很难察觉）。
      if (active.value?.id !== noteId) {
        ElMessage.warning(`${file.name} 已传到原来那篇笔记，但你已经切走了，没有插入引用`)
        continue
      }
      insertAtCursor(markdownForFile(stored))
      active.value.files.push(stored)
      const row = notes.value.find((item) => item.id === noteId)
      if (row) row.files += 1
    } catch (error) {
      ElMessage.error(error instanceof Error ? error.message : `上传 ${file.name} 失败`)
    } finally {
      uploading.value -= 1
    }
  }
}

/** 把一段文本插到光标的选区处，并把光标推到插入内容之后。 */
function insertAtCursor(text: string): void {
  const element = editorEl.value
  if (!element) {
    draftContent.value += text
    scheduleSave()
    return
  }
  const start = element.selectionStart ?? draftContent.value.length
  const end = element.selectionEnd ?? start
  draftContent.value = draftContent.value.slice(0, start) + text + draftContent.value.slice(end)
  scheduleSave()
  void nextTick(() => {
    const caret = start + text.length
    element.focus()
    element.setSelectionRange(caret, caret)
  })
}

/**
 * 粘贴：**只有带文件时才拦**。纯文本粘贴要让它照常进输入框，
 * 否则用户会以为「粘贴坏了」。
 */
async function onPaste(event: ClipboardEvent): Promise<void> {
  const files = Array.from(event.clipboardData?.files ?? [])
  if (!files.length) return
  event.preventDefault()
  await handleFiles(files)
}

async function onDrop(event: DragEvent): Promise<void> {
  const files = Array.from(event.dataTransfer?.files ?? [])
  if (!files.length) return
  event.preventDefault()
  await handleFiles(files)
}

async function removeFile(file: NoteFile): Promise<void> {
  const note = active.value
  if (!note) return
  try {
    await deleteNoteFile(note.id, file.name)
    note.files = note.files.filter((item) => item.name !== file.name)
    const row = notes.value.find((item) => item.id === note.id)
    if (row) row.files = Math.max(0, row.files - 1)
    ElMessage.success('附件已删除（正文里的引用要自己删一下）')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '删除附件失败')
  }
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

/* ------------------------------------------------------------ 预览 */

const previewEl = ref<HTMLElement | null>(null)
const rendered = computed(() => renderMarkdown(draftContent.value))
const bodyStyle = computed(() => ({ fontSize: `${(13 * fontScale.value).toFixed(2)}px` }))

/** 已经转成 blob 的地址，切笔记/重建预览时要逐个 revoke，否则内存一直涨。 */
const objectUrls = new Set<string>()

function revokeBlobs(): void {
  for (const url of objectUrls) URL.revokeObjectURL(url)
  objectUrls.clear()
}

/**
 * 把预览里的附件图片换成 blob URL。
 *
 * 直连后端 URL 的话必须把令牌拼在地址里（浏览器不会给 `<img>` 加自定义头），
 * 而令牌进 URL 会留在历史记录、截图和分享出去的链接里。这里用带令牌的
 * `fetch` 取二进制，再交给 blob URL 显示。
 */
async function hydrateAttachments(): Promise<void> {
  await nextTick()
  const root = previewEl.value
  if (!root) return
  for (const image of Array.from(root.querySelectorAll('img'))) {
    const src = image.getAttribute('src') ?? ''
    const match = src.match(NOTE_FILE_SRC)
    if (!match) continue
    try {
      const blob = await fetchNoteFileBlob(match[0])
      const objectUrl = URL.createObjectURL(blob)
      objectUrls.add(objectUrl)
      image.src = objectUrl
    } catch {
      // 附件被删了就留个断图，不值得打断整段预览。
    }
  }
}

let previewTimer: number | undefined
function refreshPreview(): void {
  window.clearTimeout(previewTimer)
  previewTimer = window.setTimeout(() => {
    revokeBlobs()
    void hydrateAttachments()
  }, 60)
}

/* ------------------------------------------------------------ 生命周期 */

onMounted(async () => {
  // 偏好读取不阻塞主流程：失败/慢都先用默认值把列表与笔记渲染出来。
  void loadPreferences()
  await reload()
  const first = notes.value[0]
  if (first) await open(first.id)
})

onBeforeUnmount(() => {
  window.clearTimeout(saveTimer)
  window.clearTimeout(previewTimer)
  settingsOff?.()
  revokeBlobs()
  // 离开页面时把没来得及落盘的改动补一次（不做 await：组件已在卸载）。
  void flush()
})

// 正文一变就重排预览（防抖），同时把附件图片换回 blob。
watch([rendered, () => activeId.value], refreshPreview)
// 视图从单栏切回分栏时，预览节点是新建的，需要重新挂一遍 blob 图片。
watch(defaultView, refreshPreview)
</script>

<template>
  <div class="page notes-page">
    <PageHead title="笔记" :sub="`本机笔记：Markdown 正文 + 附件（图片可直接粘贴），共 ${notes.length} 篇`">
      <template #actions>
        <button class="btn" type="button" :disabled="busy" @click="reload">
          <Icon name="refresh" /> 刷新
        </button>
        <button class="btn btn-primary" type="button" @click="startNew">
          <Icon name="plus" /> 新建
        </button>
      </template>
    </PageHead>

    <div class="notes-layout">
      <aside class="notes-list">
        <div class="notes-search">
          <Icon name="search" />
          <input v-model="keyword" class="input" type="search" placeholder="搜标题或正文" />
        </div>

        <p v-if="!filteredNotes.length" class="notes-hint">
          {{ notes.length ? '没有匹配的笔记。' : '还没有笔记，点右上角「新建」写第一篇。' }}
        </p>

        <ul v-else class="notes-items">
          <li
            v-for="item in filteredNotes"
            :key="item.id"
            :class="['notes-item', { 'is-active': item.id === activeId }]"
            @click="open(item.id)"
          >
            <div class="notes-item-head">
              <strong class="notes-item-title">{{ item.title }}</strong>
              <span v-if="item.files" class="notes-badge" :title="`${item.files} 个附件`">
                {{ item.files }}
              </span>
            </div>
            <p class="notes-item-excerpt">{{ item.excerpt || '（空笔记）' }}</p>
            <span class="notes-item-time">{{ formatRelative(item.updated_at) }}</span>
          </li>
        </ul>
      </aside>

      <section class="notes-editor">
        <template v-if="active">
          <header class="notes-editor-head">
            <input
              v-model="draftTitle"
              class="input notes-title"
              type="text"
              placeholder="标题"
              @input="scheduleSave"
            />
            <span :class="['notes-state', `is-${saving}`]">{{ savingLabel }}</span>
            <button
              class="btn notes-danger"
              type="button"
              title="删除这篇笔记（附件一起删）"
              @click="remove(active)"
            >
              <Icon name="x" /> 删除
            </button>
          </header>

          <div :class="['notes-panes', { 'is-single': defaultView === 'list' }]">
            <textarea
              ref="editorEl"
              v-model="draftContent"
              class="notes-input"
              :style="bodyStyle"
              spellcheck="false"
              placeholder="写 Markdown；可以直接粘贴截图、或把文件拖进来"
              @input="scheduleSave"
              @paste="onPaste"
              @drop="onDrop"
              @dragover.prevent
            />
            <div
              v-if="defaultView === 'split'"
              ref="previewEl"
              class="notes-preview"
              :style="bodyStyle"
              v-html="rendered"
            />
          </div>

          <footer class="notes-files">
            <span v-if="uploading" class="notes-hint">正在上传 {{ uploading }} 个附件…</span>
            <span v-else-if="!active.files.length" class="notes-hint">
              附件区为空：粘贴截图或拖文件进编辑区，会自动上传并插入引用。
            </span>
            <template v-else>
              <span class="notes-files-label">附件 {{ active.files.length }}</span>
              <span v-for="file in active.files" :key="file.name" class="notes-file">
                {{ file.title }} · {{ formatSize(file.size) }}
                <button class="notes-file-remove" type="button" title="删除这个附件" @click="removeFile(file)">
                  ×
                </button>
              </span>
            </template>
          </footer>
        </template>

        <p v-else class="notes-hint notes-hint-center">从左边选一篇，或新建一篇。</p>
      </section>
    </div>
  </div>
</template>

<style scoped>
.notes-layout {
  display: grid;
  grid-template-columns: minmax(220px, 300px) minmax(0, 1fr);
  gap: 12px;
  align-items: start;
  min-height: 0;
}

.notes-list,
.notes-editor {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 10px;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.notes-list {
  padding: 8px;
  max-height: calc(100vh - 190px);
}

.notes-search {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0 8px;
  border: 1px solid var(--line);
  border-radius: 8px;
  color: var(--ink-2);
  margin-bottom: 8px;
}

.notes-search .input {
  border: 0;
  background: transparent;
  padding: 6px 0;
  flex: 1;
  min-width: 0;
}

.notes-items {
  list-style: none;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  max-height: calc(100vh - 250px);
}

.notes-item {
  padding: 8px 10px;
  border-radius: 8px;
  cursor: pointer;
  border: 1px solid transparent;
}

.notes-item:hover {
  background: var(--surface-2, rgba(0, 0, 0, 0.03));
}

.notes-item.is-active {
  background: var(--accent-soft, rgba(29, 78, 216, 0.08));
  border-color: var(--accent, #1d4ed8);
}

.notes-item-head {
  display: flex;
  align-items: center;
  gap: 6px;
}

.notes-item-title {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.notes-badge {
  flex: none;
  font-size: 11px;
  padding: 0 6px;
  border-radius: 999px;
  background: var(--tag-bg, #dbeafe);
  color: var(--tag-ink, #1d4ed8);
}

.notes-item-excerpt {
  margin: 2px 0;
  font-size: 12px;
  color: var(--ink-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.notes-item-time {
  font-size: 11px;
  color: var(--ink-3, #6b7280);
}

.notes-editor {
  padding: 10px;
  gap: 8px;
  max-height: calc(100vh - 190px);
}

.notes-editor-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.notes-title {
  flex: 1;
  min-width: 0;
  font-size: 15px;
  font-weight: 600;
}

.notes-state {
  font-size: 12px;
  color: var(--ink-3, #6b7280);
  min-width: 52px;
  text-align: right;
}

.notes-state.is-saved {
  color: var(--ok, #15803d);
}

.notes-state.is-error {
  color: var(--danger, #b91c1c);
}

.notes-panes {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 8px;
  min-height: 0;
  flex: 1;
}

.notes-panes.is-single {
  grid-template-columns: minmax(0, 1fr);
}

.notes-input,
.notes-preview {
  min-height: 320px;
  height: calc(100vh - 380px);
  overflow: auto;
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 10px;
  font-size: 13px;
  line-height: 1.6;
}

.notes-input {
  resize: none;
  background: var(--surface);
  color: var(--ink);
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
}

.notes-preview {
  background: var(--surface-2, rgba(0, 0, 0, 0.02));
}

.notes-preview :deep(h1),
.notes-preview :deep(h2),
.notes-preview :deep(h3) {
  margin: 0.6em 0 0.4em;
  line-height: 1.3;
}

.notes-preview :deep(p) {
  margin: 0.5em 0;
}

.notes-preview :deep(img) {
  max-width: 100%;
  border-radius: 6px;
}

.notes-preview :deep(code) {
  background: rgba(127, 127, 127, 0.15);
  border-radius: 4px;
  padding: 0 4px;
  font-size: 12px;
}

.notes-preview :deep(pre) {
  background: rgba(127, 127, 127, 0.12);
  border-radius: 6px;
  padding: 8px;
  overflow-x: auto;
}

.notes-preview :deep(blockquote) {
  margin: 0.5em 0;
  padding-left: 10px;
  border-left: 3px solid var(--line);
  color: var(--ink-2);
}

.notes-preview :deep(table) {
  border-collapse: collapse;
}

.notes-preview :deep(th),
.notes-preview :deep(td) {
  border: 1px solid var(--line);
  padding: 4px 8px;
}

.notes-files {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--ink-2);
  max-height: 84px;
  overflow-y: auto;
}

.notes-files-label {
  font-weight: 600;
}

.notes-file {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border: 1px solid var(--line);
  border-radius: 999px;
}

.notes-file-remove {
  border: 0;
  background: transparent;
  cursor: pointer;
  color: var(--ink-3, #6b7280);
  font-size: 14px;
  line-height: 1;
  padding: 0;
}

.notes-file-remove:hover {
  color: var(--danger, #b91c1c);
}

.notes-hint {
  font-size: 12px;
  color: var(--ink-3, #6b7280);
  margin: 4px 0;
}

.notes-hint-center {
  margin: auto;
}

.notes-danger:hover {
  color: var(--danger, #b91c1c);
  border-color: var(--danger, #b91c1c);
}

@media (max-width: 980px) {
  .notes-layout {
    grid-template-columns: 1fr;
  }

  .notes-panes {
    grid-template-columns: 1fr;
  }

  .notes-input,
  .notes-preview {
    height: 260px;
  }
}
</style>
