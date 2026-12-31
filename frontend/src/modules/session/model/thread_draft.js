/**
 * 对话输入框草稿的本地存储与线程切换管理。
 *
 * 草稿按账号和线程 ID 保存在 localStorage 中，刷新页面后仍可还原；
 * 新建但尚未创建线程的对话使用 DRAFT_THREAD_ID 作为临时标识，
 * 线程创建成功后由调用方清理临时草稿（内容已随消息发送）。
 */

const LEGACY_KEY_PREFIX = 'yuxi:thread-input-draft:'
const STORAGE_KEY_PREFIX = 'yuxi:v2:thread-input-draft:'

// 新建对话尚未取得线程 ID 时的草稿标识
export const DRAFT_THREAD_ID = '__draft__'

/**
 * 创建基于 localStorage 的线程草稿存储。
 *
 * @param {string|number|null} userId 已认证账号，未确认身份时不读写，也不恢复旧版无主草稿
 * @param {Storage} storage 可注入的存储实现，默认使用全局 localStorage
 */
export const createThreadDraftStore = (userId, storage = globalThis.localStorage) => {
  const keyOf = (threadId) => `${STORAGE_KEY_PREFIX}${encodeURIComponent(userId)}:${threadId}`

  return {
    read(threadId) {
      if (!userId) return ''
      try {
        storage.removeItem(`${LEGACY_KEY_PREFIX}${threadId}`)
        return storage.getItem(keyOf(threadId)) || ''
      } catch {
        return ''
      }
    },
    // 空草稿直接清除对应缓存，避免无效条目持续累积
    write(threadId, text) {
      if (!userId) return
      try {
        if (text) {
          storage.setItem(keyOf(threadId), text)
        } else {
          storage.removeItem(keyOf(threadId))
        }
      } catch {
        // 隐私模式或配额满时写入失败，草稿降级为仅会话内有效，不影响输入
      }
    },
    remove(threadId) {
      if (!userId) return
      try {
        storage.removeItem(keyOf(threadId))
      } catch {
        // 同上，删除失败无需处理
      }
    }
  }
}

/**
 * 创建绑定当前输入框的草稿会话，负责草稿与线程的对应关系。
 *
 * 只缓存本视图编辑过的文字。恢复输入框也会触发同步侦听，不能把它当作编辑写回。
 *
 * @param {ReturnType<typeof createThreadDraftStore>} store 草稿存储
 * @param {string} initialThreadId 初始化时所在的线程 ID，可为空
 */
export const createThreadDraftSession = (store, initialThreadId = '') => {
  let draftKey = initialThreadId || DRAFT_THREAD_ID
  let text = store.read(draftKey)
  const edits = new Map()

  function saveInput(next) {
    if (next === text) return
    if (next) {
      edits.set(draftKey, next)
      store.write(draftKey, next)
    } else {
      edits.delete(draftKey)
      if (store.read(draftKey) === text) store.remove(draftKey)
    }
    text = next
  }

  return {
    get text() { return text },
    saveInput,
    switchThread(threadId, currentText) {
      saveInput(currentText)
      draftKey = threadId || DRAFT_THREAD_ID
      text = edits.get(draftKey) ?? store.read(draftKey)
      return text
    },
    // 回执可能晚于另一页的编辑，只清理由本页保存的那份文字。
    clearDraftThread() {
      const saved = edits.get(DRAFT_THREAD_ID)
      edits.delete(DRAFT_THREAD_ID)
      if (saved && store.read(DRAFT_THREAD_ID) === saved) store.remove(DRAFT_THREAD_ID)
    }
  }
}
