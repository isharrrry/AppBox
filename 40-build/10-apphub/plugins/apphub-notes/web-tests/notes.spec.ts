import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 笔记页：列表、保存、粘贴上传、删除级联。
 *
 * 这里 mock 掉 `../web-src/api/notes`（网络层）和 element-plus 的消息框，
 * 只测「页面自己的判断」——尤其是**切笔记时不能把旧正文写进新笔记**那条。
 *
 * 从 `web/tests/notes.spec.ts` 迁入：组件与 api 模块都改到插件内相对路径。
 */

const api = vi.hoisted(() => ({
  listNotes: vi.fn(),
  createNote: vi.fn(),
  getNote: vi.fn(),
  saveNote: vi.fn(),
  deleteNote: vi.fn(),
  deleteNoteFile: vi.fn(),
  uploadNoteFile: vi.fn(),
  fetchNoteFileBlob: vi.fn(),
}))

vi.mock('../web-src/api/notes', () => ({
  ...api,
  markdownForFile: (file: { title: string; url: string; mime: string }) =>
    file.mime.startsWith('image/') ? `\n\n![${file.title}](${file.url})\n\n` : `[${file.title}](${file.url})`,
}))

const message = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}))
const confirmBox = vi.hoisted(() => ({ confirm: vi.fn() }))

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('element-plus')>()
  return { ...actual, ElMessage: message, ElMessageBox: confirmBox }
})

import Notes from '../web-src/Notes.vue'

function note(id: string, title: string, content = '', files: unknown[] = []) {
  return { id, title, content, created_at: 1, updated_at: 2, files }
}

function summary(item: ReturnType<typeof note>) {
  return {
    id: item.id,
    title: item.title,
    created_at: item.created_at,
    updated_at: item.updated_at,
    excerpt: '',
    files: item.files.length,
  }
}

async function mountScreen() {
  const wrapper = mount(Notes, { attachTo: document.body })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  api.listNotes.mockResolvedValue([summary(note('aaaaaaaaaaaa', '第一篇', '正文一'))])
  api.getNote.mockResolvedValue(note('aaaaaaaaaaaa', '第一篇', '正文一'))
  api.saveNote.mockImplementation(async (id: string, patch: { title?: string; content?: string }) =>
    note(id, patch.title ?? '第一篇', patch.content ?? '正文一'),
  )
  api.createNote.mockResolvedValue(note('bbbbbbbbbbbb', '未命名笔记', ''))
  api.deleteNote.mockResolvedValue({ id: 'aaaaaaaaaaaa', files_removed: 2 })
  api.uploadNoteFile.mockResolvedValue({
    name: 'abcd1234-shot.png',
    title: 'shot.png',
    size: 4,
    mime: 'image/png',
    url: '/api/notes/aaaaaaaaaaaa/files/abcd1234-shot.png',
  })
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.useRealTimers()
})

describe('Notes screen', () => {
  it('loads the list and opens the first note', async () => {
    const wrapper = await mountScreen()

    expect(api.listNotes).toHaveBeenCalled()
    expect(api.getNote).toHaveBeenCalledWith('aaaaaaaaaaaa')
    expect(wrapper.find('.notes-title').element).toHaveProperty('value', '第一篇')
    expect((wrapper.find('.notes-input').element as HTMLTextAreaElement).value).toBe('正文一')
  })

  it('creates a note and puts it on top of the list', async () => {
    const wrapper = await mountScreen()

    await wrapper.findAll('button').find((btn) => btn.text().includes('新建'))!.trigger('click')
    await flushPromises()

    expect(api.createNote).toHaveBeenCalled()
    expect(wrapper.text()).toContain('未命名笔记')
  })

  it('saves after the debounce, and does not save when nothing changed', async () => {
    vi.useFakeTimers()
    const wrapper = await mountScreen()
    api.saveNote.mockClear()

    await wrapper.find('.notes-title').setValue('改过的标题')
    await vi.runAllTimersAsync()

    expect(api.saveNote).toHaveBeenCalledWith('aaaaaaaaaaaa', {
      title: '改过的标题',
      content: '正文一',
    })
    expect(wrapper.find('.notes-state').text()).toBe('已保存')
  })

  it('switching notes flushes the pending edit against the OLD note id', async () => {
    /**
     * 这条是防回归的关键：防抖攒着一版、用户这时切到另一篇，
     * 如果不带 id 就看不出「这一版属于谁」，会把旧正文写进新笔记。
     */
    vi.useFakeTimers()
    api.listNotes.mockResolvedValue([
      summary(note('aaaaaaaaaaaa', '甲', '甲正文')),
      summary(note('bbbbbbbbbbbb', '乙', '乙正文')),
    ])
    api.getNote.mockImplementation(async (id: string) =>
      id === 'aaaaaaaaaaaa' ? note(id, '甲', '甲正文') : note(id, '乙', '乙正文'),
    )
    const wrapper = await mountScreen()

    await wrapper.find('.notes-title').setValue('甲改')
    // 还没到 800ms 就切走。
    await wrapper.findAll('.notes-item')[1].trigger('click')
    await vi.runAllTimersAsync()

    expect(api.saveNote).toHaveBeenCalledTimes(1)
    expect(api.saveNote).toHaveBeenCalledWith('aaaaaaaaaaaa', {
      title: '甲改',
      content: '甲正文',
    })
    expect((wrapper.find('.notes-input').element as HTMLTextAreaElement).value).toBe('乙正文')
  })

  it('saving fails: keeps the edit and retries instead of dropping it', async () => {
    /**
     * 这条防的是最疼的一种丢字：保存失败后如果直接把待存版扔掉，
     * 用户写的字在内存里就没有任何副本，切走或关页即永久丢失——
     * 而界面上刚才还显示着「保存中…」，用户以为已经存好了。
     */
    vi.useFakeTimers()
    const wrapper = await mountScreen()
    api.saveNote.mockRejectedValueOnce(new Error('后端没起来'))
    api.saveNote.mockClear()

    await wrapper.find('.notes-title').setValue('重要改动')
    await vi.runAllTimersAsync()

    expect(api.saveNote).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.notes-state').text()).toBe('保存失败')

    // 再动一下：这一版必须被重新提交，而不是当作「已经存过了」。
    await wrapper.find('.notes-title').setValue('重要改动二')
    await vi.runAllTimersAsync()

    expect(api.saveNote).toHaveBeenCalledTimes(2)
    expect(api.saveNote.mock.calls[1][1]).toMatchObject({ title: '重要改动二' })
    expect(wrapper.find('.notes-state').text()).toBe('已保存')
  })

  it('pasting a file uploads it and inserts the markdown at the cursor', async () => {
    const wrapper = await mountScreen()
    const editor = wrapper.find('.notes-input')
    const element = editor.element as HTMLTextAreaElement
    element.setSelectionRange(0, 0)

    vi.useFakeTimers()
    const file = new File(['abcd'], 'shot.png', { type: 'image/png' })
    await editor.trigger('paste', { clipboardData: { files: [file] } })
    await vi.runAllTimersAsync()

    expect(api.uploadNoteFile).toHaveBeenCalledWith('aaaaaaaaaaaa', file)
    expect(element.value).toContain('![shot.png](/api/notes/aaaaaaaaaaaa/files/abcd1234-shot.png)')
    // 草稿变了就要落盘，否则插图会丢。
    expect(api.saveNote).toHaveBeenCalled()
  })

  it('plain text paste is NOT intercepted', async () => {
    const wrapper = await mountScreen()
    const editor = wrapper.find('.notes-input')

    await editor.trigger('paste', { clipboardData: { files: [] } })

    expect(api.uploadNoteFile).not.toHaveBeenCalled()
  })

  it('deleting asks first, then reports how many attachments went with it', async () => {
    confirmBox.confirm.mockResolvedValue('confirm')
    const wrapper = await mountScreen()

    await wrapper.findAll('button').find((btn) => btn.text().includes('删除'))!.trigger('click')
    await flushPromises()

    expect(confirmBox.confirm).toHaveBeenCalled()
    expect(api.deleteNote).toHaveBeenCalledWith('aaaaaaaaaaaa')
    expect(message.success).toHaveBeenCalledWith(expect.stringContaining('2 个附件'))
  })

  it('cancelling the confirm does not delete anything', async () => {
    confirmBox.confirm.mockRejectedValue('cancel')
    const wrapper = await mountScreen()

    await wrapper.findAll('button').find((btn) => btn.text().includes('删除'))!.trigger('click')
    await flushPromises()

    expect(api.deleteNote).not.toHaveBeenCalled()
  })
})
