function measure(value) {
  if (typeof value === 'string') return value.length
  return value.reduce((n, block) => n + (block.html ?? block.source).length, 0)
}

/** 按字符预算与条数限制保存 Markdown 渲染结果，命中时更新淘汰顺序。 */
export const createMarkdownRenderCache = ({
  maxChars = 2 * 1024 * 1024,
  maxEntries = 100
} = {}) => {
  const entries = new Map()
  let totalChars = 0

  const remove = (key) => {
    totalChars -= key.length + measure(entries.get(key))
    entries.delete(key)
  }

  return {
    get(key) {
      if (!entries.has(key)) return undefined
      const value = entries.get(key)
      entries.delete(key)
      entries.set(key, value)
      return value
    },
    set(key, value) {
      if (entries.has(key)) remove(key)
      const chars = key.length + measure(value)
      if (chars > maxChars) return
      while (entries.size && (totalChars + chars > maxChars || entries.size >= maxEntries)) {
        remove(entries.keys().next().value)
      }
      entries.set(key, value)
      totalChars += chars
    }
  }
}
