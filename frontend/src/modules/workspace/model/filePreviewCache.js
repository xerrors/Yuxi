const MAX_READY_PREVIEWS = 12

/** 个人空间与不同会话中的同名文件各用一个缓存键。 */
export const filePreviewCacheKey = (path, threadId) => `${threadId}:${path}`

/** 同一文件共享一次读取。等待期间文件被关闭或刷新时，旧请求返回 null。 */
export async function readFilePreview(cache, key, load, getActiveKey) {
  const entry = cache.get(key) ?? startPreviewLoad(cache, key, load, getActiveKey)
  if (entry.status === 'ready') {
    entry.lastAccessed = Date.now()
    return entry.file
  }

  await entry.promise
  return cache.get(key) === entry ? entry.file : null
}

/** 刷新时只清理指定空间，结束会话时清空全部预览。 */
export function releaseFilePreviewCache(cache, scope = null) {
  for (const key of cache.keys()) {
    if (scope === null || key.startsWith(`${scope}:`)) releaseFilePreviewCacheEntry(cache, key)
  }
}

/** 就绪文件的 URL 由缓存释放，读取中的文件由原请求负责释放。 */
export function releaseFilePreviewCacheEntry(cache, key, revokeObjectURL = url => window.URL.revokeObjectURL(url)) {
  const entry = cache.get(key)
  if (!entry) return false

  cache.delete(key)
  if (entry.status === 'ready' && entry.file?.previewUrl) {
    revokeObjectURL(entry.file.previewUrl)
  }
  return true
}

function startPreviewLoad(cache, key, load, getActiveKey) {
  const promise = load().then(publish, handleFailure)
  cache.set(key, { status: 'loading', promise })
  // Vue 会包装 Map 里的对象。发起者和等待者都用 Map 返回的条目判断请求是否过期。
  const entry = cache.get(key)
  return entry

  function publish(file) {
    if (cache.get(key) !== entry) {
      if (file.previewUrl) window.URL.revokeObjectURL(file.previewUrl)
      return
    }

    Object.assign(entry, { status: 'ready', file, lastAccessed: Date.now() })
    delete entry.promise
    // 读取期间用户可能已切换文件，淘汰时才查询当前标签。
    pruneFilePreviewCache(cache, getActiveKey())
  }

  function handleFailure(error) {
    if (cache.get(key) !== entry) return
    cache.delete(key)
    throw error
  }
}

function pruneFilePreviewCache(cache, activeKey) {
  const ready = [...cache].filter(([, entry]) => entry.status === 'ready')
  const excess = ready.length - MAX_READY_PREVIEWS
  if (excess <= 0) return

  const inactive = ready
    .filter(([key]) => key !== activeKey)
    .sort(([, left], [, right]) => left.lastAccessed - right.lastAccessed)
  for (const [key] of inactive.slice(0, excess)) releaseFilePreviewCacheEntry(cache, key)
}
